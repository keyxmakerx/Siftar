"""Tag ids: which Immich tag id each Sifter tag path has, per instance.

Sifter only ever creates tags under its parent tag. Ids are cached in the
``tag_ids`` table and re-checked against the server at the start of every
live run, so a tag deleted in Immich is created again rather than written to
by a stale id. Tags outside the parent are dropped unread by the client.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from ..db import tx, utcnow
from ..immich.client import ImmichClient
from ..ledger import Action, Change, record


def cached(conn: sqlite3.Connection, instance: str) -> dict[str, str]:
    rows = conn.execute("SELECT value, tag_id FROM tag_ids WHERE instance = ?", (instance,))
    return {r["value"]: r["tag_id"] for r in rows}


def sync(conn: sqlite3.Connection, client: ImmichClient, instance: str, parent: str) -> int:
    """Replace the cache with the server's tags under ``parent``. Returns how many."""
    server = client.tags_under(parent)
    now = utcnow()
    with tx(conn):
        conn.execute("DELETE FROM tag_ids WHERE instance = ?", (instance,))
        conn.executemany(
            "INSERT INTO tag_ids(instance, value, tag_id, created_at) VALUES (?, ?, ?, ?)",
            [(instance, v, i, now) for v, i in server.items()],
        )
    return len(server)


def ensure(
    conn: sqlite3.Connection,
    client: ImmichClient,
    instance: str,
    paths: Iterable[str],
    *,
    job_id: int,
    batch: int,
) -> tuple[dict[str, str], int]:
    """Ids for ``paths``, creating missing tags. Returns (path -> id, number created)."""
    want = set(paths)
    have = cached(conn, instance)
    missing = sorted(want - set(have))
    if missing:
        made = client.upsert_tags(missing)
        now = utcnow()
        with tx(conn):
            for path, tid in made.items():
                conn.execute(
                    "INSERT INTO tag_ids(instance, value, tag_id, created_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(instance, value) DO UPDATE SET tag_id = excluded.tag_id",
                    (instance, path, tid, now),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO owned(instance, kind, object_id, job_id, created_at)"
                    " VALUES (?, 'tag', ?, ?, ?)",
                    (instance, tid, job_id, now),
                )
                record(conn, job_id, batch, Change(instance, None, Action.TAG_CREATE, tid))
        have.update(made)
    return {p: have[p] for p in want}, len(missing)


def reverse(conn: sqlite3.Connection, instance: str) -> dict[str, str]:
    """id -> path, for comparing written ids with planned paths."""
    return {i: v for v, i in cached(conn, instance).items()}
