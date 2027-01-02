"""Settings > Danger zone: clear what Siftar worked out, and keep the settings.

Two clears, both of Siftar's own database only. Neither writes to Immich:

* ``previews``: dry runs that nobody wrote for real, and the counts made for the
  Tag map and for AI apps. All of it is made again by a new dry run.
* ``everything``: the library list, scores, searches, answers, jobs and history.
  Only settings stay, and the two things below.

What no clear removes:

* **The record of changes that are still in Immich.** Undo needs it, and so does
  the rule that Siftar only takes off tags it put on itself: without it, tags
  Siftar wrote would look like the operator's own for good. A run that was undone
  as a whole goes, but not a rules run: an undone one says that Siftar must not
  sort those items by itself again.
* **What the operator said no to**: duplicates that aren't, and piles of no use.
* **Child safety.** Holds and the under-18 list stay, and so do the scores of every
  item a model's scores stop: with those gone, a rule or an AI app could reach
  the item until it is scored again.

Tagging and sorting new uploads is switched off, because with the library list gone
every photo would look new. Switching it on takes a new dry run.

The web page only asks. The worker clears between two jobs, on its main thread,
and only if no job runs or waits. There is no undo, so the page shows the counts
first and asks for the password before everything goes. Counts are all that is reported or logged.
"""

from __future__ import annotations

import enum
import json
import sqlite3
from typing import Any

from . import safelog
from .config import Config
from .db import kv_get, kv_set, tx, utcnow
from .failures import ErrorCode, InvariantBroken, SiftarError
from .jobs import COVERED, JobKind, JobMode, JobState, job_row, stop_now
from .safelog import Event, Level

CLEARED = Event("clear.done")
CLEAR_FAILED = Event("clear.failed", Level.ERROR)

STATE_KV = "clear.state"
# Servers whose own (taught) tags must look at the library again, once the next
# library check has listed it.
RESCORE_KV = "clear.rescore"


class What(enum.StrEnum):
    PREVIEWS = "previews"
    EVERYTHING = "everything"


class State(enum.StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class Refused(enum.StrEnum):
    BUSY = "clear_busy"  # a job runs or is queued
    UNDER_WAY = "clear_under_way"
    NO_WORKER = "clear_no_worker"
    FAULT = "clear_fault"


class ClearRefused(Exception):  # noqa: N818 - an answer for the page, not a fault
    def __init__(self, reason: Refused) -> None:
        self.reason = reason
        super().__init__(reason.value)


PREVIEW_KINDS = (
    JobKind.TAG,
    JobKind.REORGANIZE,
    JobKind.TRANSFER,
    JobKind.OCR,
    JobKind.CAPTION,
    JobKind.SPEECH,
    JobKind.JUDGE,
    JobKind.FIX,
    JobKind.UNDO,
)
# "Every night" goes by the newest dry run of these, so that one stays.
NIGHTLY_KINDS = (JobKind.CAPTION, JobKind.SPEECH, JobKind.JUDGE)

# Every table is in exactly one of the three groups below; test_clear.py checks
# it, so whoever adds a table decides what a clear does with it.
COUNTS = frozenset({"tag_map_counts", "tag_map_pairs", "ai_counts", "ai_own"})
RESULTS = COUNTS | {
    "asset_styles",
    "autorules_queue",
    "autorules_window",
    "autotag_queue",
    "autotag_window",
    "check_items",
    "check_rounds",
    "dup_group_items",
    "dup_groups",
    "dup_searches",
    "dup_videos",
    "embeddings",
    "pile_candidates",
    "pile_searches",
    "photo_fix_items",
    "photo_items",
    "photo_pictures",
    "photo_sure",
    "plans",
    "teach_items",
    "teach_rounds",
    "transfer_lists",
    "ai_log",
    "ai_requests",
}
# Emptied but for some rows: see _everything.
PARTLY = frozenset(
    {
        "ai_change_items",
        "ai_changes",
        "assets",
        "describe_state",
        "jobs",
        "ledger",
        "pile_items",
        "piles",
        "scores",
        "tag_shares",
        "transfers",
    }
)
KEPT = frozenset(
    {
        # settings, and what the operator made themselves
        "ai_connections",
        "ai_hidden",
        "ai_tokens",
        "dup_apart",
        "instances",
        "kv",
        "learned_examples",
        "learned_tags",
        "learned_versions",
        "leave_alone",
        "leave_alone_items",
        "mapping_agreement",
        "mapping_cutoffs",
        "mapping_merges",
        "mapping_saves",
        "mapping_trash_ok",
        "models",
        "rules_saves",
        "server_changes",
        "server_checks",
        "server_health",
        "servers",
        "tag_answers",
        "tag_map",
        "tag_map_apart",
        "teach_answers",
        # sign-in and the security log
        "audit",
        "auth_account",
        "auth_challenges",
        "auth_failures",
        "auth_passkeys",
        "auth_recovery_codes",
        "auth_reset_tokens",
        "auth_sessions",
        "auth_totp",
        # notifications: what was already announced is not announced again
        "notify_changes",
        "notify_channels",
        "notify_conditions",
        "notify_sends",
        "notify_tests",
        # what is Siftar's in Immich, and the checks that compare with it
        "album_ids",
        "holds",
        "mapping_written",
        "owned",
        "people_albums",
        "rule_matches",
        "tag_ids",
        # child safety
        "safety_holds",
        "under_18",
    }
)


# -- asking (the web page) ----------------------------------------------------------


def _busy(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE state IN (?, ?) LIMIT 1",
        (JobState.PENDING.value, JobState.RUNNING.value),
    ).fetchone()
    return row is not None


def _state(conn: sqlite3.Connection) -> dict[str, Any] | None:
    try:
        doc = json.loads(kv_get(conn, STATE_KV) or "null")
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _note(conn: sqlite3.Connection, doc: dict[str, Any]) -> None:
    with tx(conn):
        kv_set(conn, STATE_KV, json.dumps({**doc, "at": utcnow()}, sort_keys=True))


def _under_way(doc: dict[str, Any] | None) -> bool:
    return doc is not None and doc["state"] in (State.WAITING.value, State.RUNNING.value)


def ask(conn: sqlite3.Connection, what: What, *, worker: str) -> None:
    """Have the worker clear. ``worker``: its state, as views.worker says it."""
    if worker != "running":
        raise ClearRefused(Refused.NO_WORKER)
    with tx(conn):
        if _under_way(_state(conn)):
            raise ClearRefused(Refused.UNDER_WAY)
        if _busy(conn):
            raise ClearRefused(Refused.BUSY)
        doc = {"what": what.value, "state": State.WAITING.value, "at": utcnow()}
        kv_set(conn, STATE_KV, json.dumps(doc, sort_keys=True))
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
            (utcnow(), f"clear.{what.value}"),
        )


def view(conn: sqlite3.Connection) -> dict[str, Any]:
    """What each clear would remove, as counts, and how the last one went."""

    def count(sql: str) -> int:
        return int(conn.execute(sql).fetchone()[0])

    kept = _kept_jobs(conn)
    undo = [j for j in kept if job_row(conn, j)["kind"] == JobKind.UNDO.value]
    return {
        "last": _state(conn),
        "busy": _busy(conn),
        "previews": len(_preview_jobs(conn)),
        "everything": {
            "items": count("SELECT COUNT(*) FROM assets"),
            "scores": count("SELECT COUNT(*) FROM scores"),
            "jobs": count("SELECT COUNT(*) FROM jobs") - len(kept),
            "answers": count("SELECT COUNT(*) FROM check_items WHERE answer IS NOT NULL")
            + count(
                "SELECT COUNT(*) FROM pile_items i JOIN piles p ON p.id = i.pile_id"
                " WHERE i.answer IS NOT NULL AND p.hidden = 0"
            )
            + count("SELECT COUNT(*) FROM dup_groups WHERE state = 'same'"),
        },
        # real runs whose changes are still in Immich: these stay in History
        "kept_runs": len(kept) - len(undo),
    }


# -- clearing (the worker) ------------------------------------------------------------


def tend(conn: sqlite3.Connection) -> bool:
    """Clear if the page asked for it. True if it did. Called between jobs, by
    the only thread that starts them."""
    doc = _state(conn)
    if not _under_way(doc):
        return False
    assert doc is not None
    if _busy(conn):
        # Tag new uploads queued a batch meanwhile, or a job runs from the
        # command line. Ask again rather than clear at a surprising moment.
        _note(conn, {**doc, "state": State.FAILED.value, "code": Refused.BUSY.value})
        return False
    what = What(doc["what"])
    _note(conn, {**doc, "state": State.RUNNING.value})
    try:
        counts = _previews(conn) if what is What.PREVIEWS else _everything(conn)
    except ClearRefused as exc:
        _note(conn, {**doc, "state": State.FAILED.value, "code": exc.reason.value})
        return False
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(CLEAR_FAILED, **safelog.exc_fields(exc))
        _note(conn, {**doc, "state": State.FAILED.value, "code": Refused.FAULT.value})
        return False
    _wipe(conn, shrink=what is What.EVERYTHING)
    _note(conn, {**doc, "state": State.DONE.value, "counts": counts})
    safelog.emit(CLEARED, **counts)
    return True


class _Unlinked:
    """A transaction with foreign keys checked once, at its end. With them on,
    each job deleted would look through the whole ledger for its children."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> None:
        self.conn.execute("PRAGMA foreign_keys = OFF")
        # Overwrite what is deleted, so it can't be read from the file later.
        self.conn.execute("PRAGMA secure_delete = ON")
        self.conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, kind, exc, tb) -> None:  # noqa: ANN001
        try:
            if kind is not None:
                self.conn.execute("ROLLBACK")
            elif self.conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                self.conn.execute("ROLLBACK")
                raise InvariantBroken(ErrorCode.DATABASE)
            else:
                self.conn.execute("COMMIT")
        finally:
            self.conn.execute("PRAGMA secure_delete = OFF")
            self.conn.execute("PRAGMA foreign_keys = ON")


def _job_links(conn: sqlite3.Connection) -> list[tuple[str, str, bool]]:
    """(table, column, may be empty) for every reference to a job."""
    out = []
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for t in (r["name"] for r in tables):
        must = {c["name"]: c["notnull"] for c in conn.execute(f"PRAGMA table_info({t})")}
        for f in conn.execute(f"PRAGMA foreign_key_list({t})"):
            if f["table"] == "jobs":
                out.append((t, f["from"], not must[f["from"]]))
    return out


def _forget_jobs(conn: sqlite3.Connection, table: str) -> None:
    """Delete the jobs in the temporary ``table``; what stays forgets them."""
    gone = f"IN (SELECT id FROM temp.{table})"  # noqa: S608 - names from this module only
    for t, col, optional in _job_links(conn):
        if optional:
            conn.execute(f"UPDATE {t} SET {col} = NULL WHERE {col} {gone}")  # noqa: S608
    conn.execute(f"DELETE FROM jobs WHERE id {gone}")  # noqa: S608


def _temp(conn: sqlite3.Connection, table: str, ids: list[int]) -> None:
    conn.execute(f"DROP TABLE IF EXISTS temp.{table}")
    conn.execute(f"CREATE TEMP TABLE {table} (id INTEGER PRIMARY KEY)")
    conn.executemany(f"INSERT INTO temp.{table}(id) VALUES (?)", [(i,) for i in ids])  # noqa: S608


# Links that don't keep a dry run: only a note of where something came from.
_LOOSE = frozenset({("rules_saves", "job_id"), ("plans", "job_id"), ("describe_state", "job_id")})


def _preview_jobs(conn: sqlite3.Connection) -> list[int]:
    """Dry runs to clear: finished, stopped or paused, and never written for
    real (History and the page link a real run to its dry run)."""
    marks = ",".join("?" * len(PREVIEW_KINDS))
    rows = conn.execute(
        "SELECT id, kind, instance, state, params, dismissed_at FROM jobs WHERE mode = ?"  # noqa: S608
        f" AND kind IN ({marks}) AND state NOT IN (?, ?) ORDER BY id DESC",
        (
            JobMode.DRY_RUN.value,
            *[k.value for k in PREVIEW_KINDS],
            JobState.PENDING.value,
            JobState.RUNNING.value,
        ),
    ).fetchall()
    keep: set[int] = set()
    for t, col, _ in _job_links(conn):
        if (t, col) not in _LOOSE:
            found = conn.execute(f"SELECT DISTINCT {col} FROM {t} WHERE {col} IS NOT NULL")  # noqa: S608
            keep |= {int(r[0]) for r in found}
    keep |= _waiting_for_answer(conn)
    newest: set[tuple[str, str, str]] = set()
    nightly = _nightly(conn)
    for r in rows:
        if r["kind"] not in nightly or r["state"] != JobState.DONE.value:
            continue
        if r["dismissed_at"] is not None:
            continue  # a nightly run goes by the one before it
        about = (r["kind"], r["instance"], str(json.loads(r["params"] or "{}").get("model")))
        if about not in newest:
            newest.add(about)
            keep.add(int(r["id"]))
    return [int(r["id"]) for r in rows if int(r["id"]) not in keep]


def can_delete(row: sqlite3.Row) -> bool:
    """Whether this is a transfer's dry run that isn't queued or running. Other
    kinds are left to Dismiss and the clears: more goes by their dry runs."""
    return (
        row["kind"] == JobKind.TRANSFER.value
        and row["mode"] == JobMode.DRY_RUN.value
        and row["state"] not in (JobState.PENDING.value, JobState.RUNNING.value)
    )


def in_use(conn: sqlite3.Connection, job_id: int) -> bool:
    """Whether something Siftar keeps, such as a real run, came from this job."""
    return any(
        conn.execute(f"SELECT 1 FROM {t} WHERE {col} = ? LIMIT 1", (job_id,)).fetchone()  # noqa: S608
        for t, col, _ in _job_links(conn)
    )


def delete_job(conn: sqlite3.Connection, job_id: int) -> None:
    """Delete one job's row for good (see can_delete and in_use). Call inside a
    transaction."""
    conn.execute("PRAGMA secure_delete = ON")  # it may hold an album name or tags
    try:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    finally:
        conn.execute("PRAGMA secure_delete = OFF")


def _waiting_for_answer(conn: sqlite3.Connection) -> set[int]:
    """The newest tag dry run of each server, rules and models, if it still asks
    about a tag on nearly everything. Without it, an older one that asked
    nothing would allow a real run. One that was dismissed counts too: putting
    it aside is no answer."""
    from .tagging import runaway

    seen: set[tuple[str, str | None, str]] = set()
    out: set[int] = set()
    for r in conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND mode = ? AND state = ? ORDER BY id DESC",
        (JobKind.TAG.value, JobMode.DRY_RUN.value, JobState.DONE.value),
    ).fetchall():
        models = str(json.loads(r["params"] or "{}").get("models"))
        about = (r["instance"], r["rules_version"], models)
        if about not in seen:
            seen.add(about)
            if runaway.unanswered(conn, r):
                out.add(int(r["id"]))
    return out


def _nightly(conn: sqlite3.Connection) -> set[str]:
    """The kinds that run by themselves, going by a dry run."""
    from .captions.job import nightly as captions
    from .judge import state as judge
    from .speech.job import nightly as speech

    on = {
        JobKind.CAPTION: captions(conn),
        JobKind.SPEECH: speech(conn),
        JobKind.JUDGE: judge.flag(conn, judge.NIGHTLY_KV) or judge.flag(conn, judge.ALLDAY_KV),
    }
    return {k.value for k in NIGHTLY_KINDS if on[k]}


def _counts(conn: sqlite3.Connection) -> None:
    for t in sorted(COUNTS):
        conn.execute(f"DELETE FROM {t}")  # noqa: S608
    conn.execute("DELETE FROM kv WHERE key LIKE 'tagmap.count.%'")


def _previews(conn: sqlite3.Connection) -> dict[str, int]:
    with _Unlinked(conn):
        if _busy(conn):
            raise ClearRefused(Refused.BUSY)
        jobs = _preview_jobs(conn)
        _temp(conn, "clear_jobs", jobs)
        for t in ("plans", "photo_fix_items"):
            conn.execute(
                f"DELETE FROM {t} WHERE job_id IN (SELECT id FROM temp.clear_jobs)"  # noqa: S608
            )
        _forget_jobs(conn, "clear_jobs")
        _counts(conn)
    return {"previews": len(jobs)}


def _kept_jobs(conn: sqlite3.Connection) -> set[int]:
    """Jobs with a change that wasn't undone, and the undos of a part of them.

    An undo writes its own changes to the ledger, each next to the one it takes
    back. So it goes and stays with the job it was for. A tag or album Siftar made
    doesn't count: Siftar still knows those are its own (``owned``)."""
    some = conn.execute(
        "SELECT DISTINCT l.job_id FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " WHERE l.undone_by IS NULL AND l.action NOT IN ('tag.create', 'album.create')"
        " AND j.kind != ?",
        (JobKind.UNDO.value,),
    )
    # Rules on new uploads pass over what an undone rules run had sorted.
    said_no = conn.execute(
        "SELECT DISTINCT l.job_id FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " WHERE l.undone_by IS NOT NULL AND j.kind = ?",
        (JobKind.REORGANIZE.value,),
    )
    keep = {int(r[0]) for r in (*some, *said_no)}
    undone = conn.execute("SELECT DISTINCT job_id, undone_by FROM ledger WHERE undone_by NOT NULL")
    return keep | {int(r["undone_by"]) for r in undone if int(r["job_id"]) in keep}


def _stopped_for_safety(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    from .tagging.scores import safety_flagged

    rows = conn.execute("SELECT DISTINCT instance, asset_id FROM scores").fetchall()
    return [
        (r["instance"], r["asset_id"])
        for r in rows
        if safety_flagged(conn, r["instance"], r["asset_id"])
    ]


def _last_job(conn: sqlite3.Connection) -> tuple[Any, ...]:
    return tuple(conn.execute("SELECT MAX(id), MAX(updated_at) FROM jobs").fetchone())


def _everything(conn: sqlite3.Connection) -> dict[str, int]:
    # Reading every score takes minutes on a large library, so it is done before
    # the transaction, and only counts if no job came in between.
    before = _last_job(conn)
    stopped = _stopped_for_safety(conn)
    conn.execute("DROP TABLE IF EXISTS temp.clear_stopped")
    conn.execute(
        "CREATE TEMP TABLE clear_stopped (instance TEXT, asset_id TEXT,"
        " PRIMARY KEY (instance, asset_id))"
    )
    conn.executemany("INSERT INTO temp.clear_stopped VALUES (?, ?)", stopped)
    with _Unlinked(conn):
        if _busy(conn) or _last_job(conn) != before:
            raise ClearRefused(Refused.BUSY)
        items = int(conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0])
        kept = _kept_jobs(conn)
        gone = [int(r[0]) for r in conn.execute("SELECT id FROM jobs") if int(r[0]) not in kept]
        _new_uploads_off(conn)
        # No real run goes on after this: what it was going by is gone.
        for r in conn.execute("SELECT * FROM jobs WHERE state = 'paused'").fetchall():
            stop_now(conn, r, keep=False)
        for r in conn.execute("SELECT * FROM jobs WHERE state = 'failed'").fetchall():
            _lose_place(conn, r)
        _temp(conn, "clear_jobs", gone)
        for t in sorted(RESULTS):
            conn.execute(f"DELETE FROM {t}")  # noqa: S608
        conn.execute(
            "DELETE FROM pile_items WHERE pile_id IN (SELECT id FROM piles WHERE hidden = 0)"
        )
        conn.execute("DELETE FROM piles WHERE hidden = 0")
        _counts(conn)
        for t in ("scores", "assets"):
            conn.execute(
                f"DELETE FROM {t} WHERE (instance, asset_id) NOT IN"  # noqa: S608
                " (SELECT instance, asset_id FROM temp.clear_stopped)"
            )
        for t in ("ledger", "transfers"):
            conn.execute(
                f"DELETE FROM {t} WHERE job_id IN (SELECT id FROM temp.clear_jobs)"  # noqa: S608
            )
        # An item with a Siftar block, or one the operator took off, is remembered;
        # one that was only looked at is not.
        conn.execute("DELETE FROM describe_state WHERE mac IS NULL AND released = 0")
        conn.execute(
            "DELETE FROM tag_shares WHERE NOT EXISTS (SELECT 1 FROM ledger l"
            " WHERE l.instance = tag_shares.instance AND l.asset_id = tag_shares.asset_id"
            " AND l.action IN ('tag.add', 'ai.tag_add', 'you.tag_add') AND l.undone_by IS NULL)"
        )
        # A change an AI app made, or a merge it saved, can still be undone.
        conn.execute(
            "DELETE FROM ai_changes WHERE save_id IS NULL AND"
            " (live_job IS NULL OR live_job IN (SELECT id FROM temp.clear_jobs))"
        )
        conn.execute(
            "DELETE FROM ai_change_items WHERE change_id NOT IN (SELECT id FROM ai_changes)"
        )
        _forget_jobs(conn, "clear_jobs")
        taught = conn.execute(
            "SELECT DISTINCT instance FROM learned_tags WHERE active_version IS NOT NULL"
            " ORDER BY instance"
        )
        kv_set(conn, RESCORE_KV, json.dumps([r[0] for r in taught]))
    conn.execute("DROP TABLE temp.clear_stopped")
    return {"items": items, "jobs": len(gone), "runs_kept": len(kept)}


def _new_uploads_off(conn: sqlite3.Connection) -> None:
    """Every photo would look new, so nothing may be tagged or sorted by itself
    until the operator has seen a new dry run."""
    rows = conn.execute(
        "SELECT key, value FROM kv WHERE key LIKE 'autotag:%' OR key LIKE 'autorules:%'"
    ).fetchall()
    for r in rows:
        st = json.loads(r["value"])
        if st.get("on") and r["key"].startswith("autorules:"):
            st["off_at"] = utcnow()
        for k in ("approved", "waiting", "ok_rules"):
            st.pop(k, None)
        kv_set(conn, r["key"], json.dumps({**st, "on": False}, sort_keys=True))


def _lose_place(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    progress = json.loads(row["progress"] or "{}")
    if progress.pop(COVERED, None) is not None:
        conn.execute(
            "UPDATE jobs SET progress = ? WHERE id = ?",
            (json.dumps(progress, sort_keys=True), row["id"]),
        )


def _wipe(conn: sqlite3.Connection, *, shrink: bool) -> None:
    """Empty the write-ahead log too, which still holds the old pages, and after
    clearing everything give the space back."""
    try:
        if shrink:
            # It copies the whole database, which may not fit in memory (db.connect).
            conn.execute("PRAGMA temp_store = FILE")
            try:
                conn.execute("VACUUM")
            finally:
                conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as exc:
        # No room, or someone is reading: it is cleared all the same.
        safelog.emit(CLEAR_FAILED, **safelog.exc_fields(exc))


# -- after clearing everything ------------------------------------------------------------


def go_on(conn: sqlite3.Connection, cfg: Config, job_id: int) -> list[int]:
    """After the first library check since: let the operator's own tags look at
    the library again. Nothing else would ask for that, and a tag run without
    their scores would take those tags off. Queued before the models' jobs, so
    the preview counts them."""
    from .learned import store as lstore
    from .learned.job import queue

    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None or row["kind"] != JobKind.INVENTORY.value or row["state"] != JobState.DONE.value:
        return []
    left = json.loads(kv_get(conn, RESCORE_KV) or "[]")
    if row["instance"] not in left:
        return []
    out = []
    for t in lstore.active(conn, row["instance"]):
        try:
            out.append(queue(conn, t.id, "score"))
        except lstore.LearnedRefused:
            continue  # its examples are gone, or it is being taught right now
    left.remove(row["instance"])
    with tx(conn):
        kv_set(conn, RESCORE_KV, json.dumps(left) if left else None)
    return out
