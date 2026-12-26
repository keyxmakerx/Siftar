"""Tag your library, step by step: find, look, preview, write.

Tags need three jobs in a fixed order: a library check lists the items, each
model the mapping uses scores them, and a tag dry run turns the scores into a
plan. This module knows that order. ``view`` says how far a server is, as
counts and states for the page. ``start`` queues the first job, and the worker
calls ``go_on`` after each one, which queues the next. It stops at the dry
run: writing to Immich always takes a separate press of Write for real.

If the operator lets several models work at once (Settings), that many score
jobs are queued together; the preview still waits for all of them.

The models are the ones the mapping uses, and any other that is switched on and
knows child-safety labels: it adds no tags, but what it flags gets none either.

Each job is made only when there is a place for it, so a job that pauses, fails
or is stopped holds up the ones after it instead of letting the preview run on
half the scores. Every job here is an ordinary one, with the ordinary
checks, and none of them writes to Immich.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from . import carry_on, effort, safelog
from .config import Config
from .db import kv_get, kv_set, tx, utcnow
from .failures import SiftarError
from .instances import ensure_row
from .inventory import seen_since
from .jobs import JobKind, JobMode, JobState, create_job
from .models import store as mstore
from .safelog import Event, Level
from .tagging.vocab import Mapping, load_mapping

STEPS_FAILED = Event("steps.failed", Level.ERROR)
OPEN = (JobState.PENDING.value, JobState.RUNNING.value, JobState.PAUSED.value)
# What the page can't read for itself: it has no access to the model files.
MODELS_KV = "steps.models"
# The page asks every few seconds while a job runs, and counting reads every
# item once per model: keep a server's counts this long, unless a job ended.
COUNTS_S = 10.0
_counts: dict[tuple[str, str], tuple[float, str, tuple[int, list[dict[str, Any]]]]] = {}


class CannotStart(Exception):  # noqa: N818 - an answer for the page, not a fault
    """Why the steps can't start; ``code`` is one of the page's error codes."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _params(row: sqlite3.Row) -> dict[str, Any]:
    out = json.loads(row["params"] or "{}")
    return out if isinstance(out, dict) else {}


def _mapping(cfg: Config) -> Mapping | None:
    try:
        return load_mapping(cfg.tagging.mapping)
    except (OSError, ValueError):
        return None


def _versions(conn: sqlite3.Connection, m: Mapping) -> dict[str, str]:
    from .tagging.job import model_versions

    return model_versions(conn, m)


def _blocked(conn: sqlite3.Connection, cfg: Config, instance: str) -> str | None:
    """Why tagging can't work yet, however often it is started."""
    from .learned.store import active as learned

    m = _mapping(cfg)
    if m is None:
        return "mapping_invalid" if cfg.tagging.mapping.exists() else "mapping_missing"
    if _versions(conn, m) or learned(conn, instance):
        return None
    return "models_not_mapped" if _unmapped(conn, {}) else "no_models"


def _unmapped(conn: sqlite3.Connection, versions: dict[str, str]) -> list[str]:
    """Models switched on that no line of the mapping names: they add no tags."""
    rows = conn.execute("SELECT name, version FROM models WHERE status = 'active' ORDER BY name")
    return [
        r["name"]
        for r in rows
        if r["name"] not in versions and not mstore.is_text_model(conn, r["name"], r["version"])
    ]


# -- the order --------------------------------------------------------------------


def _open_runs(conn: sqlite3.Connection, instance: str) -> list[sqlite3.Row]:
    """The unfinished jobs that belong to the steps: several only while several
    models look at photos. Running ones first, then queued, then paused."""
    rows = conn.execute(
        "SELECT * FROM jobs WHERE instance = ? AND mode = ? AND state IN (?, ?, ?)"
        " AND kind IN (?, ?, ?)"
        " ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, id",
        (
            instance,
            JobMode.DRY_RUN.value,
            *OPEN,
            JobKind.INVENTORY.value,
            JobKind.SCORE.value,
            JobKind.TAG.value,
        ),
    )
    return [r for r in rows if _params(r).get("steps")]


def _stopped_runs(conn: sqlite3.Connection, cfg: Config, instance: str) -> list[sqlite3.Row]:
    """The steps' jobs the operator stopped that can go on from where they were."""
    rows = conn.execute(
        "SELECT * FROM jobs WHERE instance = ? AND mode = ? AND state = 'failed'"
        " AND pause_reason = 'operator' AND kind IN (?, ?) ORDER BY id DESC LIMIT 20",
        (instance, JobMode.DRY_RUN.value, JobKind.SCORE.value, JobKind.TAG.value),
    ).fetchall()
    mine = [r for r in rows if _params(r).get("steps") and carry_on.refusal(conn, cfg, r) is None]
    return mine[::-1]


def _queue(
    conn: sqlite3.Connection, cfg: Config, instance: str, kind: JobKind, model: str | None = None
) -> int:
    params: dict[str, str | int] = {"steps": 1}
    version = None
    if model is not None:
        params["model"] = model
    if kind is JobKind.TAG:
        from .tagging.job import tag_rules_version

        version = tag_rules_version(conn, cfg.tagging.mapping, instance)
    return create_job(
        conn, kind, JobMode.DRY_RUN, instance=instance, rules_version=version, params=params
    )


def start(conn: sqlite3.Connection, cfg: Config, instance: str) -> tuple[int, list[int]]:
    """Queue the first step. A run that is paused is given up for the new one.
    Returns the new job and the ones given up."""
    why = _blocked(conn, cfg, instance)
    if why is not None:
        raise CannotStart(why)
    now = _open_runs(conn, instance)
    if any(r["state"] != JobState.PAUSED.value for r in now):
        raise CannotStart("steps_running")
    gave_up = [int(r["id"]) for r in now]
    with tx(conn):
        conn.executemany(
            "UPDATE jobs SET state = 'failed', pause_reason = 'operator', updated_at = ?"
            " WHERE id = ? AND state = 'paused'",
            [(utcnow(), jid) for jid in gave_up],
        )
        ensure_row(conn, instance)
    return _queue(conn, cfg, instance, JobKind.INVENTORY), gave_up


def go_on(conn: sqlite3.Connection, cfg: Config, job_id: int) -> list[int]:
    """After a step's job ended: queue what comes next, if it is done."""
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None or row["state"] != JobState.DONE.value or not _params(row).get("steps"):
        return []
    if JobKind(row["kind"]) not in (JobKind.INVENTORY, JobKind.SCORE):
        return []
    return fill(conn, cfg, row["instance"])


def fill(conn: sqlite3.Connection, cfg: Config, instance: str) -> list[int]:
    """Queue the next models of the run under way, as many as may work at once,
    or the preview when all of them are done. Models go in name order, each
    once, so an item that keeps failing can't keep the run going round. Only
    the worker's main thread calls this, so no model is queued twice."""
    jobs = [
        r
        for r in conn.execute(
            "SELECT * FROM jobs WHERE instance = ? AND mode = ? AND kind IN (?, ?, ?) ORDER BY id",
            (
                instance,
                JobMode.DRY_RUN.value,
                JobKind.INVENTORY.value,
                JobKind.SCORE.value,
                JobKind.TAG.value,
            ),
        )
        if _params(r).get("steps")
    ]
    # A run starts with its library check.
    first = max((i for i, r in enumerate(jobs) if r["kind"] == JobKind.INVENTORY.value), default=-1)
    if first < 0 or jobs[first]["state"] != JobState.DONE.value:
        return []
    looks = jobs[first + 1 :]
    if any(r["kind"] == JobKind.TAG.value for r in looks):
        return []
    if any(r["state"] in (JobState.PAUSED.value, JobState.FAILED.value) for r in looks):
        return []
    busy = sum(r["state"] != JobState.DONE.value for r in looks)
    from .tagging.job import safety_only_models

    try:
        m = _mapping(cfg)
        if m is None:
            return []  # the page says the mapping can't be read
        note_models(conn, cfg)
        after = max((str(_params(r).get("model", "")) for r in looks), default="")
        versions = _versions(conn, m)
        look = {**versions, **safety_only_models(conn, cfg, versions)}
        left = [n for n in sorted(look) if n > after]
        if left:
            room = max(0, effort.models_at_once(conn) - busy)
            return [_queue(conn, cfg, instance, JobKind.SCORE, n) for n in left[:room]]
        return [] if busy else [_queue(conn, cfg, instance, JobKind.TAG)]
    except (SiftarError, ValueError, OSError) as exc:
        safelog.emit(STEPS_FAILED, **safelog.exc_fields(exc))
        return []


# -- which items a model looks at ----------------------------------------------------


def note_models(conn: sqlite3.Connection, cfg: Config) -> None:
    """The worker notes, for each model switched on, what decides which items it
    looks at (whether it hears sound, and the styles it is kept to), and whether
    it knows child-safety labels."""
    from .scoring.job import style_filter
    from .scoring.labels import model_labels
    from .scoring.sound import is_sound
    from .tagging.job import safety_models

    active = {
        r["name"]: r["version"]
        for r in conn.execute("SELECT name, version FROM models WHERE status = 'active'")
        if not mstore.is_text_model(conn, r["name"], r["version"])
    }
    had = _noted(conn)
    key = {"routing": cfg.routing.enabled}
    same = {n: d["version"] for n, d in had["models"].items()} == active
    if had.get("key") == key and same and not any(d["unread"] for d in had["models"].values()):
        return
    store = mstore.ModelStore(cfg.models.dir)
    safety = safety_models(cfg, active)
    models: dict[str, Any] = {}
    for name, version in active.items():
        doc: dict[str, Any] = {
            "version": version,
            "sound": False,
            "styles": [],
            "safety": name in safety,  # also when its labels can't be read
            "unread": False,
        }
        try:
            m = store.get_manifest(name, version)
            doc["sound"] = is_sound(m)
            if m.styles and not doc["sound"]:
                doc["styles"] = sorted(style_filter(cfg, m, model_labels(store, m)[0]).styles)
        except (KeyError, OSError, ValueError, TypeError, SiftarError):
            doc["unread"] = True  # shown as looking at everything; read again next time
        models[name] = doc
    with tx(conn):
        kv_set(conn, MODELS_KV, json.dumps({"key": key, "models": models}, sort_keys=True))


def _noted(conn: sqlite3.Connection) -> dict[str, Any]:
    try:
        doc = json.loads(kv_get(conn, MODELS_KV) or "null")
    except ValueError:
        doc = None
    return doc if isinstance(doc, dict) and "models" in doc else {"models": {}}


def tend(conn: sqlite3.Connection, cfg: Config) -> None:
    """The worker's regular look, so the page is right without a run."""
    try:
        note_models(conn, cfg)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(STEPS_FAILED, **safelog.exc_fields(exc))


def _looked(
    conn: sqlite3.Connection, cfg: Config, instance: str, name: str, version: str, since: str
) -> dict[str, Any]:
    """How many of the items a model is for it has scored. Only items the last
    library check saw count; ones it could not read are counted apart."""
    from .routing.router import fingerprint
    from .scoring.job import NO_FILTER, StyleFilter

    note = _noted(conn)["models"].get(name) or {}
    if note.get("version") != version:
        note = {}
    flt = NO_FILTER
    if note.get("styles"):
        flt = StyleFilter(fingerprint(cfg.routing.clip_model), frozenset(note["styles"]))
    cond, args = flt.sql()
    sound = bool(note.get("sound"))
    types = "('video')" if sound else "('image', 'video')" if cfg.video.enabled else "('image')"
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(done), 0) AS done,"  # noqa: S608
        " COALESCE(SUM(NOT done AND status IN ('failed', 'parked')), 0) AS failed FROM"
        " (SELECT a.status, EXISTS (SELECT 1 FROM scores s WHERE s.instance = a.instance"
        "   AND s.asset_id = a.asset_id AND s.model = ? AND s.model_version = ?) AS done"
        f"  FROM assets a WHERE a.instance = ? AND a.seen_at >= ? AND a.type IN {types}{cond})",
        (name, version, instance, since, *args),
    ).fetchone()
    return {
        "name": name,
        "version": version,
        "total": int(row["n"]),
        "seen": int(row["done"]),
        "failed": int(row["failed"]),
        "videos_only": sound,
    }


def _count(
    conn: sqlite3.Connection, cfg: Config, instance: str, look: dict[str, str], since: str
) -> tuple[int, list[dict[str, Any]]]:
    """Items found, and how far each model is; from the last few seconds if
    nothing they depend on ended or changed since."""
    ended = conn.execute(
        "SELECT COUNT(*), MAX(updated_at) FROM jobs WHERE state NOT IN ('pending', 'running')"
    ).fetchone()
    of = json.dumps(
        [since, sorted(look.items()), list(ended), kv_get(conn, MODELS_KV), cfg.video.enabled]
    )
    key = (str(cfg.db_path), instance)
    had = _counts.get(key)
    if had is not None and had[1] == of and time.monotonic() - had[0] < COUNTS_S:
        return had[2]
    items = conn.execute(
        "SELECT COUNT(*) FROM assets WHERE instance = ? AND seen_at >= ?"
        " AND type IN ('image', 'video')",
        (instance, since),
    ).fetchone()[0]
    got = int(items), [_looked(conn, cfg, instance, n, v, since) for n, v in sorted(look.items())]
    _counts[key] = (time.monotonic(), of, got)
    return got


# -- the page ------------------------------------------------------------------------


def _preview(
    conn: sqlite3.Connection, cfg: Config, instance: str, m: Mapping | None
) -> dict[str, Any] | None:
    """The newest finished tag dry run, and whether it still says what a new one would."""
    row = conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND state = ?"
        " ORDER BY id DESC LIMIT 1",
        (JobKind.TAG.value, JobMode.DRY_RUN.value, instance, JobState.DONE.value),
    ).fetchone()
    if row is None:
        return None
    from .tagging.job import models_version, tag_rules_version

    c = json.loads(row["counters"] or "{}")
    current = m is not None and (
        tag_rules_version(conn, cfg.tagging.mapping, instance) == row["rules_version"]
        and _params(row).get("models") == models_version(_versions(conn, m))
    )
    # New scores since then would change it.
    for r in conn.execute(
        # (an older job counts too, if it was stopped then and went on later)
        "SELECT counters FROM jobs WHERE kind = ? AND instance = ? AND (id > ? OR updated_at > ?)",
        (JobKind.SCORE.value, instance, row["id"], row["updated_at"]),
    ):
        current = current and not json.loads(r["counters"] or "{}").get("assets_scored")
    w = conn.execute(
        "SELECT id, state FROM jobs WHERE from_job = ? ORDER BY id DESC LIMIT 1", (row["id"],)
    ).fetchone()
    written = None
    if w is not None:
        undone = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(undone_by) AS undone FROM ledger WHERE job_id = ?"
            " AND action IN ('tag.add', 'tag.remove')",
            (w["id"],),
        ).fetchone()
        written = {
            "job": int(w["id"]),
            "state": w["state"],
            "undone": undone["n"] > 0 and undone["n"] == undone["undone"],
        }
    return {
        "job": int(row["id"]),
        "at": row["updated_at"],
        "checked": c.get("assets_changed", 0) + c.get("assets_unchanged", 0),
        "tags_added": c.get("tags_added", 0),
        "tags_removed": c.get("tags_removed", 0),
        "current": bool(current),
        "dismissed": row["dismissed_at"] is not None,
        "written": written,
    }


def view(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """Where a server is, as counts and states. ``next`` is the one thing to do:

    ``blocked`` (see ``blocked``), ``running``, ``paused``, ``start`` (something
    is missing or out of date, or the operator dismissed the preview),
    ``stopped`` (the same, but the operator stopped a step that can go on),
    ``review`` (a preview waits), ``writing``, or ``done``.
    """
    m = _mapping(cfg)
    versions = _versions(conn, m) if m is not None else {}
    since = seen_since(conn, instance)
    # From the worker's note: models outside the mapping that check for minors.
    noted = _noted(conn)["models"]
    safety_only = {
        n: noted[n]["version"]
        for n in _unmapped(conn, versions)
        if noted.get(n, {}).get("safety") and noted[n]["version"] == mstore.active_version(conn, n)
    }
    items, looked = _count(conn, cfg, instance, {**versions, **safety_only}, since)
    models = [{**x, "safety_only": x["name"] in safety_only} for x in looked]
    blocked = _blocked(conn, cfg, instance)
    preview = _preview(conn, cfg, instance, m)
    runs = _open_runs(conn, instance)
    left = any(x["seen"] + x["failed"] < x["total"] for x in models)
    written = (preview or {}).get("written")
    if runs:
        # Running ones come first: paused only if nothing else is going on.
        nxt = "paused" if runs[0]["state"] == JobState.PAUSED.value else "running"
    elif blocked is not None:
        nxt = "blocked"
    elif written and written["state"] in OPEN:
        nxt = "writing"
    elif not since or left or preview is None or not preview["current"] or preview["dismissed"]:
        nxt = "start"
    elif not (preview["tags_added"] or preview["tags_removed"]):
        nxt = "done"
    elif written and written["state"] == JobState.DONE.value:
        nxt = "start" if written["undone"] else "done"
    else:
        nxt = "review"
    halted = _stopped_runs(conn, cfg, instance) if nxt == "start" else []
    if halted:
        nxt = "stopped"

    def doc(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "job": int(r["id"]),
            "kind": r["kind"],
            "state": r["state"],
            "model": _params(r).get("model"),
        }

    run_docs = [doc(r) for r in runs]
    return {
        "instance": instance,
        "next": nxt,
        "blocked": blocked,
        "found": {"at": since or None, "items": items},
        "models": models,
        "not_mapped": [n for n in _unmapped(conn, versions) if n not in safety_only],
        "preview": preview,
        "run": run_docs[0] if run_docs else None,
        "runs": run_docs,  # more than one while several models look at once
        "stopped": [doc(r) for r in halted],  # by the operator, and can go on
    }
