"""Rules on new uploads: sort what Tag new uploads has just tagged.

Off for every server until the operator switches it on. Once on, the items of
each finished batch of tag new uploads (see autotag.py) wait here, and a small
live rules job sorts just those. It does albums and details only (see
``rules.model.automatic``), and only on items no rules run has touched, so it
never takes anything back.

Safety:

* Switching on needs a recent full dry run of the rules, merges and tag setup
  in use now, and a full real run of the same that wasn't undone. A dry
  run with nothing to change is as good as a real run.
* If any of these change, or that real run is undone, new items wait until the
  operator approves again, which needs the same.
* Each batch is an ordinary live rules job: ledger rows, Undo, the write
  budget, the kill switch, the breaker, the identity check, the leave-alone
  list and the child-safety filter all apply.
* The rules job's large-change stop counts a share of the library, which a
  small batch never reaches. So ``Window`` compares how often each rule matched
  the last few new items with how often it matches in the library.
* Immich finds out who is on a photo some time after the upload. When a rule
  only waits for that, or for an item Immich hasn't read yet, the item is looked
  at again after an hour, a day and three more days (``LATER``). Those looks go
  through the same checks and only add things.

State is one kv row for each server (``autorules:<server>``). Only ids, times,
hashes and counts are kept.
"""

from __future__ import annotations

import datetime as _dt
import enum
import json
import sqlite3
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import autotag, safelog
from .config import Config
from .db import kv_get, kv_set, tx, utcnow
from .failures import SiftarError
from .immich.client import ImmichClient
from .instances import ensure_row
from .jobs import JobKind, JobMode, JobResult, JobState, create_job
from .leave import store as leave
from .rails import KillSwitch, PauseReason, RailTripped
from .rules.job import DUPLICATES, HITS_KEY, Scope, note_rules, run_rules_job, run_version
from .rules.model import Rules, automatic, load_rules
from .safelog import Event, Level, Ref
from .tagging.job import tag_rules_version

KIND = JobKind.REORGANIZE
QUEUE = "autorules_queue"

# A queued item whose time has come (strftime: the way utcnow writes it).
DUE = "(q.due_at IS NULL OR q.due_at <= strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))"

# When an item is looked at again, counted from the look before.
LATER = (_dt.timedelta(hours=1), _dt.timedelta(days=1), _dt.timedelta(days=3))

AUTORULES_QUEUED = Event("autorules.batch_queued")
AUTORULES_WAITING = Event("autorules.waiting", Level.WARNING)

# What a dry run counts when a real run would change something.
_CHANGES = (
    "assets_changed",
    "stacks_to_make",
    "items_to_merge",
    "albums_to_adopt",
    "albums_to_rename",
)


class Refused(enum.StrEnum):
    """Why it can't be switched on (or approved) right now."""

    TAGGING_OFF = "tagging_off"  # tag new uploads is off on this server
    RULES_MISSING = "rules_missing"
    NO_RULES = "no_rules"  # no rule that may run by itself
    DRY_RUN_REQUIRED = "dry_run_required"
    NEEDS_REAL_RUN = "needs_real_run"


class Waiting(enum.StrEnum):
    """Why it is on, but waiting for the operator."""

    RULES_CHANGED = "rules_changed"  # the rules, merges or tags changed, or the run was undone
    BATCH_PAUSED = "batch_paused"
    BATCH_FAILED = "batch_failed"


class CannotSwitchOn(SiftarError):
    def __init__(self, reason: Refused, dry_run: int | None = None) -> None:
        self.reason = reason
        self.dry_run = dry_run  # the one to write for real, if that is what's missing
        super().__init__()


# -- state ---------------------------------------------------------------------


def _key(instance: str) -> str:
    return f"autorules:{instance}"


def load(conn: sqlite3.Connection, instance: str) -> dict[str, Any]:
    raw = kv_get(conn, _key(instance))
    st: dict[str, Any] = json.loads(raw) if raw else {}
    st.setdefault("on", False)
    return st


def _save(conn: sqlite3.Connection, instance: str, st: dict[str, Any]) -> None:
    """Call inside a transaction."""
    kv_set(conn, _key(instance), json.dumps(st, sort_keys=True))


# -- what has to be in place -----------------------------------------------------


def _rules(cfg: Config) -> Rules:
    try:
        return load_rules(cfg.rules.file)
    except (OSError, ValueError):
        raise CannotSwitchOn(Refused.RULES_MISSING) from None


def fingerprint(conn: sqlite3.Connection, cfg: Config, instance: str) -> tuple[str, str]:
    """(rules version, tag setup) in use now. The first covers merged tags, the
    second the mapping, the server's own tags and the second opinions."""
    if not cfg.rules.file.exists():
        raise CannotSwitchOn(Refused.RULES_MISSING)
    return (
        run_version(conn, cfg.rules.file),
        tag_rules_version(conn, cfg.tagging.mapping, instance),
    )


def _params(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["params"] or "{}")


def _with_duplicates(version: str) -> tuple[str, str]:
    """The same rules, whatever was said about duplicate videos: those are for
    runs over the whole library, never for new uploads."""
    return version, f"{version}{DUPLICATES}%"


def passed_dry_run(
    conn: sqlite3.Connection, cfg: Config, instance: str, fp: tuple[str, str]
) -> sqlite3.Row | None:
    """The newest finished rules dry run of this fingerprint, if it still counts."""
    limit = _dt.timedelta(hours=cfg.tagging.dry_run_max_age_h)
    for r in conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND state = ?"
        " AND (rules_version = ? OR rules_version LIKE ?) AND dismissed_at IS NULL"
        " ORDER BY id DESC LIMIT 50",
        (
            KIND.value,
            JobMode.DRY_RUN.value,
            instance,
            JobState.DONE.value,
            *_with_duplicates(fp[0]),
        ),
    ):
        if _params(r).get("tags") != fp[1]:
            continue
        old = autotag._now() - autotag._ts(r["updated_at"]) > limit
        return None if old or leave.loosened_since(conn, instance, r["updated_at"]) else r
    return None


def rule_numbers(params: dict[str, Any], key: str) -> list[int]:
    """The rules a job noted (see rules.job.note_rules), as numbers."""
    return [int(n) for n in str(params.get(key) or "").split()]


def _undone(conn: sqlite3.Connection, job_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM ledger WHERE job_id = ? AND undone_by IS NOT NULL LIMIT 1", (job_id,)
    ).fetchone()
    return row is not None


def _applied(conn: sqlite3.Connection, instance: str, dry: sqlite3.Row) -> sqlite3.Row | None:
    """The run that brought the whole library in line with these rules: the last
    full real run with the same rules and tag setup, or the dry run itself if it
    found nothing to change. New items since that real run don't matter."""
    counts = json.loads(dry["counters"] or "{}")
    if not any(counts.get(k) for k in _CHANGES):
        return dry
    for r in conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND state = ?"
        " AND (rules_version = ? OR rules_version LIKE ?) ORDER BY id DESC",
        (
            KIND.value,
            JobMode.LIVE.value,
            instance,
            JobState.DONE.value,
            *_with_duplicates(dry["rules_version"].split(DUPLICATES)[0]),
        ),
    ):
        p = _params(r)
        same = p.get("tags") == _params(dry).get("tags")
        if same and not p.get("auto") and not _undone(conn, r["id"]):
            return r
    return None


def _ready(
    conn: sqlite3.Connection, cfg: Config, instance: str
) -> tuple[tuple[str, str], sqlite3.Row, sqlite3.Row]:
    """(fingerprint, dry run, applied run), or raises CannotSwitchOn."""
    if not autotag.load(conn, instance).get("on"):
        raise CannotSwitchOn(Refused.TAGGING_OFF)
    if not any(r.enabled for r in automatic(_rules(cfg)).rules):
        raise CannotSwitchOn(Refused.NO_RULES)
    fp = fingerprint(conn, cfg, instance)
    dry = passed_dry_run(conn, cfg, instance, fp)
    if dry is None:
        raise CannotSwitchOn(Refused.DRY_RUN_REQUIRED)
    run = _applied(conn, instance, dry)
    if run is None:
        raise CannotSwitchOn(Refused.NEEDS_REAL_RUN, int(dry["id"]))
    return fp, dry, run


def _shares(dry: sqlite3.Row) -> dict[str, float]:
    """How much of the library each rule matched in the dry run: place -> share."""
    counts = json.loads(dry["counters"] or "{}")
    total = counts.get(HITS_KEY + "all", 0)
    head = HITS_KEY + "r"
    return {k[len(head) :]: n / total for k, n in counts.items() if k.startswith(head) and total}


# -- switching on and off --------------------------------------------------------


def _release(conn: sqlite3.Connection, instance: str, job_ids: Iterable[int]) -> None:
    """The items of these batches wait again. Call inside a transaction."""
    for jid in job_ids:
        conn.execute(
            "UPDATE jobs SET state = 'failed', pause_reason = 'operator', updated_at = ?"
            " WHERE id = ? AND state IN ('pending', 'paused')",
            (utcnow(), jid),
        )
        conn.execute(
            "UPDATE autorules_queue SET first_job = COALESCE(first_job, job_id), job_id = NULL"
            " WHERE instance = ? AND job_id = ?",
            (instance, jid),
        )


def switch_on(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """Switch on (or approve again after a change). Raises CannotSwitchOn."""
    # All of it is read inside the transaction, as in autotag.switch_on.
    with tx(conn):
        fp, dry, run = _ready(conn, cfg, instance)
        st = load(conn, instance)
        changed = (st.get("approved") or {}).get("fp") != list(fp)
        was_on = bool(st["on"])
        ensure_row(conn, instance)
        if changed:
            stale = autotag._auto_jobs(conn, instance, JobState.PENDING, JobState.PAUSED, kind=KIND)
            _release(conn, instance, [r["id"] for r in stale])
            conn.execute("DELETE FROM autorules_window WHERE instance = ?", (instance,))
            st.pop("ok_rules", None)
        # A failed batch is tried again: its items wait for the next one.
        failed = conn.execute(
            "SELECT DISTINCT job_id FROM autorules_queue WHERE instance = ? AND job_id IN"
            " (SELECT id FROM jobs WHERE state = 'failed')",
            (instance,),
        ).fetchall()
        _release(conn, instance, [r["job_id"] for r in failed])
        st.update(
            on=True,
            approved={
                "fp": list(fp),
                "dry_run": int(dry["id"]),
                "run": int(run["id"]),
                "shares": _shares(dry),
                "at": utcnow(),
            },
        )
        st.pop("waiting", None)
        _save(conn, instance, st)
        if not was_on:
            _catch_up(conn, instance, max(run["created_at"], st.get("off_at") or ""))
    return st


def _catch_up(conn: sqlite3.Connection, instance: str, since: str) -> None:
    """Items tag new uploads tagged since the library was last sorted, while
    this was off. Call inside a transaction."""
    batches = [
        r["id"]
        for r in autotag._auto_jobs(conn, instance, JobState.DONE)
        if r["updated_at"] >= since
    ]
    for jid in batches:
        ids = conn.execute(
            "SELECT DISTINCT asset_id FROM ledger WHERE job_id = ? AND instance = ?"
            " AND action = 'tag.add' AND undone_by IS NULL AND asset_id IS NOT NULL",
            (jid, instance),
        ).fetchall()
        _add(conn, instance, [r["asset_id"] for r in ids])


def switch_off(conn: sqlite3.Connection, instance: str) -> dict[str, Any]:
    """Switch off. A batch already running finishes; queued ones are stopped.
    Items found so far keep waiting, for when it is switched on again; later
    looks at items already sorted are dropped."""
    autotag._clear_done(conn, instance)  # what is tagged by now still counts as found
    st = load(conn, instance)
    with tx(conn):
        pending = autotag._auto_jobs(conn, instance, JobState.PENDING, kind=KIND)
        _release(conn, instance, [r["id"] for r in pending])
        conn.execute(
            "DELETE FROM autorules_queue WHERE instance = ? AND looks > 0 AND job_id IS NULL",
            (instance,),
        )
        if st["on"]:
            st["off_at"] = utcnow()
        st["on"] = False
        st.pop("waiting", None)
        _save(conn, instance, st)
    return st


# -- batches (worker) ------------------------------------------------------------


def _add(conn: sqlite3.Connection, instance: str, asset_ids: Iterable[str]) -> None:
    now = utcnow()
    conn.executemany(
        "INSERT INTO autorules_queue(instance, asset_id, found_at) VALUES (?, ?, ?)"
        " ON CONFLICT(instance, asset_id) DO NOTHING",
        [(instance, a, now) for a in asset_ids],
    )


def hand_on(conn: sqlite3.Connection, instance: str, asset_ids: list[str]) -> None:
    """Tag new uploads is done with these items. Call inside a transaction."""
    if asset_ids and load(conn, instance)["on"]:
        _add(conn, instance, asset_ids)


def _clear_done(conn: sqlite3.Connection, instance: str) -> None:
    retry, done = autotag._finished(conn, instance, QUEUE)
    if not retry and not done:
        return
    with tx(conn):
        conn.executemany(
            "UPDATE autorules_queue SET first_job = COALESCE(first_job, job_id), job_id = NULL"
            " WHERE instance = ? AND asset_id = ?",
            [(instance, a) for a in retry],
        )
        on = load(conn, instance)["on"]
        for a in done:
            row = conn.execute(
                "SELECT looks, again FROM autorules_queue WHERE instance = ? AND asset_id = ?",
                (instance, a),
            ).fetchone()
            if on and row["again"] and row["looks"] < len(LATER):
                due = _dt.datetime.now(_dt.UTC) + LATER[row["looks"]]
                conn.execute(
                    "UPDATE autorules_queue SET job_id = NULL, first_job = NULL, again = 0,"
                    " looks = looks + 1, due_at = ? WHERE instance = ? AND asset_id = ?",
                    (due.isoformat(timespec="seconds"), instance, a),
                )
            else:
                conn.execute(
                    "DELETE FROM autorules_queue WHERE instance = ? AND asset_id = ?",
                    (instance, a),
                )


def _set_waiting(conn: sqlite3.Connection, instance: str, why: Waiting | None) -> None:
    st = load(conn, instance)
    if st.get("waiting") == (why.value if why else None):
        return
    if why is None:
        st.pop("waiting", None)
    else:
        st["waiting"] = why.value
    with tx(conn):
        _save(conn, instance, st)
    if why is not None:
        safelog.emit(AUTORULES_WAITING, instance=Ref(instance), reason=why)


def _still_approved(
    conn: sqlite3.Connection, cfg: Config, instance: str, st: dict[str, Any]
) -> bool:
    ok = st.get("approved") or {}
    try:
        fp = fingerprint(conn, cfg, instance)
    except CannotSwitchOn:
        return False
    return ok.get("fp") == list(fp) and not _undone(conn, int(ok["run"]))


def schedule(conn: sqlite3.Connection, cfg: Config, instance: str) -> int | None:
    """Queue the next batch if the server is free and nothing needs the operator.
    Runs only while tag new uploads is on. Returns the new job's id, or None."""
    st = load(conn, instance)
    tagging = autotag.load(conn, instance)
    if not st["on"] or not tagging.get("on"):
        return None
    if tagging.get("waiting") == autotag.Waiting.IDENTITY_CHANGED.value:
        return None
    autotag._clear_done(conn, instance)
    _clear_done(conn, instance)
    if not _still_approved(conn, cfg, instance, st):
        _set_waiting(conn, instance, Waiting.RULES_CHANGED)
        return None
    busy = conn.execute(
        "SELECT 1 FROM jobs WHERE instance = ? AND state IN ('pending', 'running') LIMIT 1",
        (instance,),
    ).fetchone()
    if busy:
        return None
    last = autotag._last_batch(conn, cfg, instance, KIND, QUEUE)
    if last is autotag.Last.NOT_YET:
        return None
    if last is autotag.Last.PAUSED:
        _set_waiting(conn, instance, Waiting.BATCH_PAUSED)
        return None
    if last is autotag.Last.FAILED:
        _set_waiting(conn, instance, Waiting.BATCH_FAILED)
        return None
    _set_waiting(conn, instance, None)
    if last is autotag.Last.GOES_ON:
        return None
    with tx(conn):
        # Items of a batch the operator stopped are let go: a normal rules run
        # can still sort them.
        conn.execute(
            "DELETE FROM autorules_queue WHERE instance = ? AND job_id IN"
            " (SELECT id FROM jobs WHERE state = 'failed' AND pause_reason = 'operator')",
            (instance,),
        )
    left = cfg.autotag.max_items_per_day - autotag.items_today(conn, instance, KIND)
    if left <= 0:
        return None
    ids = [
        r["asset_id"]
        for r in conn.execute(
            "SELECT q.asset_id FROM autorules_queue q LEFT JOIN assets a"
            " ON a.instance = q.instance AND a.asset_id = q.asset_id"
            " WHERE q.instance = ? AND q.job_id IS NULL"
            " AND (q.due_at IS NULL OR q.due_at <= ?)"
            " AND (a.status IS NULL OR a.status != 'failed' OR a.next_retry IS NULL"
            "      OR a.next_retry <= ?)"
            " ORDER BY q.looks > 0, q.found_at, q.asset_id LIMIT ?",
            (instance, utcnow(), utcnow(), min(cfg.autotag.batch_size, left)),
        )
    ]
    if not ids:
        return None
    fp = st["approved"]["fp"]
    jid = create_job(
        conn,
        KIND,
        JobMode.LIVE,
        instance=instance,
        rules_version=fp[0],
        caps={"max_writes_per_run": cfg.rails.max_writes_per_run, "items": len(ids)},
        params={"auto": 1, "tags": fp[1]},
    )
    with tx(conn):
        conn.executemany(
            "UPDATE autorules_queue SET job_id = ? WHERE instance = ? AND asset_id = ?",
            [(jid, instance, a) for a in ids],
        )
    safelog.emit(AUTORULES_QUEUED, instance=Ref(instance), job=Ref(f"job-{jid}"), items=len(ids))
    return jid


class Window:
    """Pauses a batch when a rule matches far more of the last few new items
    than of the library: a sign of a broken tag, or of a very unusual import.

    The operator's go-ahead holds for that rule until its share is back to
    normal, so one import asks once."""

    def __init__(self, conn: sqlite3.Connection, cfg: Config, instance: str) -> None:
        self.conn = conn
        self.instance = instance
        self.size = cfg.rails.same_tag_min_assets
        self.jump = cfg.rails.rule_jump_ratio
        self.confirmed = False
        self.job_id: int | None = None  # the batch, to note which rules a pause is about
        self.second: frozenset[str] = frozenset()  # items looked at before

    def observe(self, matched: dict[str, list[int]]) -> None:
        conn, inst = self.conn, self.instance
        with tx(conn):
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM autorules_window WHERE instance = ?", (inst,)
            ).fetchone()[0]
            for n, (asset_id, rules) in enumerate(sorted(matched.items()), start=1):
                if asset_id in self.second:
                    # Counted before: put right if it is still in the window.
                    conn.execute(
                        "UPDATE autorules_window SET rules = ? WHERE instance = ? AND asset_id = ?",
                        (" ".join(str(i) for i in rules), inst, asset_id),
                    )
                    continue
                # A batch that goes on after a pause is counted once.
                conn.execute(
                    "INSERT INTO autorules_window(instance, asset_id, seq, rules)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT(instance, asset_id)"
                    " DO UPDATE SET seq = excluded.seq, rules = excluded.rules",
                    (inst, asset_id, seq + n, " ".join(str(i) for i in rules)),
                )
            conn.execute(
                "DELETE FROM autorules_window WHERE instance = ? AND asset_id NOT IN"
                " (SELECT asset_id FROM autorules_window WHERE instance = ?"
                "  ORDER BY seq DESC LIMIT ?)",
                (inst, inst, self.size),
            )
            rows = conn.execute(
                "SELECT rules FROM autorules_window WHERE instance = ?", (inst,)
            ).fetchall()
            if len(rows) < self.size:
                return
            counts = Counter(i for r in rows for i in r["rules"].split())
            st = load(conn, inst)
            usual = (st.get("approved") or {}).get("shares") or {}
            high = {i for i, n in counts.items() if n / len(rows) > usual.get(i, 0) + self.jump}
            ok = high if self.confirmed else high & set(st.get("ok_rules") or [])
            st["ok_rules"] = sorted(ok)
            _save(conn, inst, st)
        if high - ok:
            if self.job_id is not None:
                note_rules(conn, self.job_id, "rules_at", [int(i) for i in high - ok])
            raise RailTripped(PauseReason.RULE_JUMP)


def batch_stale(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> bool:
    """True if the rules or tags changed since this batch was queued, or the
    real run behind the approval was undone."""
    st = load(conn, row["instance"])
    fp = [row["rules_version"], _params(row).get("tags")]
    return (st.get("approved") or {}).get("fp") != fp or not _still_approved(
        conn, cfg, row["instance"], st
    )


def run_batch(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    *,
    confirm: bool = False,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    """Sort this batch's items for real."""
    rows = conn.execute(
        "SELECT asset_id, first_job, looks FROM autorules_queue WHERE job_id = ?", (job_id,)
    ).fetchall()
    items = {r["asset_id"]: int(r["first_job"] or job_id) for r in rows}
    second = frozenset(r["asset_id"] for r in rows if r["looks"] > 0)

    def again(asset_id: str) -> None:
        with tx(conn):
            conn.execute(
                "UPDATE autorules_queue SET again = 1 WHERE instance = ? AND asset_id = ?",
                (instance, asset_id),
            )

    window = Window(conn, cfg, instance)
    window.job_id = job_id
    window.second = second
    window.confirmed = confirm
    return run_rules_job(
        conn,
        cfg,
        instance,
        client,
        live=True,
        job_id=job_id,
        scope=Scope(items, window.observe, second, again),
        sleep=sleep,
        clock=clock,
    )


# -- the page --------------------------------------------------------------------


def _left_out(cfg: Config) -> dict[str, int]:
    """How many rules run by themselves, and what only runs when you start it."""
    try:
        rules = _rules(cfg)
    except CannotSwitchOn:
        return {"rules": 0, "trash": 0, "stack": 0, "albums": 0, "duplicates": 0}
    on = [r for r in rules.rules if r.enabled]
    return {
        "rules": sum(1 for r in automatic(rules).rules if r.enabled),
        "trash": sum(1 for r in on if r.then.trash),
        "stack": sum(1 for r in on if r.then.stack),
        "albums": sum(1 for a in rules.albums if a.enabled),
        "duplicates": int(rules.dup_mode() is not None),
    }


def view(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """Counts and times for one server, for the web page. No item ids or names."""
    st = load(conn, instance)

    def count(where: str) -> int:
        sql = f"SELECT COUNT(*) FROM autorules_queue q {where}"  # noqa: S608
        return int(conn.execute(sql, (instance,)).fetchone()[0])

    waiting = count(f"WHERE q.instance = ? AND q.job_id IS NULL AND {DUE}")
    later = count(f"WHERE q.instance = ? AND q.job_id IS NULL AND NOT {DUE}")
    in_batch = count(
        "JOIN jobs j ON j.id = q.job_id WHERE q.instance = ?"
        " AND j.state IN ('pending', 'running', 'paused')"
    )
    today = autotag.items_today(conn, instance, KIND)
    cap = cfg.autotag.max_items_per_day
    refused: str | None = None
    dry_run: int | None = None
    try:
        dry_run = int(_ready(conn, cfg, instance)[1]["id"])
    except CannotSwitchOn as exc:
        refused, dry_run = exc.reason.value, exc.dry_run
    stuck = None
    if st.get("waiting") in (Waiting.BATCH_PAUSED.value, Waiting.BATCH_FAILED.value):
        rows = autotag._auto_jobs(conn, instance, JobState.PAUSED, JobState.FAILED, kind=KIND)
        stuck = rows[-1] if rows else None
    if not st["on"]:
        state = "off"
    elif not autotag.load(conn, instance).get("on"):
        state = "tagging_off"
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
        "on": bool(st["on"]),
        "state": state,
        "waiting_reason": st.get("waiting"),
        "batch": int(stuck["id"]) if stuck else None,
        "batch_reason": stuck["pause_reason"] if stuck else None,
        "batch_rules": rule_numbers(_params(stuck), "rules_at") if stuck else [],
        "waiting": waiting + in_batch,
        # items to look at again, once Immich may know who is on them
        "later": later,
        "items_today": today,
        "limit_frees_at": autotag.limit_frees_at(conn, cfg, instance, KIND) if waiting else None,
        "approved_at": (st.get("approved") or {}).get("at"),
        "can_switch_on": refused is None,
        "refused": refused,
        "dry_run": dry_run,
        "runs": _left_out(cfg),
    }
