"""Tags and album places an AI app changed, kept apart from the tag plan.

They have their own ledger actions, so nothing else mistakes them for what a
model or a rule decided:

* the tag writer never takes a tag off because an AI app put it on, and never
  puts one back that an AI app took off,
* a rule reads what the models decided, and sends an item to the trash only if
  it still matches with the AI changes counted in: an AI app can keep an item
  out of the trash, never put one there,
* the child-safety check takes an item's AI tags off, and takes it out of the
  albums an AI app put it in.

The last entry wins. Entries an undo wrote don't count: undoing a change puts
back what was there before it, not a mark that says the opposite. A removal
the child-safety check wrote only ends the mark, so once the item is cleared
the tag plan alone decides again.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from ..inventory import seen_since
from ..ledger import Action
from ..photos import marks as yours

_OFF_MARK = "ai_change"  # only a change an app asked for marks a tag "taken off"


def _marks(
    conn: sqlite3.Connection, instance: str, asset_id: str | None
) -> dict[str, dict[str, bool]]:
    """Item -> tag id -> True if an AI app put it on, False if it took it off."""
    out: dict[str, dict[str, bool]] = defaultdict(dict)
    for r in conn.execute(
        "SELECT l.asset_id, l.action, l.target, j.kind FROM ledger l JOIN jobs j ON j.id = l.job_id"  # noqa: S608
        " WHERE l.instance = ? AND l.undone_by IS NULL AND j.kind != 'undo'"
        f" AND l.action IN (?, ?){' AND l.asset_id = ?' if asset_id else ''} ORDER BY l.id",
        (
            instance,
            Action.AI_TAG_ADD.value,
            Action.AI_TAG_REMOVE.value,
            *([asset_id] if asset_id else []),
        ),
    ):
        here = out[r["asset_id"]]
        if r["action"] == Action.AI_TAG_ADD.value:
            here[r["target"]] = True
        elif r["kind"] == _OFF_MARK:
            here[r["target"]] = False
        else:
            here.pop(r["target"], None)
    return out


def of(conn: sqlite3.Connection, instance: str, asset_id: str) -> tuple[set[str], set[str]]:
    """Tag ids an AI app put on this item, and the ones it took off."""
    got = _marks(conn, instance, asset_id).get(asset_id, {})
    return {t for t, on in got.items() if on}, {t for t, on in got.items() if not on}


def effective(
    conn: sqlite3.Connection, instance: str, asset_id: str | None = None
) -> dict[str, set[str]]:
    """Item -> ids of the tags Siftar has on it, a model's, an AI app's or the
    operator's corrections (photos/marks.py), for items the last library check
    still saw. Items with none are left out."""
    since = seen_since(conn, instance)
    one = " AND l.asset_id = ?" if asset_id else ""
    own: dict[str, set[str]] = defaultdict(set)
    seen: set[str] = set()
    for r in conn.execute(
        "SELECT l.asset_id, l.action, l.target FROM ledger l JOIN assets a"  # noqa: S608
        " ON a.instance = l.instance AND a.asset_id = l.asset_id AND a.seen_at >= ?"
        " WHERE l.instance = ? AND l.undone_by IS NULL AND l.target IS NOT NULL"
        f" AND l.action IN (?, ?, ?, ?, ?){one} ORDER BY l.id",
        (
            since,
            instance,
            Action.YOU_TAG_ADD.value,
            Action.TAG_ADD.value,
            Action.TAG_REMOVE.value,
            Action.AI_TAG_ADD.value,
            Action.AI_TAG_REMOVE.value,
            *([asset_id] if asset_id else []),
        ),
    ):
        seen.add(r["asset_id"])
        if r["action"] == Action.TAG_ADD.value:
            own[r["asset_id"]].add(r["target"])
        elif r["action"] == Action.TAG_REMOVE.value:
            own[r["asset_id"]].discard(r["target"])
    marks = _marks(conn, instance, asset_id)
    you = yours.read(conn, instance, asset_id)
    out: dict[str, set[str]] = {}
    for a in seen:
        ai = marks.get(a, {})
        got = (own.get(a, set()) | {t for t, on in ai.items() if on}) - {
            t for t, on in ai.items() if not on
        }
        mine = you.get(a, {})
        got = (got | {t for t, on in mine.items() if on}) - {t for t, on in mine.items() if not on}
        if got:
            out[a] = got
    return out


def albums_of(conn: sqlite3.Connection, instance: str, asset_id: str) -> set[str]:
    """Albums this item is in because an AI app put it there."""
    out: set[str] = set()
    for r in conn.execute(
        "SELECT l.action, l.target FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " WHERE l.instance = ? AND l.asset_id = ? AND l.undone_by IS NULL AND j.kind != 'undo'"
        " AND l.action IN (?, ?) ORDER BY l.id",
        (instance, asset_id, Action.AI_ALBUM_ADD.value, Action.AI_ALBUM_REMOVE.value),
    ):
        (out.add if r["action"] == Action.AI_ALBUM_ADD.value else out.discard)(r["target"])
    return out


def album_items(conn: sqlite3.Connection, instance: str, album_id: str) -> set[str]:
    """Items a rule or an AI app put in this album. One the operator put in an
    album that was merged into this one is still theirs, so it isn't listed."""
    adds = (Action.ALBUM_ADD.value, Action.AI_ALBUM_ADD.value)
    out: set[str] = set()
    for r in conn.execute(
        "SELECT asset_id, action FROM ledger WHERE instance = ? AND target = ?"
        " AND asset_id IS NOT NULL AND undone_by IS NULL AND action IN (?, ?, ?, ?) ORDER BY id",
        (instance, album_id, *adds, Action.ALBUM_REMOVE.value, Action.AI_ALBUM_REMOVE.value),
    ):
        (out.add if r["action"] in adds else out.discard)(r["asset_id"])
    return out


def own_added(conn: sqlite3.Connection, instance: str, asset_id: str, kind: str) -> set[str]:
    """The operator's own tags (``kind`` "tag") or albums ("album") an AI app
    put this item in, and that weren't theirs before: one an app took off and
    then put back is the operator's again."""
    add, off = {
        "tag": (Action.AI_OWN_TAG_ADD, Action.AI_OWN_TAG_REMOVE),
        "album": (Action.AI_OWN_ALBUM_ADD, Action.AI_OWN_ALBUM_REMOVE),
    }[kind]
    out: set[str] = set()
    theirs: set[str] = set()
    for r in conn.execute(
        "SELECT l.action, l.target FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " WHERE l.instance = ? AND l.asset_id = ? AND l.undone_by IS NULL AND j.kind != 'undo'"
        " AND l.action IN (?, ?) ORDER BY l.id",
        (instance, asset_id, add.value, off.value),
    ):
        t = r["target"]
        if r["action"] == add.value:
            if t in theirs:
                theirs.discard(t)
            else:
                out.add(t)
        elif t in out:
            out.discard(t)
        else:
            theirs.add(t)
    return out
