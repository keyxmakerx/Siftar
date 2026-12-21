"""Each video tag's share of the video, for rules with a ``share`` condition.

A live tag run keeps, per video and Siftar tag, the fraction of the video's
frames that showed it (see plan.Frames). Tag paths (relative to the parent
tag) and numbers only, in the local database: never logged or reported.
Rules read it; a video tagged before shares were kept has none until the
next live tag run, and a share rule does not match it until then.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from ..db import tx, utcnow


def keep(
    conn: sqlite3.Connection,
    instance: str,
    asset_id: str,
    shares: Mapping[str, float],
    *,
    parent: str,
    job_id: int,
) -> None:
    """Replace one asset's shares with those of its newest live plan."""
    cut = len(parent) + 1
    rows = [
        (instance, asset_id, p[cut:], round(float(v), 4), job_id, utcnow())
        for p, v in sorted(shares.items())
        if p.startswith(parent + "/")
    ]
    with tx(conn):
        conn.execute(
            "DELETE FROM tag_shares WHERE instance = ? AND asset_id = ?", (instance, asset_id)
        )
        if rows:
            conn.executemany(
                "INSERT INTO tag_shares(instance, asset_id, tag, share, job_id, at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )


def of(conn: sqlite3.Connection, instance: str, asset_id: str) -> dict[str, float]:
    """Tag path (relative to the parent) -> share, for one asset."""
    return {
        r["tag"]: float(r["share"])
        for r in conn.execute(
            "SELECT tag, share FROM tag_shares WHERE instance = ? AND asset_id = ?",
            (instance, asset_id),
        )
    }
