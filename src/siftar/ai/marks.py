"""Tags and album places an AI app changed, kept apart from the tag plan.

They have their own ledger actions, so nothing else mistakes them for what a
model or a rule decided:

* the tag writer never takes a tag off because an AI app put it on, and never
  puts one back that an AI app took off,
* rules read only what the models decided, so an AI app's tag can never send
  an item to the trash, and taking one off can't either.

The last entry wins. Entries an undo wrote don't count: undoing a change puts
back what was there before it, not a mark that says the opposite.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from ..inventory import seen_since
from ..ledger import Action

_TAGS = (Action.TAG_ADD, Action.TAG_REMOVE, Action.AI_TAG_ADD, Action.AI_TAG_REMOVE)
_ON = {Action.TAG_ADD.value, Action.AI_TAG_ADD.value}
_AI = {Action.AI_TAG_ADD.value, Action.AI_TAG_REMOVE.value}


def of(conn: sqlite3.Connection, instance: str, asset_id: str) -> tuple[set[str], set[str]]:
    """Tag ids an AI app put on this item, and the ones it took off."""
    on: set[str] = set()
    off: set[str] = set()
    for r in conn.execute(
        "SELECT l.action, l.target FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " WHERE l.instance = ? AND l.asset_id = ? AND l.undone_by IS NULL AND j.kind != 'undo'"
        " AND l.action IN (?, ?) ORDER BY l.id",
        (instance, asset_id, Action.AI_TAG_ADD.value, Action.AI_TAG_REMOVE.value),
    ):
        here, there = (on, off) if r["action"] == Action.AI_TAG_ADD.value else (off, on)
        here.add(r["target"])
        there.discard(r["target"])
    return on, off


def effective(
    conn: sqlite3.Connection, instance: str, asset_id: str | None = None
) -> dict[str, set[str]]:
    """Item -> ids of the tags Siftar has on it, a model's or an AI app's, for
    items the last library check still saw. Items with none are left out."""
    own: dict[str, set[str]] = defaultdict(set)
    ai: dict[str, dict[str, bool]] = defaultdict(dict)
    sql = (
        "SELECT l.asset_id, l.action, l.target, j.kind FROM ledger l JOIN assets a"  # noqa: S608
        " ON a.instance = l.instance AND a.asset_id = l.asset_id AND a.seen_at >= ?"
        " JOIN jobs j ON j.id = l.job_id"
        " WHERE l.instance = ? AND l.undone_by IS NULL AND l.target IS NOT NULL"
        f" AND l.action IN (?, ?, ?, ?){' AND l.asset_id = ?' if asset_id else ''} ORDER BY l.id"
    )
    args = [
        seen_since(conn, instance),
        instance,
        *(a.value for a in _TAGS),
        *([asset_id] if asset_id else []),
    ]
    for r in conn.execute(sql, args):
        on = r["action"] in _ON
        if r["action"] in _AI:
            if r["kind"] != "undo":
                ai[r["asset_id"]][r["target"]] = on
        elif on:
            own[r["asset_id"]].add(r["target"])
        else:
            own[r["asset_id"]].discard(r["target"])
    out: dict[str, set[str]] = {}
    for a in own.keys() | ai.keys():
        marks = ai.get(a, {})
        got = {t for t in own.get(a, set()) if marks.get(t, True)}
        got |= {t for t, on in marks.items() if on}
        if got:
            out[a] = got
    return out


def album_items(conn: sqlite3.Connection, instance: str, album_id: str) -> set[str]:
    """Items Siftar put in this album: by a rule, a merge or an AI app."""
    adds = (Action.ALBUM_ADD.value, Action.ALBUM_MERGE_IN.value)
    out: set[str] = set()
    for r in conn.execute(
        "SELECT asset_id, action FROM ledger WHERE instance = ? AND target = ?"
        " AND asset_id IS NOT NULL AND undone_by IS NULL AND action IN (?, ?, ?, ?) ORDER BY id",
        (instance, album_id, *adds, Action.ALBUM_REMOVE.value, Action.ALBUM_MERGE_OUT.value),
    ):
        (out.add if r["action"] in adds else out.discard)(r["asset_id"])
    return out
