"""SQLite store: ids, scores, plans, ledger and history. Never media or names.

One database per install, in WAL mode, one transaction per step. The schema
version lives in ``PRAGMA user_version``. Before any migration of an existing
database, a backup copy is written next to it.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .. import safelog
from ..safelog import Event
from .schema import MIGRATIONS

DB_MIGRATED = Event("db.migrated")
DB_BACKUP = Event("db.backup")

SCHEMA_VERSION = len(MIGRATIONS)


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database with Siftar's settings. ``":memory:"`` works for tests."""
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    # A sort of more than a few MB would go to a temporary file, and the web
    # service's container has no folder it could write one in.
    conn.execute("PRAGMA temp_store = MEMORY")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One immediate transaction. Commits on success, rolls back on any error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def backup(conn: sqlite3.Connection, dest_dir: Path, version: int) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = _dt.datetime.now(_dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = dest_dir / f"siftar-v{version}-{stamp}.db"
    out = sqlite3.connect(str(dest))
    try:
        conn.backup(out)
    finally:
        out.close()
    dest.chmod(0o600)
    safelog.emit(DB_BACKUP, from_version=version)
    return dest


def migrate(conn: sqlite3.Connection, backup_dir: Path | None = None) -> int:
    """Bring the schema up to date. Returns the number of migrations applied."""
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        from ..failures import ErrorCode, InvariantBroken

        # A newer Siftar wrote this database. Refuse rather than guess.
        raise InvariantBroken(ErrorCode.DATABASE)
    if current == SCHEMA_VERSION:
        return 0
    if current > 0 and backup_dir is not None:
        backup(conn, backup_dir, current)
    applied = 0
    for version in range(current + 1, SCHEMA_VERSION + 1):
        with tx(conn):
            for stmt in _split(MIGRATIONS[version - 1]):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {int(version)}")
        applied += 1
    safelog.emit(DB_MIGRATED, from_version=current, to_version=SCHEMA_VERSION)
    return applied


def _split(script: str) -> list[str]:
    """Split a migration into statements. Migrations hold no string literals with ';'."""
    return [s.strip() for s in script.split(";") if s.strip()]


def kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def kv_set(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def utcnow() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")
