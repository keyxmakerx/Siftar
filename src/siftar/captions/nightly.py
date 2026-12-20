"""What the worker does for captions when it is idle.

* Copy the captioner's state into the database, for the web page (the page
  never sees the shared RAM disk).
* Inside the night window: resume one caption run that paused because a night
  ended or the captioner was not running; with "every night" on and nothing
  waiting, queue a new run for the next server that has a passed dry run of
  the same model and settings. One caption run at a time.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from ..config import Config
from ..db import kv_set, tx
from ..describe.blocks import Kind
from ..describe.job import is_on
from ..jobs import JobKind, JobMode, JobState, create_job, recent_dry_run
from ..models.store import ModelError
from ..rails import PauseReason
from ..safelog import Event, Level
from . import window
from .job import NIGHTLY_KV, STATUS_KV, settings, version
from .lease import read_status

CAPTIONS_FAILED = Event("captions.tend_failed", Level.ERROR)
CAPTIONS_QUEUED = Event("captions.queued")
WAITING = (PauseReason.NIGHT_WINDOW.value, PauseReason.CAPTIONER_NOT_READY.value)


@dataclass(frozen=True)
class Nightly:
    """What "every night" needs to know about one kind of night job."""

    job_kind: JobKind
    kind: Kind
    nightly_key: str
    window: Callable[[Config], tuple[str, str | None, float]]  # window, zone, dry-run age
    version: Callable[[sqlite3.Connection, Config], str]
    model_key: Callable[[sqlite3.Connection, Config], str]


def _active(conn: sqlite3.Connection, kind: JobKind) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM jobs WHERE kind = ? AND state IN (?, ?) LIMIT 1",
            (kind.value, JobState.PENDING.value, JobState.RUNNING.value),
        ).fetchone()
        is not None
    )


def tend(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    now: Callable[[], dt.datetime] | None = None,
) -> int | None:
    """Captions. Returns the id of a job it queued or resumed, if any."""
    from ..server_settings import effective

    cfg = effective(cfg, conn)
    st = read_status(cfg.captions.run_dir)
    if st is not None:
        with tx(conn):
            kv_set(conn, STATUS_KV, f"{st.state}:{st.backend}:{st.code}")
    return tend_kind(conn, cfg, CAPTIONS, now=now)


def tend_kind(
    conn: sqlite3.Connection,
    cfg: Config,
    spec: Nightly,
    *,
    now: Callable[[], dt.datetime] | None = None,
) -> int | None:
    from .. import safelog
    from ..db import kv_get
    from ..safelog import Ref

    if not is_on(conn, spec.kind):
        return None
    win, zone, max_age_h = spec.window(cfg)
    t = (now or (lambda: dt.datetime.now(dt.UTC)))()
    if window.current(t, win, zone) is None or _active(conn, spec.job_kind):
        return None
    try:
        v = spec.version(conn, cfg)
    except ModelError:
        return None
    marks = ",".join("?" for _ in WAITING)
    row = conn.execute(
        "SELECT id FROM jobs WHERE kind = ? AND mode = ? AND state = ? AND rules_version = ?"  # noqa: S608
        f" AND pause_reason IN ({marks}) ORDER BY id LIMIT 1",
        (spec.job_kind.value, JobMode.LIVE.value, JobState.PAUSED.value, v, *WAITING),
    ).fetchone()
    if row is not None:
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET state = ?, pause_reason = NULL WHERE id = ? AND state = ?",
                (JobState.PENDING.value, row["id"], JobState.PAUSED.value),
            )
        safelog.emit(CAPTIONS_QUEUED, job=Ref(f"job-{row['id']}"), resumed=True)
        return int(row["id"])
    if kv_get(conn, spec.nightly_key) != "1":
        return None
    today = t.date().isoformat()
    for inst in cfg.instances:
        if not recent_dry_run(conn, spec.job_kind, inst.name, v, max_age_h):
            continue
        done_tonight = conn.execute(
            "SELECT 1 FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND rules_version = ?"
            " AND state = ? AND substr(updated_at, 1, 10) = ? LIMIT 1",
            (spec.job_kind.value, JobMode.LIVE.value, inst.name, v, JobState.DONE.value, today),
        ).fetchone()
        if done_tonight:
            continue
        jid = create_job(
            conn,
            spec.job_kind,
            JobMode.LIVE,
            instance=inst.name,
            rules_version=v,
            caps={"max_writes_per_run": cfg.rails.max_writes_per_run},
            params={"model": spec.model_key(conn, cfg), "nightly": 1},
        )
        safelog.emit(CAPTIONS_QUEUED, job=Ref(f"job-{jid}"), resumed=False)
        return jid
    return None


CAPTIONS = Nightly(
    job_kind=JobKind.CAPTION,
    kind=Kind.CAPTION,
    nightly_key=NIGHTLY_KV,
    window=lambda c: (c.captions.window, c.captions.timezone, c.captions.dry_run_max_age_h),
    version=version,
    model_key=lambda conn, c: settings(conn, c)[0],
)
