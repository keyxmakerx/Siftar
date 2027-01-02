"""The ledger: every change Siftar makes, and how to reverse it.

Each write to Immich is recorded with its before and after values, in the same
transaction as the step that made it. Undo reads the ledger backwards and
produces the inverse actions; the writer that applies them lands with tagging.
Repeating a batch is a no-op, because writes are diffed against the ledger.
"""

from __future__ import annotations

import enum
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .db import utcnow


class Action(enum.StrEnum):
    TAG_ADD = "tag.add"
    TAG_REMOVE = "tag.remove"
    TAG_CREATE = "tag.create"
    # A tag an AI app put on or took off (see ai/marks.py). Kept apart from
    # tag.add/remove so the tag plan and the rules never act on it.
    AI_TAG_ADD = "ai.tag_add"
    AI_TAG_REMOVE = "ai.tag_remove"
    # A tag the operator put on or took off themselves on the Photos page (see
    # photos/marks.py). It comes before everything else that decides about tags.
    YOU_TAG_ADD = "you.tag_add"
    YOU_TAG_REMOVE = "you.tag_remove"
    ALBUM_ADD = "album.add"
    ALBUM_REMOVE = "album.remove"
    ALBUM_CREATE = "album.create"
    ALBUM_RENAME = "album.rename"  # a Siftar album's name (before/after: rule titles)
    ALBUM_ADOPT = "album.adopt"  # one of the user's albums, now managed by Siftar
    # An item the user put in a Siftar album, moved by a merge. Kept apart from
    # album.add/remove so the rules never later take it out of its new album.
    ALBUM_MERGE_IN = "album.merge_in"
    ALBUM_MERGE_OUT = "album.merge_out"
    # An item an AI app put in a Siftar album or took out. The rules leave these
    # alone too; the child-safety check takes them out of the album again.
    AI_ALBUM_ADD = "ai.album_add"
    AI_ALBUM_REMOVE = "ai.album_remove"
    # The same on the operator's own tags and albums, if they opened those to an
    # app. Apart, because what they had there themselves is never Siftar's to
    # take off, and comes back on undo whatever Siftar thinks of the item.
    AI_OWN_TAG_ADD = "ai.own_tag_add"
    AI_OWN_TAG_REMOVE = "ai.own_tag_remove"
    AI_OWN_ALBUM_ADD = "ai.own_album_add"
    AI_OWN_ALBUM_REMOVE = "ai.own_album_remove"
    AI_OWN_ALBUM_RENAME = "ai.own_album_rename"  # before/after: its names
    ASSET_UPDATE = "asset.update"  # archive, favourite, rating, visibility
    ASSET_TRASH = "asset.trash"
    ASSET_RESTORE = "asset.restore"
    ASSET_UPLOAD = "asset.upload"  # a copy Siftar made on a transfer target
    ASSET_RETIRE = "asset.retire"  # a moved original, sent to the source's trash
    STACK_CREATE = "stack.create"
    STACK_DELETE = "stack.delete"
    MODEL_SWITCH = "model.switch"  # which version of a model is on (no Immich write)
    MODEL_DELETE = "model.delete"  # a model version's files deleted (no Immich write, no undo)
    # A Siftar block in the description (target: its kind). before/after are
    # fingerprints of the block, never its text; None: no block.
    DESCRIBE = "asset.describe"
    LEARNED_SWITCH = "learned.switch"  # which version of a learned tag is on (no Immich write)


_INVERSE: dict[Action, Action] = {
    Action.TAG_ADD: Action.TAG_REMOVE,
    Action.TAG_REMOVE: Action.TAG_ADD,
    Action.AI_TAG_ADD: Action.AI_TAG_REMOVE,
    Action.AI_TAG_REMOVE: Action.AI_TAG_ADD,
    Action.YOU_TAG_ADD: Action.YOU_TAG_REMOVE,
    Action.YOU_TAG_REMOVE: Action.YOU_TAG_ADD,
    Action.ALBUM_ADD: Action.ALBUM_REMOVE,
    Action.ALBUM_REMOVE: Action.ALBUM_ADD,
    Action.ASSET_UPDATE: Action.ASSET_UPDATE,
    Action.ASSET_TRASH: Action.ASSET_RESTORE,
    Action.ASSET_RESTORE: Action.ASSET_TRASH,
    Action.ASSET_UPLOAD: Action.ASSET_TRASH,  # a copy goes to the target's trash
    Action.ASSET_RETIRE: Action.ASSET_RESTORE,  # a moved original comes back from the trash
    Action.STACK_CREATE: Action.STACK_DELETE,
    Action.ALBUM_RENAME: Action.ALBUM_RENAME,
    Action.DESCRIBE: Action.DESCRIBE,
    Action.ALBUM_MERGE_IN: Action.ALBUM_MERGE_OUT,
    Action.ALBUM_MERGE_OUT: Action.ALBUM_MERGE_IN,
    Action.AI_ALBUM_ADD: Action.AI_ALBUM_REMOVE,
    Action.AI_ALBUM_REMOVE: Action.AI_ALBUM_ADD,
    Action.AI_OWN_TAG_ADD: Action.AI_OWN_TAG_REMOVE,
    Action.AI_OWN_TAG_REMOVE: Action.AI_OWN_TAG_ADD,
    Action.AI_OWN_ALBUM_ADD: Action.AI_OWN_ALBUM_REMOVE,
    Action.AI_OWN_ALBUM_REMOVE: Action.AI_OWN_ALBUM_ADD,
    Action.AI_OWN_ALBUM_RENAME: Action.AI_OWN_ALBUM_RENAME,
    # Created tags and albums are left in place on undo; emptying them is enough,
    # and a later cleanup removes empty Siftar-owned objects.
}


@dataclass(frozen=True)
class Entry:
    id: int
    job_id: int
    batch: int
    instance: str
    asset_id: str | None
    action: Action
    target: str | None
    before: Any
    after: Any


@dataclass(frozen=True)
class Change:
    instance: str
    asset_id: str | None
    action: Action
    target: str | None = None
    before: Any = None
    after: Any = None


def record(conn: sqlite3.Connection, job_id: int, batch: int, change: Change) -> int:
    """Append one change. Call inside the step's transaction."""
    cur = conn.execute(
        "INSERT INTO ledger(job_id, batch, instance, asset_id, action, target, before, after, at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            job_id,
            batch,
            change.instance,
            change.asset_id,
            change.action.value,
            change.target,
            _dump(change.before),
            _dump(change.after),
            utcnow(),
        ),
    )
    return int(cur.lastrowid or 0)


def entries(
    conn: sqlite3.Connection, job_id: int, batch: int | None = None, *, include_undone: bool = False
) -> list[Entry]:
    sql = "SELECT * FROM ledger WHERE job_id = ?"
    args: list[Any] = [job_id]
    if batch is not None:
        sql += " AND batch = ?"
        args.append(batch)
    if not include_undone:
        sql += " AND undone_by IS NULL"
    sql += " ORDER BY id"
    return [_row(r) for r in conn.execute(sql, args)]


def inverse(entries_: Iterable[Entry]) -> list[tuple[Entry, Change]]:
    """The changes that undo ``entries_``, newest first."""
    out: list[tuple[Entry, Change]] = []
    for e in sorted(entries_, key=lambda x: x.id, reverse=True):
        inv = _INVERSE.get(e.action)
        if inv is None:
            continue
        out.append(
            (
                e,
                Change(
                    instance=e.instance,
                    asset_id=e.asset_id,
                    action=inv,
                    target=e.target,
                    before=e.after,
                    after=e.before,
                ),
            )
        )
    return out


def mark_undone(conn: sqlite3.Connection, entry_id: int, undo_job_id: int) -> None:
    conn.execute(
        "UPDATE ledger SET undone_by = ? WHERE id = ? AND undone_by IS NULL",
        (undo_job_id, entry_id),
    )


def current_targets(
    conn: sqlite3.Connection, instance: str, asset_id: str, action_add: Action, action_rm: Action
) -> set[str]:
    """Targets Siftar has applied to an asset and not since removed or undone.

    Used to diff a plan against what Siftar itself wrote, so it only ever
    removes what it added.
    """
    live: set[str] = set()
    rows = conn.execute(
        "SELECT action, target FROM ledger WHERE instance = ? AND asset_id = ?"
        " AND undone_by IS NULL AND action IN (?, ?) ORDER BY id",
        (instance, asset_id, action_add.value, action_rm.value),
    )
    for r in rows:
        if r["target"] is None:
            continue
        if r["action"] == action_add.value:
            live.add(r["target"])
        else:
            live.discard(r["target"])
    return live


def _dump(v: Any) -> str | None:
    return None if v is None else json.dumps(v, sort_keys=True, separators=(",", ":"))


def _row(r: sqlite3.Row) -> Entry:
    return Entry(
        id=r["id"],
        job_id=r["job_id"],
        batch=r["batch"],
        instance=r["instance"],
        asset_id=r["asset_id"],
        action=Action(r["action"]),
        target=r["target"],
        before=None if r["before"] is None else json.loads(r["before"]),
        after=None if r["after"] is None else json.loads(r["after"]),
    )
