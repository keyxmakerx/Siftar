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

from ..config import Config
from ..db import kv_set, tx
from ..describe.blocks import Kind
from ..describe.job import is_on
from ..jobs import JobKind, JobMode, JobState, create_job, recent_dry_run
from ..models.store import ModelError
from ..rails import PauseReason
from ..safelog import Event, Level
from . import window
from .job import STATUS_KV, nightly, settings, version
from .lease import read_status

CAPTIONS_FAILED = Event("captions.tend_failed", Level.ERROR)
CAPTIONS_QUEUED = Event("captions.queued")
WAITING = (PauseReason.NIGHT_WINDOW.value, PauseReason.CAPTIONER_NOT_READY.value)


def _active(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM jobs WHERE kind = ? AND state IN (?, ?) LIMIT 1",
            (JobKind.CAPTION.value, JobState.PENDING.value, JobState.RUNNING.value),
        ).fetchone()
        is not None
    )


def tend(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    now: Callable[[], dt.datetime] | None = None,
) -> int | None:
    """Returns the id of a job it queued or resumed, if any."""
    from .. import safelog
    from ..safelog import Ref
    from ..server_settings import effective

    cfg = effective(cfg, conn)
    st = read_status(cfg.captions.run_dir)
    if st is not None:
        with tx(conn):
            kv_set(conn, STATUS_KV, f"{st.state}:{st.backend}:{st.code}")
    if not is_on(conn, Kind.CAPTION):
        return None
    c = cfg.captions
    t = (now or (lambda: dt.datetime.now(dt.UTC)))()
    if window.current(t, c.window, c.timezone) is None or _active(conn):
        return None
    try:
        v = version(conn, cfg)
    except ModelError:
        return None
    marks = ",".join("?" for _ in WAITING)
    row = conn.execute(
        "SELECT id FROM jobs WHERE kind = ? AND mode = ? AND state = ? AND rules_version = ?"  # noqa: S608
        f" AND pause_reason IN ({marks}) ORDER BY id LIMIT 1",
        (JobKind.CAPTION.value, JobMode.LIVE.value, JobState.PAUSED.value, v, *WAITING),
    ).fetchone()
    if row is not None:
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET state = ?, pause_reason = NULL WHERE id = ? AND state = ?",
                (JobState.PENDING.value, row["id"], JobState.PAUSED.value),
            )
        safelog.emit(CAPTIONS_QUEUED, job=Ref(f"job-{row['id']}"), resumed=True)
        return int(row["id"])
    if not nightly(conn):
        return None
    today = t.date().isoformat()
    for inst in cfg.instances:
        if not recent_dry_run(conn, JobKind.CAPTION, inst.name, v, c.dry_run_max_age_h):
            continue
        done_tonight = conn.execute(
            "SELECT 1 FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND rules_version = ?"
            " AND state = ? AND substr(updated_at, 1, 10) = ? LIMIT 1",
            (JobKind.CAPTION.value, JobMode.LIVE.value, inst.name, v, JobState.DONE.value, today),
        ).fetchone()
        if done_tonight:
            continue
        jid = create_job(
            conn,
            JobKind.CAPTION,
            JobMode.LIVE,
            instance=inst.name,
            rules_version=v,
            caps={"max_writes_per_run": cfg.rails.max_writes_per_run},
            params={"model": settings(conn, cfg)[0], "nightly": 1},
        )
        safelog.emit(CAPTIONS_QUEUED, job=Ref(f"job-{jid}"), resumed=False)
        return jid
    return None
