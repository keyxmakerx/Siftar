"""The leave-alone list, and which items it covers, in the local database.

An album or a person is kept as the id from its Immich address and a tag by
the name the operator typed. The name of an album or a person is never read.
Which items the list covers is worked out by the worker (see guard.py). Until
it has read a changed list, ``unread`` is true and no picture is shown.
"""

from __future__ import annotations

import enum
import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..db import kv_get, kv_set, tx, utcnow
from ..instances import ensure_row

MAX_ENTRIES = 200  # per server
TARGET_MAX = 500
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


class Kind(enum.StrEnum):
    ALBUM = "album"
    PERSON = "person"
    TAG = "tag"


class State(enum.StrEnum):
    NEW = "new"  # the worker hasn't read it yet
    OK = "ok"
    GONE = "gone"  # not in Immich (any more): jobs stop
    REFUSED = "refused"  # the API key may not read it: jobs stop


class Refused(enum.StrEnum):
    ADDRESS = "leave_address"
    TAG = "leave_tag"
    SIFTARS = "leave_siftars"  # a tag or album of Siftar's own
    THERE = "leave_there"
    MANY = "leave_many"


class LeaveRefused(Exception):  # noqa: N818
    def __init__(self, reason: Refused) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True)
class Why:
    """Why an item is left alone."""

    listed: bool = False
    under_18: bool = False

    def __bool__(self) -> bool:
        return self.listed or self.under_18


class LeftAlone(Exception):  # noqa: N818 - it is an answer, not an error
    """The write was not made. ``asset_id`` is None for an album or a tag."""

    def __init__(self, instance: str, asset_id: str | None = None, why: Why | None = None) -> None:
        self.instance = instance
        self.asset_id = asset_id
        self.why = why or Why(listed=True)
        super().__init__("left alone")


def _key(what: str, instance: str) -> str:
    return f"leave.{what}:{instance}"


# -- the list ------------------------------------------------------------------


def entries(conn: sqlite3.Connection, instance: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM leave_alone WHERE instance = ? ORDER BY id", (instance,)
    ).fetchall()


def ids(conn: sqlite3.Connection, instance: str, kind: Kind) -> set[str]:
    """The ids of the albums or people on the list (for tags: their names)."""
    return {r["target"] for r in entries(conn, instance) if r["kind"] == kind.value}


def _target(conn: sqlite3.Connection, instance: str, kind: Kind, raw: str, parent: str) -> str:
    text = unicodedata.normalize("NFC", raw).strip()
    if kind is Kind.TAG:
        text = text.strip("/")
        if not text or len(text) > TARGET_MAX or any(ord(c) < 32 for c in text):
            raise LeaveRefused(Refused.TAG)
        if text.casefold() == parent.casefold() or text.casefold().startswith(
            parent.casefold() + "/"
        ):
            raise LeaveRefused(Refused.SIFTARS)
        return text
    page = {"album": "albums", "person": "people"}[kind.value]
    m = re.fullmatch(rf"({_UUID})", text.lower()) or re.search(
        rf"/{page}/({_UUID})(?=$|[/?#])", text.lower()
    )
    if m is None:
        raise LeaveRefused(Refused.ADDRESS)
    target = m.group(1)
    if kind is Kind.ALBUM and (
        conn.execute(
            "SELECT 1 FROM owned WHERE instance = ? AND kind = 'album' AND object_id = ?"
            " UNION SELECT 1 FROM album_ids WHERE instance = ? AND album_id = ?",
            (instance, target, instance, target),
        ).fetchone()
    ):
        raise LeaveRefused(Refused.SIFTARS)
    return target


def add(conn: sqlite3.Connection, instance: str, kind: Kind, raw: str, parent: str) -> int:
    with tx(conn):
        ensure_row(conn, instance)
        target = _target(conn, instance, kind, raw, parent)
        have = entries(conn, instance)
        if any(r["kind"] == kind.value and r["target"] == target for r in have):
            raise LeaveRefused(Refused.THERE)
        if len(have) >= MAX_ENTRIES:
            raise LeaveRefused(Refused.MANY)
        cur = conn.execute(
            "INSERT INTO leave_alone(instance, kind, target, state, added_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (instance, kind.value, target, State.NEW.value, utcnow()),
        )
        _changed(conn, instance)
        _audit(conn, "leave.add")
    return int(cur.lastrowid or 0)


def remove(conn: sqlite3.Connection, entry_id: int) -> str:
    """Take an entry off. Returns its server. Earlier dry runs no longer count:
    they didn't show what Siftar would do to the items this lets go."""
    with tx(conn):
        row = conn.execute("SELECT instance FROM leave_alone WHERE id = ?", (entry_id,)).fetchone()
        if row is None:
            raise KeyError("entry")
        instance = str(row["instance"])
        conn.execute("DELETE FROM leave_alone WHERE id = ?", (entry_id,))
        _changed(conn, instance)
        kv_set(conn, _key("loosened", instance), utcnow())
        if not entries(conn, instance):
            conn.execute("DELETE FROM leave_alone_items WHERE instance = ?", (instance,))
        _audit(conn, "leave.remove")
    return instance


def read_again(conn: sqlite3.Connection, instance: str) -> None:
    """Have the worker read the list again soon."""
    with tx(conn):
        _changed(conn, instance)


def _changed(conn: sqlite3.Connection, instance: str) -> None:
    kv_set(conn, _key("version", instance), str(version(conn, instance) + 1))
    kv_set(conn, _key("tried", instance), None)


def _audit(conn: sqlite3.Connection, action: str) -> None:
    conn.execute("INSERT INTO audit(at, actor, action) VALUES (?, 'api', ?)", (utcnow(), action))


def version(conn: sqlite3.Connection, instance: str) -> int:
    return int(kv_get(conn, _key("version", instance)) or 0)


def unread(conn: sqlite3.Connection, instance: str) -> bool:
    """The list isn't known to cover what it should: it changed, or couldn't be read."""
    if conn.execute("SELECT 1 FROM leave_alone WHERE instance = ?", (instance,)).fetchone() is None:
        return False
    return kv_get(conn, _key("read", instance)) != str(version(conn, instance))


def fingerprint(conn: sqlite3.Connection, instance: str) -> list[int]:
    """Changes when what the list or the birthday check covers changes."""
    counts = [_count(conn, t, instance) for t in ("leave_alone_items", "under_18")]
    return [version(conn, instance), int(unread(conn, instance)), *counts]


def _count(conn: sqlite3.Connection, table: str, instance: str) -> int:
    sql = f"SELECT COUNT(*) FROM {table} WHERE instance = ?"  # noqa: S608
    return int(conn.execute(sql, (instance,)).fetchone()[0])


def loosened_since(conn: sqlite3.Connection, instance: str, at: str) -> bool:
    """Whether something came off the list at or after ``at``."""
    last = kv_get(conn, _key("loosened", instance))
    return last is not None and last >= at


# -- which items -----------------------------------------------------------------


def listed(conn: sqlite3.Connection, instance: str, asset_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM leave_alone_items WHERE instance = ? AND asset_id = ?",
            (instance, asset_id),
        ).fetchone()
        is not None
    )


def under_18(conn: sqlite3.Connection, instance: str, asset_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM under_18 WHERE instance = ? AND asset_id = ?", (instance, asset_id)
        ).fetchone()
        is not None
    )


def why(conn: sqlite3.Connection, instance: str, asset_id: str) -> Why:
    return Why(listed(conn, instance, asset_id), under_18(conn, instance, asset_id))


def note(conn: sqlite3.Connection, instance: str, asset_id: str, found: Why) -> None:
    """Keep what a fresh look at one item found. Only ever adds."""
    for table, yes in (("leave_alone_items", found.listed), ("under_18", found.under_18)):
        if yes:
            conn.execute(
                f"INSERT OR IGNORE INTO {table}(instance, asset_id) VALUES (?, ?)",  # noqa: S608
                (instance, asset_id),
            )


def save_list(
    conn: sqlite3.Connection,
    instance: str,
    read_version: int,
    counts: dict[int, int],
    items: Iterable[str],
) -> bool:
    """The list was read in full. False if it changed meanwhile: read it again."""
    with tx(conn):
        if version(conn, instance) != read_version:
            return False
        conn.execute("DELETE FROM leave_alone_items WHERE instance = ?", (instance,))
        conn.executemany(
            "INSERT INTO leave_alone_items(instance, asset_id) VALUES (?, ?)",
            [(instance, a) for a in items],
        )
        conn.executemany(
            "UPDATE leave_alone SET state = ?, items = ? WHERE id = ?",
            [(State.OK.value, n, i) for i, n in counts.items()],
        )
        kv_set(conn, _key("read", instance), str(read_version))
    return True


def fail_entry(conn: sqlite3.Connection, instance: str, entry_id: int, state: State) -> None:
    """An entry can't be read. The items known so far stay covered."""
    with tx(conn):
        conn.execute("UPDATE leave_alone SET state = ? WHERE id = ?", (state.value, entry_id))
        kv_set(conn, _key("read", instance), None)


def save_under_18(
    conn: sqlite3.Connection, instance: str, seen: set[str], minors: set[str]
) -> None:
    """The library was read. Items it didn't list keep the answer they had."""
    with tx(conn):
        have = {
            r["asset_id"]
            for r in conn.execute("SELECT asset_id FROM under_18 WHERE instance = ?", (instance,))
        }
        conn.executemany(
            "DELETE FROM under_18 WHERE instance = ? AND asset_id = ?",
            [(instance, a) for a in (have & seen) - minors],
        )
        conn.executemany(
            "INSERT INTO under_18(instance, asset_id) VALUES (?, ?)",
            [(instance, a) for a in minors - have],
        )
        kv_set(conn, _key("birthdays", instance), f"ok {utcnow()}")


def no_birthdays(conn: sqlite3.Connection, instance: str) -> None:
    with tx(conn):
        kv_set(conn, _key("birthdays", instance), f"unavailable {utcnow()}")


def birthdays(conn: sqlite3.Connection, instance: str) -> tuple[str, str | None]:
    """(ok, unavailable or never, when the library was last read for it)."""
    state, _, at = (kv_get(conn, _key("birthdays", instance)) or "never").partition(" ")
    return state, at or None


def tried(conn: sqlite3.Connection, instance: str) -> str | None:
    return kv_get(conn, _key("tried", instance))


def note_try(conn: sqlite3.Connection, instance: str) -> None:
    with tx(conn):
        kv_set(conn, _key("tried", instance), utcnow())


# -- the page ----------------------------------------------------------------------


def view(conn: sqlite3.Connection, instance: str) -> dict[str, Any]:
    state, at = birthdays(conn, instance)
    return {
        "instance": instance,
        "entries": [
            {k: r[k] for k in ("id", "kind", "target", "state", "items")}
            for r in entries(conn, instance)
        ],
        "items": _count(conn, "leave_alone_items", instance),
        "reading": unread(conn, instance) and tried(conn, instance) is None,
        "unread": unread(conn, instance),
        "birthdays": {"state": state, "at": at, "items": _count(conn, "under_18", instance)},
    }
