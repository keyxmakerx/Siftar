"""What the worker does for second opinions when it has nothing else to do.

Picks up a run that gave way, that the end of a night cut short, or that found
the captioner gone (after a wait, as finding out can take a while). With "every
night" or "All day" on and nothing to pick up, starts a new run, at most once
a day per server and model, if a recent dry run of the same thing passed.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable

from .. import safelog
from ..config import Config
from ..db import tx, utcnow
from ..failures import SiftarError
from ..jobs import JobKind, JobMode, JobState, create_job, recent_dry_run
from ..rails import PauseReason
from ..safelog import Event, Level, Ref
from . import state
from .job import allowed, version

JUDGE_FAILED = Event("judge.tend_failed", Level.ERROR)
JUDGE_QUEUED = Event("judge.queued")
RETRY_S = 1800.0


def tend(
    conn: sqlite3.Connection, cfg: Config, *, now: Callable[[], dt.datetime] | None = None
) -> int | None:
    """Returns the id of a job it queued or resumed, if any."""
    from ..server_settings import effective

    models = state.switched_on(conn)
    if not models:
        return None
    cfg = effective(cfg, conn)
    t = (now or (lambda: dt.datetime.now(dt.UTC)))()
    if not allowed(conn, cfg, t):
        return None
    if conn.execute("SELECT 1 FROM jobs WHERE state IN ('pending', 'running') LIMIT 1").fetchone():
        return None
    versions = {}
    for m in models:
        try:
            versions[m] = version(conn, cfg, m)
        except SiftarError:
            continue  # no model or no mapping yet
    if not versions:
        return None
    resumed = _resume(conn, set(versions.values()), t)
    if resumed is not None:
        return resumed
    if not (state.flag(conn, state.NIGHTLY_KV) or state.flag(conn, state.ALLDAY_KV)):
        return None
    for m, v in versions.items():
        for inst in cfg.instances:
            if not recent_dry_run(conn, JobKind.JUDGE, inst.name, v, cfg.judge.dry_run_max_age_h):
                continue
            if _been(conn, inst.name, v, t):
                continue
            jid = create_job(
                conn,
                JobKind.JUDGE,
                JobMode.LIVE,
                instance=inst.name,
                rules_version=v,
                caps={"max_writes_per_run": cfg.rails.max_writes_per_run},
                params={"model": m, "nightly": 1},
            )
            safelog.emit(JUDGE_QUEUED, job=Ref(f"job-{jid}"), resumed=False)
            return jid
    return None


def _resume(conn: sqlite3.Connection, versions: set[str], t: dt.datetime) -> int | None:
    rows = conn.execute(
        "SELECT id, rules_version, pause_reason, updated_at FROM jobs WHERE kind = ? AND mode = ?"
        " AND state = ? AND pause_reason IN (?, ?, ?) ORDER BY id",
        (
            JobKind.JUDGE.value,
            JobMode.LIVE.value,
            JobState.PAUSED.value,
            PauseReason.JUDGE_TURN.value,
            PauseReason.NIGHT_WINDOW.value,
            PauseReason.CAPTIONER_NOT_READY.value,
        ),
    ).fetchall()
    for r in rows:
        if r["rules_version"] not in versions:
            continue
        if r["pause_reason"] == PauseReason.CAPTIONER_NOT_READY.value:
            since = t - dt.datetime.fromisoformat(r["updated_at"])
            if since < dt.timedelta(seconds=RETRY_S):
                continue
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET state = ?, pause_reason = NULL, updated_at = ?"
                " WHERE id = ? AND state = ?",
                (JobState.PENDING.value, utcnow(), r["id"], JobState.PAUSED.value),
            )
        safelog.emit(JUDGE_QUEUED, job=Ref(f"job-{r['id']}"), resumed=True)
        return int(r["id"])
    return None


def _been(conn: sqlite3.Connection, instance: str, v: str, t: dt.datetime) -> bool:
    """A live run of the same thing that finished today, or that waits for the
    operator (so a new one would only run into the same trouble)."""
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND rules_version = ?"
        " AND ((state IN ('done', 'failed') AND substr(updated_at, 1, 10) = ?)"
        " OR state = 'paused') LIMIT 1",
        (JobKind.JUDGE.value, JobMode.LIVE.value, instance, v, t.date().isoformat()),
    ).fetchone()
    return row is not None
