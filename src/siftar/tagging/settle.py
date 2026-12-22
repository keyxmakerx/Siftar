"""Which merges a server's tags may still come from.

Splitting or undoing a merge changes the mapping at once, but the items keep
the merged tag until a tag run takes it off. Until then a rule reading that
tag sees items it was never meant for, which matters most for a rule that
sends items to the trash (rules/merged.py leaves such rules out).

Each live tag run notes its merges before it writes anything. Only a full
live run that finished without failures, and left no item with a tag that a
gone merge put there, settles them; a batch of tag new uploads never does.
Undoing a tag run can bring old merged tags back, so it unsettles them all.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from ..db import tx
from ..ledger import Action, current_targets
from .layer import Layer


def note(conn: sqlite3.Connection, instance: str, layer: Layer) -> None:
    """A live tag run with these merges is about to write. Call in a transaction."""
    conn.executemany(
        "INSERT INTO mapping_written(instance, from_tag, into_tag, settled) VALUES (?, ?, ?, 0)"
        " ON CONFLICT(instance, from_tag, into_tag) DO UPDATE SET settled = 0",
        [(instance, old, into) for old, into in layer.merges.items()],
    )


def unsettle(conn: sqlite3.Connection, instance: str) -> None:
    """A tag run is about to be undone. Call in a transaction."""
    conn.execute("UPDATE mapping_written SET settled = 0 WHERE instance = ?", (instance,))


def stale(conn: sqlite3.Connection, instance: str, layer: Layer) -> list[tuple[str, str]]:
    """Merges some of the server's tags may still come from, but which no
    longer apply: (tag, the tag it was written as)."""
    rows = conn.execute(
        "SELECT from_tag, into_tag FROM mapping_written WHERE instance = ? AND settled = 0",
        (instance,),
    )
    pairs = [(r["from_tag"], r["into_tag"]) for r in rows]
    return [(a, b) for a, b in pairs if layer.tag(a) != layer.tag(b)]


def settle(
    conn: sqlite3.Connection,
    instance: str,
    layer: Layer,
    parent: str,
    wanted: Callable[[str], frozenset[str]],
    alone: Callable[[str], bool],
) -> None:
    """A full live tag run finished. ``wanted`` plans one item (full paths).

    Every item still carrying a gone merge's tag is planned again: the run
    skips items it has no scores for, and those may still hold it wrongly.
    ``alone``: items on the leave-alone list keep the tag they have, and no
    rule touches them either. Planning can take a while, so only the result is written in a
    transaction."""
    pairs = stale(conn, instance, layer)
    clean = {
        t for t in {b for _, b in pairs} if _clean(conn, instance, f"{parent}/{t}", wanted, alone)
    }
    if not clean:
        return
    with tx(conn):
        conn.executemany(
            "UPDATE mapping_written SET settled = 1"
            " WHERE instance = ? AND from_tag = ? AND into_tag = ?",
            [(instance, old, into) for old, into in pairs if into in clean],
        )


def _clean(
    conn: sqlite3.Connection,
    instance: str,
    path: str,
    wanted: Callable[[str], frozenset[str]],
    alone: Callable[[str], bool],
) -> bool:
    row = conn.execute(
        "SELECT tag_id FROM tag_ids WHERE instance = ? AND value = ?", (instance, path)
    ).fetchone()
    if row is None:
        return True  # the tag is gone from the server
    tid = row["tag_id"]
    # Items no longer in the library list can't be reached by a rule either.
    ids = conn.execute(
        "SELECT DISTINCT l.asset_id FROM ledger l JOIN assets a"
        " ON a.instance = l.instance AND a.asset_id = l.asset_id"
        " WHERE l.instance = ? AND l.action = ? AND l.target = ? AND l.undone_by IS NULL",
        (instance, Action.TAG_ADD.value, tid),
    ).fetchall()
    return all(
        alone(r["asset_id"]) or path in wanted(r["asset_id"])
        for r in ids
        if tid in current_targets(conn, instance, r["asset_id"], Action.TAG_ADD, Action.TAG_REMOVE)
    )
