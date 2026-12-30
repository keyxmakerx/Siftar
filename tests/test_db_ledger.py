import os
import sqlite3
from pathlib import Path

import pytest

from siftar import ledger
from siftar.db import SCHEMA_VERSION, connect, migrate, schema_version, tx
from siftar.failures import InvariantBroken
from siftar.jobs import JobKind, JobMode, create_job
from siftar.ledger import Action, Change


def test_migrate_is_idempotent(tmp_path, logbuf):
    c = connect(tmp_path / "a.db")
    assert migrate(c) == SCHEMA_VERSION
    assert migrate(c) == 0
    assert schema_version(c) == SCHEMA_VERSION
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_newer_schema_refused(tmp_path, logbuf):
    c = connect(tmp_path / "a.db")
    c.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(InvariantBroken):
        migrate(c)


def test_no_name_or_path_columns(conn):
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for t in tables:
        for col in conn.execute(f"PRAGMA table_info({t})"):
            name = col[1].lower()
            assert not any(
                w in name for w in ("filename", "file_name", "path", "caption", "description")
            )


def test_tx_rolls_back(conn):
    with pytest.raises(RuntimeError), tx(conn):
        conn.execute("INSERT INTO kv(key, value) VALUES ('a', 'b')")
        raise RuntimeError
    assert conn.execute("SELECT COUNT(*) FROM kv").fetchone()[0] == 0


def test_ledger_inverse_and_live_targets(conn):
    job = create_job(conn, JobKind.TAG, JobMode.LIVE, instance=None)
    a = "5f7e0000-0000-4000-8000-000000000001"
    with tx(conn):
        ledger.record(conn, job, 1, Change("main", a, Action.TAG_ADD, "t1"))
        ledger.record(conn, job, 1, Change("main", a, Action.TAG_ADD, "t2"))
        ledger.record(conn, job, 2, Change("main", a, Action.TAG_REMOVE, "t1"))
        ledger.record(
            conn,
            job,
            2,
            Change(
                "main", a, Action.ASSET_UPDATE, None, {"isArchived": False}, {"isArchived": True}
            ),
        )
    live = ledger.current_targets(conn, "main", a, Action.TAG_ADD, Action.TAG_REMOVE)
    assert live == {"t2"}
    inv = ledger.inverse(ledger.entries(conn, job, batch=2))
    assert [c.action for _, c in inv] == [Action.ASSET_UPDATE, Action.TAG_ADD]
    assert inv[0][1].after == {"isArchived": False}
    undo = create_job(conn, JobKind.UNDO, JobMode.LIVE)
    with tx(conn):
        for e, _ in inv:
            ledger.mark_undone(conn, e.id, undo)
    assert len(ledger.entries(conn, job)) == 2
    assert ledger.current_targets(conn, "main", a, Action.TAG_ADD, Action.TAG_REMOVE) == {
        "t1",
        "t2",
    }


def test_foreign_keys_on(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO assets(instance, asset_id, type, seen_at) VALUES ('nope','x','image','t')"
        )


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc")
def test_a_large_sort_needs_no_temporary_file(tmp_path, logbuf):
    """The web service runs on a read-only file system, where SQLite can't make one."""

    def temp_files() -> int:
        n = 0
        for fd in Path("/proc/self/fd").iterdir():
            try:
                n += os.readlink(fd).endswith("(deleted)")  # SQLite unlinks them at once
            except OSError:
                pass  # closed since
        return n

    c = connect(tmp_path / "a.db")
    migrate(c)
    job = create_job(c, JobKind.TAG, JobMode.LIVE, instance=None)
    with tx(c):
        for i in range(40_000):
            asset = f"5f7e0000-0000-4000-8000-{i * 7919 % 40_000:012d}"
            ledger.record(c, job, 1, Change("main", asset, Action.TAG_ADD, "t1"))
    before = temp_files()
    rows = c.execute("SELECT asset_id, target, at FROM ledger ORDER BY at, target, asset_id")
    assert rows.fetchone() is not None  # sorted by now, and still open
    assert temp_files() == before
    assert len(rows.fetchall()) == 39_999
