"""Tag new uploads: watch each Immich server for new items and tag them.

Off for every server until the operator switches it on in the web page. Once
on, the worker asks Immich every few minutes what changed since the last
check (``updatedAfter``), queues new images and videos, and runs them in small
live tag batches. Polling is the source of truth.

Safety:

* Switching on needs a finished tag dry run of the current mapping and model
  versions (the "fingerprint"), as recent as a live tag job would need. It
  also needs one full live tag job on that server, so the watcher starts where
  the backfill ended and nothing slips between the two.
* If the mapping or an active model version changes, the watcher keeps
  counting what is new but queues nothing and waits for the operator to
  approve a fresh dry run.
* Each batch is an ordinary live tag job: ledger rows, Undo, the write
  budget, the kill switch, the breaker, the identity check and the
  minor-safety filter all apply as they do to any tag job. The runaway-tag
  check remembers the last few batches (``autotag_window``), so small batches
  can't hide a broken model.
* Items count against a daily cap per server. Past it they wait, counted.

Only ids, times and counts are kept. The state of each server is one kv row
(``autotag:<server>``); items waiting are rows in ``autotag_queue``.
"""

from __future__ import annotations

import datetime as _dt
import enum
import hashlib
import hmac
import json
import secrets
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import safelog
from .config import Config
from .db import kv_get, kv_set, tx, utcnow
from .failures import AssetFault, ServiceFault, SiftarError, classify
from .immich.client import AssetType, ImmichClient
from .instances import ensure_row, verify
from .jobs import JobKind, JobMode, JobResult, JobState, create_job
from .rails import KillSwitch, PauseReason, RailTripped, SameTagStop
from .safelog import Event, Level, Ref, Report
from .tagging import registry, runaway

AUTOTAG_CHECKED = Event("autotag.checked")
AUTOTAG_QUEUED = Event("autotag.batch_queued")
AUTOTAG_WAITING = Event("autotag.waiting", Level.WARNING)
AUTOTAG_FAILED = Event("autotag.check_failed", Level.WARNING)

# Pauses a batch gets over by itself: once Siftar is resumed, or Immich is back.
SELF_HEALING = {PauseReason.KILL_SWITCH.value, PauseReason.BREAKER.value}
PAGE_SIZE = 250


class Refused(enum.StrEnum):
    """Why the watcher can't be switched on (or approved) right now."""

    MAPPING_MISSING = "mapping_missing"
    NO_MODELS = "no_models"
    DRY_RUN_REQUIRED = "dry_run_required"
    TAGS_UNANSWERED = "tags_unanswered"  # that dry run asks about runaway tags
    NEEDS_BACKFILL = "needs_backfill"


class Waiting(enum.StrEnum):
    """Why a switched-on watcher is waiting for the operator."""

    MODELS_CHANGED = "models_changed"  # the mapping or a model version changed
    BATCH_PAUSED = "batch_paused"  # a batch tripped a rail (see the job)
    BATCH_FAILED = "batch_failed"
    # The server's version or key owner isn't what was pinned. No more checks
    # until it matches again (``siftar pin`` after a planned change).
    IDENTITY_CHANGED = "identity_changed"


class CannotSwitchOn(SiftarError):
    def __init__(self, reason: Refused) -> None:
        self.reason = reason
        super().__init__()


# -- state ---------------------------------------------------------------------


def _key(instance: str) -> str:
    return f"autotag:{instance}"


def load(conn: sqlite3.Connection, instance: str) -> dict[str, Any]:
    raw = kv_get(conn, _key(instance))
    st: dict[str, Any] = json.loads(raw) if raw else {}
    st.setdefault("on", False)
    return st


def _save(conn: sqlite3.Connection, instance: str, st: dict[str, Any]) -> None:
    kv_set(conn, _key(instance), json.dumps(st, sort_keys=True))


def _ts(iso: str) -> _dt.datetime:
    d = _dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=_dt.UTC)


def _iso(d: _dt.datetime) -> str:
    return d.astimezone(_dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


# -- the fingerprint -----------------------------------------------------------


def fingerprint(conn: sqlite3.Connection, cfg: Config, instance: str) -> tuple[str, str]:
    """(rules version, models version) of what a batch would use now. The rules
    version covers the mapping and the server's learned tags that are on."""
    from .tagging.job import model_versions, models_version, tag_rules_version
    from .tagging.vocab import load_mapping

    path = cfg.tagging.mapping
    try:
        mapping = load_mapping(path)
    except (OSError, ValueError):
        raise CannotSwitchOn(Refused.MAPPING_MISSING) from None
    versions = model_versions(conn, mapping)
    if not versions:
        raise CannotSwitchOn(Refused.NO_MODELS)
    return tag_rules_version(conn, path, instance), models_version(versions)


def passed_dry_run(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    fp: tuple[str, str],
    *,
    dismissed: bool = False,
) -> sqlite3.Row | None:
    """The newest finished tag dry run of this fingerprint, if recent enough.
    ``dismissed``: also one the operator put aside."""
    rows = conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND state = ?"
        " AND rules_version = ? ORDER BY id DESC LIMIT 50",
        (JobKind.TAG.value, JobMode.DRY_RUN.value, instance, JobState.DONE.value, fp[0]),
    ).fetchall()
    limit = _dt.timedelta(hours=cfg.tagging.dry_run_max_age_h)
    for r in rows:
        if r["dismissed_at"] is not None and not dismissed:
            continue
        if json.loads(r["params"] or "{}").get("models") != fp[1]:
            continue
        if _now() - _ts(r["updated_at"]) <= limit:
            return r
        return None  # the newest match is too old; older ones are older still
    return None


def _asking(
    conn: sqlite3.Connection, cfg: Config, instance: str, fp: tuple[str, str]
) -> sqlite3.Row | None:
    """The newest such dry run, if it waits for an answer about a tag. Dismissing
    it is no answer, so an older dry run doesn't count instead."""
    row = passed_dry_run(conn, cfg, instance, fp, dismissed=True)
    return row if row is not None and runaway.unanswered(conn, row) else None


def start_cursor(conn: sqlite3.Connection, instance: str) -> str | None:
    """Where a first switch-on starts: where the last full tagging began.

    That is the last finished library check before the last finished live tag
    job (the check is what told Siftar which items exist), or the tag job's
    own start. None if no live tag job has finished on this server.
    """
    tag = None
    for r in conn.execute(
        "SELECT id, created_at, params FROM jobs WHERE kind = ? AND mode = ? AND instance = ?"
        " AND state = ? ORDER BY id DESC",
        (JobKind.TAG.value, JobMode.LIVE.value, instance, JobState.DONE.value),
    ):
        if not json.loads(r["params"] or "{}").get("auto"):
            tag = r
            break
    if tag is None:
        return None
    inv = conn.execute(
        "SELECT created_at FROM jobs WHERE kind = ? AND instance = ? AND state = ? AND id < ?"
        " ORDER BY id DESC LIMIT 1",
        (JobKind.INVENTORY.value, instance, JobState.DONE.value, tag["id"]),
    ).fetchone()
    return _iso(_ts((inv or tag)["created_at"]))


# -- switching on and off --------------------------------------------------------


def _auto_jobs(
    conn: sqlite3.Connection, instance: str, *states: JobState, kind: JobKind = JobKind.TAG
) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(states))
    rows = conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND mode = ? AND instance = ?"  # noqa: S608
        f" AND state IN ({marks}) ORDER BY id",
        (kind.value, JobMode.LIVE.value, instance, *[s.value for s in states]),
    ).fetchall()
    return [r for r in rows if json.loads(r["params"] or "{}").get("auto")]


def _stop_and_release(conn: sqlite3.Connection, job_ids: Iterable[int]) -> None:
    """Stop batches that haven't run (or were set aside); their items wait again."""
    for jid in job_ids:
        conn.execute(
            "UPDATE jobs SET state = 'failed', pause_reason = 'operator', updated_at = ?"
            " WHERE id = ? AND state IN ('pending', 'paused')",
            (utcnow(), jid),
        )
        conn.execute("UPDATE autotag_queue SET job_id = NULL WHERE job_id = ?", (jid,))


def switch_on(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """Switch on (or approve again after a change). Raises CannotSwitchOn."""
    # All of it is read inside the transaction: it can wait for the worker to
    # clear everything (clear.py), and what was read before that is gone then.
    with tx(conn):
        fp = fingerprint(conn, cfg, instance)
        if _asking(conn, cfg, instance, fp) is not None:
            raise CannotSwitchOn(Refused.TAGS_UNANSWERED)
        dry = passed_dry_run(conn, cfg, instance, fp)
        if dry is None:
            raise CannotSwitchOn(Refused.DRY_RUN_REQUIRED)
        st = load(conn, instance)
        if st.get("cursor") is None:
            start = start_cursor(conn, instance)
            if start is None:
                raise CannotSwitchOn(Refused.NEEDS_BACKFILL)
            st["cursor"] = start
        changed = (st.get("approved") or {}).get("fp") != list(fp)
        ensure_row(conn, instance)
        if changed:
            # New models or mapping: batches made for the old ones don't run,
            # and the runaway-tag check starts over.
            stale = [
                r["id"]
                for r in _auto_jobs(conn, instance, JobState.PENDING, JobState.PAUSED)
                if r["pause_reason"] in (None, PauseReason.RULES_CHANGED.value)
            ]
            _stop_and_release(conn, stale)
            conn.execute("DELETE FROM autotag_window WHERE instance = ?", (instance,))
        # A failed batch is tried again: its items wait for the next one.
        conn.execute(
            "UPDATE autotag_queue SET job_id = NULL WHERE instance = ? AND job_id IN"
            " (SELECT id FROM jobs WHERE state = 'failed')",
            (instance,),
        )
        st.update(on=True, approved={"fp": list(fp), "dry_run": int(dry["id"]), "at": utcnow()})
        st.pop("waiting", None)
        _save(conn, instance, st)
    return st


def switch_off(conn: sqlite3.Connection, instance: str) -> dict[str, Any]:
    """Switch off. A batch already running finishes; queued ones are stopped.

    Items found so far stay counted and are picked up if it is switched on
    again, as are items added while it was off.
    """
    st = load(conn, instance)
    with tx(conn):
        _stop_and_release(conn, [r["id"] for r in _auto_jobs(conn, instance, JobState.PENDING)])
        st["on"] = False
        st.pop("waiting", None)
        _save(conn, instance, st)
    return st


# -- the check (worker) ------------------------------------------------------------


def check(
    conn: sqlite3.Connection, cfg: Config, instance: str, client: ImmichClient
) -> dict[str, int]:
    """Ask Immich what changed since the cursor, and queue what needs tagging.

    An item is queued when it is new to Siftar, when its file changed
    (Immich's checksum), or when the mapping's models never scored it (a
    library check found it, but no tagging has run on it). Not when only its
    details changed: Siftar's own tag writes change ``updatedAt`` too. The
    cursor moves only after a full pass, so a restart halfway reads the same
    items again, which changes nothing.
    """
    st = load(conn, instance)
    verify(conn, instance, client)
    _clear_done(conn, instance)
    versions = _active_versions(conn, cfg)
    cursor = st.get("cursor")
    since = None
    if cursor:
        since = _iso(_ts(cursor) - _dt.timedelta(minutes=cfg.autotag.overlap_minutes))
    types = {AssetType.IMAGE} | ({AssetType.VIDEO} if cfg.video.enabled else set())
    counts: Counter[str] = Counter()
    newest = _ts(cursor) if cursor else None
    found_at = utcnow()
    for items, _ in client.iter_assets(page_size=PAGE_SIZE, updated_after=since):
        with tx(conn):
            ensure_row(conn, instance)
            for a in items:
                counts["seen"] += 1
                if a.updatedAt and (newest is None or _ts(a.updatedAt) > newest):
                    newest = _ts(a.updatedAt)
                if a.isTrashed or a.asset_type not in types:
                    counts["skipped"] += 1
                    continue
                if _note(conn, instance, a, versions, found_at):
                    counts["queued"] += 1
    with tx(conn):
        st = load(conn, instance)  # switched off meanwhile? keep that
        if newest is not None:
            st["cursor"] = _iso(newest)
        st["last_check"] = utcnow()
        st["found_last"] = counts["queued"]
        st["found_total"] = int(st.get("found_total", 0)) + counts["queued"]
        st.pop("error", None)
        _save(conn, instance, st)
    safelog.emit(
        AUTOTAG_CHECKED,
        instance=Ref(instance),
        seen=counts["seen"],
        queued=counts["queued"],
        skipped=counts["skipped"],
    )
    return {k: counts[k] for k in ("seen", "queued", "skipped")}


def _active_versions(conn: sqlite3.Connection, cfg: Config) -> dict[str, str]:
    from .tagging.job import model_versions
    from .tagging.vocab import load_mapping

    try:
        return model_versions(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        return {}


def _scored(
    conn: sqlite3.Connection, instance: str, asset_id: str, versions: dict[str, str]
) -> bool:
    """True if any version of the mapping's models has scored the item.

    A new model version doesn't queue items again: rescoring the library
    after a switch is the operator's own tag job.
    """
    marks = ",".join("?" * len(versions))
    row = conn.execute(
        "SELECT 1 FROM scores WHERE instance = ? AND asset_id = ?"  # noqa: S608
        f" AND model IN ({marks}) LIMIT 1",
        (instance, asset_id, *sorted(versions)),
    ).fetchone()
    return row is not None


def _note(
    conn: sqlite3.Connection, instance: str, a: Any, versions: dict[str, str], found_at: str
) -> bool:
    """Record one item; True if it was queued. Call inside a transaction."""
    asset_id, kind = a.id, a.asset_type.value
    row = conn.execute(
        "SELECT checksum, status FROM assets WHERE instance = ? AND asset_id = ?",
        (instance, asset_id),
    ).fetchone()
    new = row is None
    edited = not new and row["checksum"] is not None and row["checksum"] != a.checksum
    untagged = (
        not new
        and not edited
        and row["status"] != "parked"
        and bool(versions)
        and not _scored(conn, instance, asset_id, versions)
    )
    conn.execute(
        "INSERT INTO assets(instance, asset_id, type, updated_at, seen_at, taken_at, checksum)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(instance, asset_id) DO UPDATE SET"
        "   type = excluded.type, taken_at = excluded.taken_at, seen_at = excluded.seen_at,"
        "   updated_at = excluded.updated_at, checksum = excluded.checksum,"
        "   status = CASE WHEN ? THEN 'new' ELSE assets.status END,"
        "   tries = CASE WHEN ? THEN 0 ELSE assets.tries END",
        (
            instance,
            asset_id,
            kind,
            a.updatedAt,
            found_at,
            a.fileCreatedAt,
            a.checksum,
            edited,
            edited,
        ),
    )
    if not (new or edited or untagged):
        return False
    if edited:
        # The file is different now: its old scores no longer describe it.
        conn.execute("DELETE FROM scores WHERE instance = ? AND asset_id = ?", (instance, asset_id))
    cur = conn.execute(
        "INSERT INTO autotag_queue(instance, asset_id, found_at) VALUES (?, ?, ?)"
        " ON CONFLICT(instance, asset_id) DO NOTHING",
        (instance, asset_id, found_at),
    )
    return cur.rowcount == 1


def _window_batches(
    conn: sqlite3.Connection, instance: str, kind: JobKind = JobKind.TAG
) -> list[tuple[str, int]]:
    """(created at, items) of this server's batches in the last 24 hours, oldest first."""
    since = (_now() - _dt.timedelta(hours=24)).isoformat(timespec="seconds")
    out = []
    for r in conn.execute(
        "SELECT created_at, caps, params FROM jobs WHERE kind = ? AND mode = ? AND instance = ?"
        " AND created_at >= ? AND NOT (state = 'failed' AND pause_reason = 'operator')"
        " ORDER BY id",
        (kind.value, JobMode.LIVE.value, instance, since),
    ):
        if json.loads(r["params"] or "{}").get("auto"):
            out.append((r["created_at"], int(json.loads(r["caps"] or "{}").get("items", 0))))
    return out


def items_today(conn: sqlite3.Connection, instance: str, kind: JobKind = JobKind.TAG) -> int:
    """Items sent to batches on this server in the last 24 hours (a rolling day)."""
    return sum(n for _, n in _window_batches(conn, instance, kind))


def limit_frees_at(
    conn: sqlite3.Connection, cfg: Config, instance: str, kind: JobKind = JobKind.TAG
) -> str | None:
    """When the daily limit next has room, if it is full now."""
    used = 0
    batches = _window_batches(conn, instance, kind)
    total = sum(n for _, n in batches)
    if total < cfg.autotag.max_items_per_day:
        return None
    for at, n in batches:
        used += n
        if total - used < cfg.autotag.max_items_per_day:
            return (_ts(at) + _dt.timedelta(hours=24)).isoformat(timespec="seconds")
    return None


def _finished(
    conn: sqlite3.Connection, instance: str, queue: str = "autotag_queue"
) -> tuple[list[str], list[str]]:
    """Items of finished batches: (those that failed in that batch and will be
    tried again once their retry time comes, the rest)."""
    rows = conn.execute(
        f"SELECT q.asset_id, j.created_at, a.status, a.next_retry FROM {queue} q"  # noqa: S608
        " JOIN jobs j ON j.id = q.job_id"
        " LEFT JOIN assets a ON a.instance = q.instance AND a.asset_id = q.asset_id"
        " WHERE q.instance = ? AND j.state = 'done'",
        (instance,),
    ).fetchall()
    retry = [
        r["asset_id"]
        for r in rows
        if r["status"] == "failed"
        and r["next_retry"] is not None
        and _ts(r["next_retry"]) > _ts(r["created_at"])
    ]
    again = set(retry)
    return retry, [r["asset_id"] for r in rows if r["asset_id"] not in again]


def _clear_done(conn: sqlite3.Connection, instance: str) -> None:
    """Items of finished batches leave the queue. If the server's rules run by
    themselves, those items are next for them (see autorules.py)."""
    from . import autorules

    retry, done = _finished(conn, instance)
    if not retry and not done:
        return
    with tx(conn):
        autorules.hand_on(conn, instance, done)
        conn.executemany(
            "UPDATE autotag_queue SET job_id = NULL WHERE instance = ? AND asset_id = ?",
            [(instance, a) for a in retry],
        )
        conn.executemany(
            "DELETE FROM autotag_queue WHERE instance = ? AND asset_id = ?",
            [(instance, a) for a in done],
        )


def _set_waiting(conn: sqlite3.Connection, instance: str, why: Waiting | None) -> None:
    st = load(conn, instance)
    was = st.get("waiting")
    if why is None:
        st.pop("waiting", None)
    else:
        st["waiting"] = why.value
    if st.get("waiting") != was:
        with tx(conn):
            _save(conn, instance, st)
        if why is not None:
            safelog.emit(AUTOTAG_WAITING, instance=Ref(instance), reason=why)


class Last(enum.Enum):
    """What the newest batch means for the next one."""

    FINE = enum.auto()
    GOES_ON = enum.auto()  # it was paused, and has just been queued again
    NOT_YET = enum.auto()  # paused for something that passes by itself
    PAUSED = enum.auto()  # the operator has to look at it
    FAILED = enum.auto()


def _last_batch(
    conn: sqlite3.Connection, cfg: Config, instance: str, kind: JobKind, queue: str
) -> Last:
    states = (JobState.PAUSED, JobState.FAILED, JobState.DONE, JobState.RUNNING)
    last = _auto_jobs(conn, instance, *states, kind=kind)
    if not last:
        return Last.FINE
    r = last[-1]
    why = r["pause_reason"]
    if r["state"] == JobState.PAUSED.value:
        age = (_now() - _ts(r["updated_at"])).total_seconds()
        if why == PauseReason.KILL_SWITCH.value or (
            why == PauseReason.BREAKER.value and age >= cfg.breaker.cooldown_s
        ):
            with tx(conn):
                conn.execute(
                    "UPDATE jobs SET state = 'pending', pause_reason = NULL, updated_at = ?"
                    " WHERE id = ?",
                    (utcnow(), r["id"]),
                )
            return Last.GOES_ON
        return Last.NOT_YET if why in SELF_HEALING else Last.PAUSED
    if r["state"] == JobState.FAILED.value and why != PauseReason.OPERATOR.value:
        held = conn.execute(
            f"SELECT 1 FROM {queue} WHERE job_id = ? LIMIT 1",  # noqa: S608
            (r["id"],),
        ).fetchone()
        if held:
            return Last.FAILED
    return Last.FINE


def schedule(conn: sqlite3.Connection, cfg: Config, instance: str) -> int | None:
    """Queue the next batch if the server is free and nothing needs the operator.

    Returns the new batch's job id, or None.
    """
    st = load(conn, instance)
    if not st.get("on") or st.get("waiting") == Waiting.IDENTITY_CHANGED.value:
        return None
    _clear_done(conn, instance)
    try:
        fp = fingerprint(conn, cfg, instance)
    except CannotSwitchOn:
        _set_waiting(conn, instance, Waiting.MODELS_CHANGED)
        return None
    if (st.get("approved") or {}).get("fp") != list(fp):
        _set_waiting(conn, instance, Waiting.MODELS_CHANGED)
        return None
    # One job per server at a time, manual jobs included.
    busy = conn.execute(
        "SELECT 1 FROM jobs WHERE instance = ? AND state IN ('pending', 'running') LIMIT 1",
        (instance,),
    ).fetchone()
    if busy:
        return None
    last = _last_batch(conn, cfg, instance, JobKind.TAG, "autotag_queue")
    if last is Last.NOT_YET:
        return None
    if last is Last.PAUSED:
        _set_waiting(conn, instance, Waiting.BATCH_PAUSED)
        return None
    if last is Last.FAILED:
        _set_waiting(conn, instance, Waiting.BATCH_FAILED)
        return None
    _set_waiting(conn, instance, None)
    if last is Last.GOES_ON:
        return None
    with tx(conn):
        # Items of a batch the operator stopped are let go: they stay untagged
        # here, and a normal tag job can still pick them up.
        conn.execute(
            "DELETE FROM autotag_queue WHERE instance = ? AND job_id IN"
            " (SELECT id FROM jobs WHERE state = 'failed' AND pause_reason = 'operator')",
            (instance,),
        )
    left = cfg.autotag.max_items_per_day - items_today(conn, instance)
    if left <= 0:
        return None  # the rest wait for tomorrow, counted on the page
    ids = [
        r["asset_id"]
        for r in conn.execute(
            "SELECT q.asset_id FROM autotag_queue q LEFT JOIN assets a"
            " ON a.instance = q.instance AND a.asset_id = q.asset_id"
            " WHERE q.instance = ? AND q.job_id IS NULL"
            " AND (a.status IS NULL OR a.status != 'failed' OR a.next_retry IS NULL"
            "      OR a.next_retry <= ?)"
            " ORDER BY q.found_at, q.asset_id LIMIT ?",
            (instance, utcnow(), min(cfg.autotag.batch_size, left)),
        )
    ]
    if not ids:
        return None
    jid = create_job(
        conn,
        JobKind.TAG,
        JobMode.LIVE,
        instance=instance,
        rules_version=fp[0],
        caps={
            "max_writes_per_run": cfg.rails.max_writes_per_run,
            "max_tags_per_asset": cfg.rails.max_tags_per_asset,
            "items": len(ids),
        },
        params={"auto": 1, "models": fp[1]},
    )
    with tx(conn):
        conn.executemany(
            "UPDATE autotag_queue SET job_id = ? WHERE instance = ? AND asset_id = ?",
            [(jid, instance, a) for a in ids],
        )
    safelog.emit(AUTOTAG_QUEUED, instance=Ref(instance), job=Ref(f"job-{jid}"), items=len(ids))
    return jid


ClientFactory = Callable[[Config, str], ImmichClient]


def tend(
    conn: sqlite3.Connection,
    cfg: Config,
    client_factory: ClientFactory,
    *,
    force: bool = False,
) -> None:
    """The worker's step for every switched-on server: check if due, then schedule."""
    from . import autorules
    from .server_settings import effective

    if KillSwitch(Path(cfg.siftar.data_dir), conn).engaged():
        return
    cfg = effective(cfg, conn)  # servers added on the web page count too
    for inst in cfg.instances:
        st = load(conn, inst.name)
        if not st.get("on"):
            continue
        tried = [_ts(t) for t in (st.get("last_check"), st.get("last_try")) if t]
        due = (
            force
            or not tried
            or (_now() - max(tried)).total_seconds() >= cfg.autotag.poll_minutes * 60
        )
        if st.get("waiting") == Waiting.IDENTITY_CHANGED.value:
            if due:
                _recheck_identity(conn, cfg, inst.name, client_factory)
            continue
        if due:
            try:
                with client_factory(cfg, inst.name) as client:
                    check(conn, cfg, inst.name, client)
            except RailTripped as trip:
                _note_error(conn, inst.name, trip.reason.value)
                if trip.reason is PauseReason.IDENTITY_CHANGED:
                    _set_waiting(conn, inst.name, Waiting.IDENTITY_CHANGED)
                continue
            except Exception as exc:  # noqa: BLE001 - one server's trouble never stops the worker
                _, code = classify(exc, asset_scoped=False)
                _note_error(conn, inst.name, code.value)
                safelog.emit(AUTOTAG_FAILED, instance=Ref(inst.name), **safelog.exc_fields(exc))
                continue
        # What the last batch tagged is sorted before the next one is tagged.
        autorules.schedule(conn, cfg, inst.name)
        schedule(conn, cfg, inst.name)


def _recheck_identity(
    conn: sqlite3.Connection, cfg: Config, instance: str, client_factory: ClientFactory
) -> None:
    """While waiting on a changed identity, only ask who the server is. Once it
    matches the pin again (accepted, or a small update), checks start again."""
    from .instances import matches

    try:
        with client_factory(cfg, instance) as client:
            same = matches(conn, instance, client.identity())
    except Exception as exc:  # noqa: BLE001 - try again next time
        _, code = classify(exc, asset_scoped=False)
        _note_error(conn, instance, code.value)
        return
    if same:
        st = load(conn, instance)
        st.pop("waiting", None)
        st.pop("error", None)
        with tx(conn):
            _save(conn, instance, st)
    else:
        _note_error(conn, instance, PauseReason.IDENTITY_CHANGED.value)


def _note_error(conn: sqlite3.Connection, instance: str, code: str) -> None:
    st = load(conn, instance)
    st["error"] = code
    st["last_try"] = utcnow()
    with tx(conn):
        _save(conn, instance, st)


# -- a batch (worker) ------------------------------------------------------------


WINDOW_KEY = "autotag.window_key"


def _window_key(conn: sqlite3.Connection) -> bytes:
    key = kv_get(conn, WINDOW_KEY)
    if key is None:
        with tx(conn):
            key = kv_get(conn, WINDOW_KEY) or secrets.token_hex(32)
            kv_set(conn, WINDOW_KEY, key)
    return bytes.fromhex(key)


class WindowStop(SameTagStop):
    """The runaway-tag check over the last ``min_assets`` items the watcher
    tagged on a server, across batches. Tags are kept as short hashes."""

    def __init__(
        self, conn: sqlite3.Connection, instance: str, ratio: float, min_assets: int
    ) -> None:
        super().__init__(ratio, min_assets)
        self.conn = conn
        self.instance = instance
        self._key = _window_key(conn)

    def hashed(self, tag: str) -> str:
        # Keyed with a random secret of this install, so a guessed tag name
        # can't be checked against the table.
        return hmac.new(self._key, tag.encode(), hashlib.sha256).hexdigest()[:12]

    def count(self, tag: str) -> int:
        return self.counts[self.hashed(tag)]

    def observe(self, tag_keys: Iterable[str]) -> None:
        tags = set(tag_keys)
        keys = sorted({self.hashed(t) for t in tags})
        with tx(self.conn):
            row = self.conn.execute(
                "SELECT MAX(seq) FROM autotag_window WHERE instance = ?", (self.instance,)
            ).fetchone()
            seq = (row[0] or 0) + 1
            self.conn.execute(
                "INSERT INTO autotag_window(instance, seq, tag_keys) VALUES (?, ?, ?)",
                (self.instance, seq, " ".join(keys)),
            )
            self.conn.execute(
                "DELETE FROM autotag_window WHERE instance = ? AND seq <= ?",
                (self.instance, seq - self.min_assets),
            )
            rows = self.conn.execute(
                "SELECT tag_keys FROM autotag_window WHERE instance = ?", (self.instance,)
            ).fetchall()
        self.assets = len(rows)
        # Items from before the operator said a tag is right still have it here.
        right = {self.hashed(t) for t in self.ignore}
        self.counts = Counter(k for r in rows for k in r["tag_keys"].split() if k not in right)
        if self.assets < self.min_assets:
            return
        over = {k for k, n in self.counts.items() if n / self.assets > self.ratio}
        if over:
            # For the page: the names of those hashes, from the tags Siftar knows.
            known = tags | registry.cached(self.conn, self.instance).keys()
            self.over |= {t for t in known if self.hashed(t) in over}
            self.crossed()


def is_auto(row: sqlite3.Row) -> bool:
    return bool(json.loads(row["params"] or "{}").get("auto"))


def batch_stale(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> bool:
    """True if the models changed since this batch was queued."""
    try:
        fp = fingerprint(conn, cfg, row["instance"])
    except CannotSwitchOn:
        return True
    params = json.loads(row["params"] or "{}")
    return fp != (row["rules_version"], params.get("models"))


def run_batch(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    *,
    confirm: bool = False,
    scorer_factory: Callable[..., Any] | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    """Score this batch's items with the active models, then tag them for real."""
    from .scoring.job import AssetScorer
    from .tagging.job import Scope, model_versions, run_tag_job, safety_only_models
    from .tagging.vocab import load_mapping

    ids = [
        r["asset_id"]
        for r in conn.execute("SELECT asset_id FROM autotag_queue WHERE job_id = ?", (job_id,))
    ]
    kinds = {
        r["asset_id"]: r["type"]
        for r in conn.execute(
            "SELECT a.asset_id, a.type FROM assets a JOIN autotag_queue q"
            " ON q.instance = a.instance AND q.asset_id = a.asset_id WHERE q.job_id = ?",
            (job_id,),
        )
    }
    mapping = load_mapping(cfg.tagging.mapping)
    kw: dict[str, Any] = {}
    if scorer_factory is not None:
        kw["scorer_factory"] = scorer_factory
    versions = model_versions(conn, mapping)
    # Models outside the mapping that know child-safety labels look as well.
    versions |= safety_only_models(conn, cfg, versions)
    scorers = [AssetScorer(conn, cfg, instance, client, name, **kw) for name in sorted(versions)]

    sorter = _sorter(conn, cfg, instance, client)
    learned = _learned(conn, cfg, instance, client)

    def prepare(asset_id: str, report: Report) -> None:
        nonlocal sorter, learned
        if sorter is not None and not sorter.sorted_now(asset_id):
            try:
                sorter.sort(asset_id, report)
            except ServiceFault:
                # The ML service stopped answering: the rest of the batch runs every model.
                report.add("routing_unavailable")
                sorter.ml.close()
                sorter = None
        for s in scorers:
            if s.runs_on(asset_id) and not s.has(asset_id):
                s.score(asset_id, kinds.get(asset_id), report)
        if learned is not None:
            try:
                learned.score(asset_id, report)
            except ServiceFault:
                # No learned tags for the rest of the batch; "Find new matches" catches up.
                report.add("learned_unavailable")
                learned.emb.ml.close()
                learned = None
            except (AssetFault, ValueError):
                report.add("learned_unreadable")

    stop = WindowStop(conn, instance, cfg.rails.same_tag_ratio, cfg.rails.same_tag_min_assets)
    if confirm:
        # The operator looked and let it go on: the check starts over.
        with tx(conn):
            conn.execute("DELETE FROM autotag_window WHERE instance = ?", (instance,))
    try:
        return run_tag_job(
            conn,
            cfg,
            instance,
            client,
            live=True,
            mapping=mapping,
            job_id=job_id,
            force_shift=confirm,
            scope=Scope(ids, prepare=prepare, stop=stop),
            sleep=sleep,
            clock=clock,
        )
    finally:
        if sorter is not None:
            sorter.ml.close()
        if learned is not None and learned.emb.ml is not None:
            learned.emb.ml.close()


def _learned(conn: sqlite3.Connection, cfg: Config, instance: str, client: ImmichClient) -> Any:
    """A scorer for the server's learned tags that are on, or None (none on, or
    no ML service set). New items get their embeddings from Immich's ML service."""
    from .learned import embed
    from .learned.job import LearnedScorer
    from .learned.store import active

    if not active(conn, instance) or not embed.available(cfg, instance):
        return None
    ml = embed.ml_for(cfg, instance)
    emb = embed.Embeddings(
        conn,
        instance,
        cfg.routing.clip_model,
        client,
        ml,
        cfg.video,
        frame_timeout_s=cfg.timeouts.video_extract_s,
    )
    return LearnedScorer.for_active(conn, instance, emb)


def _sorter(conn: sqlite3.Connection, cfg: Config, instance: str, client: ImmichClient) -> Any:
    """A style sorter for this batch, or None (no ML service set, or it isn't answering).

    Without one every model runs on every item, as before routing existed.
    """
    from .routing.job import Sorter, available, ml_client

    if not available(cfg, instance):
        return None
    ml = ml_client(cfg, instance)
    try:
        return Sorter(conn, cfg, instance, client, ml)
    except SiftarError:
        ml.close()
        return None


# -- the page --------------------------------------------------------------------


def view(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """Counts and times for one server, for the web page. No item ids."""
    st = load(conn, instance)
    waiting = conn.execute(
        "SELECT COUNT(*) FROM autotag_queue WHERE instance = ? AND job_id IS NULL", (instance,)
    ).fetchone()[0]
    in_batch = conn.execute(
        "SELECT COUNT(*) FROM autotag_queue q JOIN jobs j ON j.id = q.job_id"
        " WHERE q.instance = ? AND j.state IN ('pending', 'running', 'paused')",
        (instance,),
    ).fetchone()[0]
    today = items_today(conn, instance)
    cap = cfg.autotag.max_items_per_day
    refused: str | None = None
    dry_run: int | None = None
    try:
        fp = fingerprint(conn, cfg, instance)
        asking = _asking(conn, cfg, instance, fp)
        dry = asking or passed_dry_run(conn, cfg, instance, fp)
        if dry is None:
            refused = Refused.DRY_RUN_REQUIRED.value
        else:
            dry_run = int(dry["id"])
            if asking is not None:
                refused = Refused.TAGS_UNANSWERED.value
            elif st.get("cursor") is None and start_cursor(conn, instance) is None:
                refused = Refused.NEEDS_BACKFILL.value
    except CannotSwitchOn as exc:
        refused = exc.reason.value
    batch = _auto_jobs(conn, instance, JobState.PAUSED, JobState.FAILED)
    paused = batch[-1] if batch and st.get("waiting") in ("batch_paused", "batch_failed") else None
    if not st.get("on"):
        state = "off"
    elif KillSwitch(Path(cfg.siftar.data_dir), conn).engaged():
        state = "paused"
    elif st.get("waiting"):
        state = "waiting_for_you"
    elif today >= cap and waiting:
        state = "daily_cap"
    elif in_batch:
        state = "working"
    else:
        state = "watching"
    return {
        "on": bool(st.get("on")),
        "state": state,
        "waiting_reason": st.get("waiting"),
        "batch": int(paused["id"]) if paused else None,
        "batch_reason": paused["pause_reason"] if paused else None,
        "last_check": st.get("last_check"),
        "error": st.get("error"),
        "found_last": int(st.get("found_last", 0)),
        "found_total": int(st.get("found_total", 0)),
        "waiting": int(waiting),
        "in_batch": int(in_batch),
        "items_today": today,
        "daily_cap": cap,
        # Items past the daily limit (a rolling 24 hours), and when it has room.
        "waiting_over_limit": int(waiting) if today >= cap else 0,
        "limit_frees_at": limit_frees_at(conn, cfg, instance) if waiting else None,
        "poll_minutes": cfg.autotag.poll_minutes,
        "batch_size": cfg.autotag.batch_size,
        "approved_at": (st.get("approved") or {}).get("at"),
        "can_switch_on": refused is None,
        "refused": refused,
        "dry_run": dry_run,
    }


# -- undo a day --------------------------------------------------------------------


class NothingToUndo(SiftarError):
    pass


def day_batches(
    conn: sqlite3.Connection, instance: str, day: str, kind: JobKind = JobKind.TAG
) -> list[int]:
    """Live batches of this server that day (UTC) with changes not yet undone,
    newest first."""
    rows = conn.execute(
        "SELECT DISTINCT j.id, j.params FROM jobs j JOIN ledger l ON l.job_id = j.id"
        " WHERE j.kind = ? AND j.mode = ? AND j.instance = ? AND substr(j.created_at, 1, 10) = ?"
        " AND l.undone_by IS NULL AND l.action NOT LIKE '%.create' ORDER BY j.id DESC",
        (kind.value, JobMode.LIVE.value, instance, day),
    ).fetchall()
    return [int(r["id"]) for r in rows if json.loads(r["params"] or "{}").get("auto")]


def sorted_since(conn: sqlite3.Connection, instance: str, job_ids: Iterable[int]) -> int:
    """How many items of these tag batches still have changes that rules on new
    uploads made. Undoing the tags doesn't take those back."""
    sorters = [
        r["id"]
        for r in _auto_jobs(
            conn,
            instance,
            JobState.DONE,
            JobState.FAILED,
            JobState.PAUSED,
            JobState.RUNNING,
            kind=JobKind.REORGANIZE,
        )
    ]
    out: set[str] = set()
    for j in job_ids:
        rows = conn.execute(
            "SELECT DISTINCT s.asset_id, s.job_id FROM ledger t JOIN ledger s"
            " ON s.instance = t.instance AND s.asset_id = t.asset_id AND s.undone_by IS NULL"
            " WHERE t.job_id = ? AND s.job_id > t.job_id",
            (j,),
        )
        out |= {r["asset_id"] for r in rows if r["job_id"] in set(sorters)}
    return len(out)


def undo_day(
    conn: sqlite3.Connection,
    instance: str,
    day: str,
    *,
    live: bool,
    kind: JobKind = JobKind.TAG,
) -> list[int]:
    """Queue an undo of each of that day's batches, newest first.

    A dry run first: ``live`` needs a finished undo dry run of every batch.
    Each batch keeps its own undo job underneath. Returns the undo jobs' ids.
    """
    targets = day_batches(conn, instance, day, kind)
    if not targets:
        raise NothingToUndo()
    if live:
        tried = {
            json.loads(r["params"] or "{}").get("target")
            for r in conn.execute(
                "SELECT params FROM jobs WHERE kind = ? AND mode = ? AND state = ?"
                " AND instance = ?",
                (JobKind.UNDO.value, JobMode.DRY_RUN.value, JobState.DONE.value, instance),
            )
        }
        if any(t not in tried for t in targets):
            raise CannotSwitchOn(Refused.DRY_RUN_REQUIRED)
    mode = JobMode.LIVE if live else JobMode.DRY_RUN
    return [
        create_job(conn, JobKind.UNDO, mode, instance=instance, params={"target": t})
        for t in targets
    ]
