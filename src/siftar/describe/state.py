"""Which block Siftar wrote on each asset, by fingerprint, and the HMAC key."""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass

from ..db import kv_get, kv_set, tx, utcnow
from .blocks import Kind

KEY_KV = "describe.key"


def key(conn: sqlite3.Connection) -> bytes:
    """The fingerprint key, made on first use. It never leaves the database."""
    v = kv_get(conn, KEY_KV)
    if v is None:
        with tx(conn):
            v = kv_get(conn, KEY_KV)
            if v is None:
                v = secrets.token_hex(32)
                kv_set(conn, KEY_KV, v)
    return bytes.fromhex(v)


@dataclass(frozen=True)
class State:
    mac: str | None
    released: bool
    model: str | None


def get(conn: sqlite3.Connection, instance: str, asset_id: str, kind: Kind) -> State:
    row = conn.execute(
        "SELECT mac, released, model FROM describe_state"
        " WHERE instance = ? AND asset_id = ? AND kind = ?",
        (instance, asset_id, kind.value),
    ).fetchone()
    if row is None:
        return State(None, False, None)
    return State(row["mac"], bool(row["released"]), row["model"])


def put(
    conn: sqlite3.Connection,
    instance: str,
    asset_id: str,
    kind: Kind,
    *,
    mac: str | None,
    model: str | None,
    job_id: int | None,
    released: bool = False,
) -> None:
    """Record the block now on the asset. Call inside the write's transaction."""
    conn.execute(
        "INSERT INTO describe_state(instance, asset_id, kind, mac, released, model, job_id, at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(instance, asset_id, kind) DO UPDATE SET mac = excluded.mac,"
        " released = excluded.released, model = excluded.model, job_id = excluded.job_id,"
        " at = excluded.at",
        (instance, asset_id, kind.value, mac, int(released), model, job_id, utcnow()),
    )


def counts(conn: sqlite3.Connection, instance: str | None, kind: Kind) -> dict[str, int]:
    """How many assets have a Siftar block of ``kind``, and how many were left to you."""
    where, args = "kind = ?", [kind.value]
    if instance is not None:
        where += " AND instance = ?"
        args.append(instance)
    row = conn.execute(
        "SELECT SUM(mac IS NOT NULL AND released = 0) AS blocks, SUM(released) AS released,"  # noqa: S608
        f" COUNT(*) AS seen FROM describe_state WHERE {where}",
        args,
    ).fetchone()
    return {
        "blocks": int(row["blocks"] or 0),
        "released": int(row["released"] or 0),
        "seen": int(row["seen"] or 0),
    }
