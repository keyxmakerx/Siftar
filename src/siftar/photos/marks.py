"""Tags the operator put on or took off themselves on the Photos page.

They have their own ledger actions, as an AI app's do (ai/marks.py), and they
come before everything else that decides about tags:

* no tag run puts one back that they took off, or takes one off that they put
  on, whatever models, mapping or merges say later,
* an AI app can't reverse one either,
* rules go by them, except that they can only keep an item out of the trash,
* undoing an older run leaves them as they are,
* only the child-safety check takes one off again.

The last entry wins. Entries an undo wrote don't count. A removal some other
job wrote (the child-safety check, or a merge that moved it) ends the mark.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Collection

from ..ledger import Action, current_targets

ACTIONS = (Action.YOU_TAG_ADD, Action.YOU_TAG_REMOVE)
FIX = "fix"  # JobKind.FIX, which this module can't import


def read(
    conn: sqlite3.Connection,
    instance: str,
    asset_id: str | None = None,
    *,
    without: Collection[int] = (),
) -> dict[str, dict[str, bool]]:
    """Item -> tag id -> True if they put it on, False if they took it off.
    ``without``: ledger entries to leave out, as if they were undone."""
    out: dict[str, dict[str, bool]] = defaultdict(dict)
    for r in conn.execute(
        "SELECT l.id, l.asset_id, l.action, l.target, j.kind FROM ledger l"  # noqa: S608
        " JOIN jobs j ON j.id = l.job_id"
        " WHERE l.instance = ? AND l.undone_by IS NULL AND j.kind != 'undo'"
        f" AND l.action IN (?, ?){' AND l.asset_id = ?' if asset_id else ''} ORDER BY l.id",
        (instance, *(a.value for a in ACTIONS), *([asset_id] if asset_id else [])),
    ):
        if r["id"] in without:
            continue
        here = out[r["asset_id"]]
        if r["action"] == Action.YOU_TAG_ADD.value:
            here[r["target"]] = True
        elif r["kind"] == FIX:
            here[r["target"]] = False
        else:
            here.pop(r["target"], None)
    return out


def of(
    conn: sqlite3.Connection, instance: str, asset_id: str, *, without: Collection[int] = ()
) -> tuple[set[str], set[str]]:
    """Tag ids they put on this item, and the ones they took off."""
    got = read(conn, instance, asset_id, without=without).get(asset_id, {})
    return {t for t, on in got.items() if on}, {t for t, on in got.items() if not on}


def tags_without(
    conn: sqlite3.Connection, instance: str, asset_id: str, without: Collection[int]
) -> set[str]:
    """Ids of the tags the record gives an item once these corrections are gone:
    what undoing them goes back to."""
    from ..ai import marks as ai

    have = current_targets(conn, instance, asset_id, Action.TAG_ADD, Action.TAG_REMOVE)
    ai_on, ai_off = ai.of(conn, instance, asset_id)
    on, off = of(conn, instance, asset_id, without=without)
    return (((have | ai_on) - ai_off) | on) - off
