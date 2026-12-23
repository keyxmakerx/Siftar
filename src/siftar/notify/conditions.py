"""What is waiting for the operator right now, read from the database.

Every source is something the worker (or the fetcher, through the worker)
already records. :func:`collect` returns ``{key: code}``; a key names one
waiting thing (a job, a server, a model version) so it can be told once and
closed when it goes. Keys are hashed by the caller before they are stored and
never leave the web service.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3

from .. import autorules, autotag
from ..config import Config
from ..db import kv_get
from ..rails import PauseReason
from .words import Code

DISK_KV = "disk.usage"  # written by the worker: {"data": pct, "models": pct, "at": iso}
DISK_MAX_AGE_S = 3600
CHECK_FAILED_DAYS = 7  # a failed copy check counts this long after the job last ran

# Pauses that don't wait for the operator: the kill switch and "Stop" are their
# own doing, and some go on by themselves. A job that gave up on an Immich that
# didn't answer does wait: only batches of new uploads try again by themselves.
NOT_FOR_YOU = {
    PauseReason.KILL_SWITCH.value,
    PauseReason.OPERATOR.value,
    PauseReason.NIGHT_WINDOW.value,  # goes on by itself the next night
    PauseReason.JUDGE_TURN.value,  # goes on by itself once other jobs are done
}


def _ago(now: _dt.datetime, seconds: float) -> str:
    return (now - _dt.timedelta(seconds=seconds)).isoformat(timespec="seconds")


def collect(conn: sqlite3.Connection, cfg: Config, now: _dt.datetime) -> dict[str, Code]:
    """``cfg`` should be the effective config (servers from the web page too)."""
    out: dict[str, Code] = {}

    for r in conn.execute(
        "SELECT id, kind, pause_reason, params FROM jobs WHERE state = 'paused'"
    ).fetchall():
        if r["pause_reason"] in NOT_FOR_YOU:
            continue
        if r["kind"] in ("tag", "reorganize") and json.loads(r["params"] or "{}").get("auto"):
            continue  # told as autotag_waiting or autorules_waiting
        code = Code.TRANSFER_PAUSED if r["kind"] == "transfer" else Code.JOB_PAUSED
        out[f"job:{r['id']}"] = code

    since = _ago(now, CHECK_FAILED_DAYS * 86400)
    for r in conn.execute(
        "SELECT DISTINCT t.job_id FROM transfers t JOIN jobs j ON j.id = t.job_id"
        " WHERE t.state = 'mismatch' AND j.updated_at >= ?",
        (since,),
    ).fetchall():
        out[f"check:{r['job_id']}"] = Code.TRANSFER_CHECK_FAILED

    names = {i.name for i in cfg.instances}
    down_before = _ago(now, cfg.notify.server_down_minutes * 60)
    for r in conn.execute(
        "SELECT instance, down_since FROM server_health WHERE down_since IS NOT NULL"
    ).fetchall():
        if r["instance"] in names and r["down_since"] <= down_before:
            out[f"down:{r['instance']}:{r['down_since']}"] = Code.SERVER_DOWN

    from ..models.switch import held_updates, ready

    for u in ready(conn, cfg):
        out[f"ready:{u['name']}:{u['to']}"] = Code.MODEL_READY
    for u in held_updates(conn):
        if not u["kept_by_you"]:
            out[f"held:{u['name']}:{u['version']}"] = Code.MODEL_HELD

    for name in sorted(names):
        st = autotag.load(conn, name)
        if st.get("on") and st.get("waiting"):
            out[f"autotag:{name}:{st['waiting']}"] = Code.AUTOTAG_WAITING
        ar = autorules.load(conn, name)
        if ar["on"] and st.get("on") and ar.get("waiting"):
            out[f"autorules:{name}:{ar['waiting']}"] = Code.AUTORULES_WAITING

    raw = kv_get(conn, DISK_KV)
    if raw:
        try:
            disk = json.loads(raw)
            fresh = str(disk.get("at", "")) >= _ago(now, DISK_MAX_AGE_S)
        except (ValueError, AttributeError):
            disk, fresh = {}, False
        if fresh:
            for folder in ("data", "models"):
                pct = disk.get(folder)
                if isinstance(pct, int) and pct > cfg.notify.disk_percent:
                    out[f"disk:{folder}"] = Code.DISK_FULL
    return out
