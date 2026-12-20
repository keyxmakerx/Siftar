"""The notify loop: diff what is waiting, merge it, rate limit it, send it.

One web process sends at a time: each pass takes a lease in ``kv`` (owner id
and expiry, renewed every pass), so two web processes, or a restart that
overlaps the old one, can never send the same message twice. A crash in a
pass is caught, logged as a code, and tried again next minute; it never takes
the page down.

A pass:

1. Collect what is waiting now (conditions.py) and record it in
   ``notify_conditions``: new keys open, missing keys close.
2. Pick what to say: conditions open for at least ``SETTLE_S`` and not told
   yet, ones told more than ``remind_hours`` ago and still open, and ones told
   that have closed since ("resolved").
3. If any channel is on and the rate limit allows (``min_gap_minutes`` since
   the last message, at most ``max_per_day`` in 24 hours), send one message
   with the counts of everything waiting now plus the resolved lines. Things
   that turn up meanwhile wait and go out merged in the next message.
4. Mark what was said, once at least one channel took it. If all failed,
   it is tried again after the gap.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import secrets as _secrets
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable
from typing import Any

from .. import safelog
from ..config import Config
from ..db import connect, kv_get, kv_set, migrate, tx
from ..safelog import Event, Level
from . import channels, conditions
from .channels import SendFailed
from .settings import link, sending
from .words import ONCE, Code, Message

LEASE_KV = "notify.lease"
LEASE_S = 150
PASS_S = 60
SETTLE_S = 120  # a condition must last this long before it is told
KEEP_DAYS = 30

NOTIFY_PASS_FAILED = Event("notify.pass_failed", Level.ERROR)


def _iso(d: _dt.datetime) -> str:
    return d.isoformat(timespec="seconds")


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


# -- lease ------------------------------------------------------------------------


def take_lease(conn: sqlite3.Connection, owner: str, now: _dt.datetime) -> bool:
    """Take or renew the sender lease. False: another process holds it."""
    with tx(conn):
        raw = kv_get(conn, LEASE_KV)
        if raw:
            try:
                held = json.loads(raw)
            except ValueError:
                held = {}
            if held.get("owner") != owner and str(held.get("until", "")) > _iso(now):
                return False
        until = _iso(now + _dt.timedelta(seconds=LEASE_S))
        kv_set(conn, LEASE_KV, json.dumps({"owner": owner, "until": until}, sort_keys=True))
    return True


def drop_lease(conn: sqlite3.Connection, owner: str) -> None:
    with tx(conn):
        raw = kv_get(conn, LEASE_KV)
        if raw and json.loads(raw).get("owner") == owner:
            kv_set(conn, LEASE_KV, None)


# -- conditions ---------------------------------------------------------------------


def record(conn: sqlite3.Connection, cfg: Config, now: _dt.datetime) -> None:
    """Bring ``notify_conditions`` up to date with what is waiting now."""
    from ..server_settings import effective

    found = {_hash(k): c for k, c in conditions.collect(conn, effective(cfg, conn), now).items()}
    at = _iso(now)
    with tx(conn):
        rows = {r["key"]: r for r in conn.execute("SELECT * FROM notify_conditions")}
        for key, code in found.items():
            r = rows.get(key)
            if r is None:
                conn.execute(
                    "INSERT INTO notify_conditions(key, code, opened_at, seen_at)"
                    " VALUES (?, ?, ?, ?)",
                    (key, code.value, at, at),
                )
            elif r["closed_at"] is not None:
                # Back again: a fresh condition.
                conn.execute(
                    "UPDATE notify_conditions SET opened_at = ?, seen_at = ?, closed_at = NULL,"
                    " announced_at = NULL, reminded_at = NULL, closed_told_at = NULL"
                    " WHERE key = ?",
                    (at, at, key),
                )
            else:
                conn.execute("UPDATE notify_conditions SET seen_at = ? WHERE key = ?", (at, key))
        for key, r in rows.items():
            if key in found or r["closed_at"] is not None:
                continue
            if r["announced_at"] is None or r["code"] in ONCE:
                # Never told, or told once only: it goes quietly.
                conn.execute("DELETE FROM notify_conditions WHERE key = ?", (key,))
            else:
                conn.execute("UPDATE notify_conditions SET closed_at = ? WHERE key = ?", (at, key))
        old = _iso(now - _dt.timedelta(days=KEEP_DAYS))
        conn.execute(
            "DELETE FROM notify_conditions WHERE closed_at IS NOT NULL"
            " AND (closed_told_at IS NOT NULL OR closed_at < ?)",
            (old,),
        )
        conn.execute("DELETE FROM notify_sends WHERE at < ?", (old,))


def _counts(rows: list[sqlite3.Row]) -> dict[Code, int]:
    c = Counter(Code(r["code"]) for r in rows)
    return {code: c[code] for code in Code if c[code]}


def preview(conn: sqlite3.Connection, cfg: Config) -> dict[Code, int]:
    """Counts of what is waiting now, as the next message would say them."""
    rows = conn.execute("SELECT code FROM notify_conditions WHERE closed_at IS NULL").fetchall()
    return _counts(rows)


def _due(conn: sqlite3.Connection, cfg: Config, now: _dt.datetime) -> dict[str, list[Any]]:
    settled = _iso(now - _dt.timedelta(seconds=SETTLE_S))
    rows = conn.execute("SELECT * FROM notify_conditions").fetchall()
    open_ = [r for r in rows if r["closed_at"] is None]
    new = [r for r in open_ if r["announced_at"] is None and r["opened_at"] <= settled]
    remind: list[sqlite3.Row] = []
    if cfg.notify.remind_hours:
        before = _iso(now - _dt.timedelta(hours=cfg.notify.remind_hours))
        remind = [
            r
            for r in open_
            if r["announced_at"] is not None
            and r["code"] not in ONCE
            and (r["reminded_at"] or r["announced_at"]) <= before
        ]
    closed = [r for r in rows if r["closed_at"] is not None and r["closed_told_at"] is None]
    # Shown in the message: everything open that has settled.
    shown = [r for r in open_ if r["opened_at"] <= settled or r["announced_at"] is not None]
    return {"new": new, "remind": remind, "closed": closed, "shown": shown}


def _allowed(conn: sqlite3.Connection, cfg: Config, now: _dt.datetime) -> bool:
    n = cfg.notify
    last = conn.execute("SELECT MAX(at) FROM notify_sends WHERE kind != 'test'").fetchone()[0]
    if last and last > _iso(now - _dt.timedelta(minutes=n.min_gap_minutes)):
        return False
    day = conn.execute(
        "SELECT COUNT(DISTINCT at) FROM notify_sends WHERE kind != 'test' AND at >= ?",
        (_iso(now - _dt.timedelta(days=1)),),
    ).fetchone()[0]
    return int(day) < n.max_per_day


def tick(conn: sqlite3.Connection, cfg: Config, now: _dt.datetime | None = None) -> dict[str, Any]:
    """One pass. Returns what it did, as counts (for tests and the CLI)."""
    now = now or _dt.datetime.now(_dt.UTC)
    record(conn, cfg, now)
    due = _due(conn, cfg, now)
    out: dict[str, Any] = {
        "new": len(due["new"]),
        "remind": len(due["remind"]),
        "closed": len(due["closed"]),
        "sent": 0,
        "failed": 0,
    }
    on = sending(conn, cfg)
    if not on:
        # Nothing to send with: closed ones need no telling.
        with tx(conn):
            conn.execute(
                "UPDATE notify_conditions SET closed_told_at = ? WHERE closed_at IS NOT NULL",
                (_iso(now),),
            )
        out["state"] = "no_channel"
        return out
    if not (due["new"] or due["remind"] or due["closed"]):
        out["state"] = "nothing_new"
        return out
    if not _allowed(conn, cfg, now):
        out["state"] = "rate_limited"
        return out
    waiting = _counts(due["shown"])
    resolved = _counts(due["closed"])
    # A code still waiting isn't "no longer waiting": its count above says it.
    resolved = {c: k for c, k in resolved.items() if c not in waiting}
    if not (due["new"] or due["remind"] or resolved):
        with tx(conn):
            for r in due["closed"]:
                conn.execute(
                    "UPDATE notify_conditions SET closed_told_at = ? WHERE key = ?",
                    (_iso(now), r["key"]),
                )
        out["state"] = "nothing_new"
        return out
    kind = "needs_you" if due["new"] else "reminder" if due["remind"] else "resolved"
    msg = Message(kind, waiting, resolved, link(cfg))
    at = _iso(now)
    results: list[tuple[str, bool, str | None]] = []
    for ch in on:
        try:
            channels.send(cfg, channels.destination(conn, cfg, ch), msg, at)
            results.append((ch.value, True, None))
        except SendFailed as exc:
            results.append((ch.value, False, exc.code.value))
    ok = any(r[1] for r in results)
    with tx(conn):
        for ch_name, good, code in results:
            conn.execute(
                "INSERT INTO notify_sends(at, channel, kind, ok, code, waiting, resolved)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (at, ch_name, kind, int(good), code, sum(waiting.values()), sum(resolved.values())),
            )
        if ok:
            for r in due["shown"]:
                if r["announced_at"] is None:
                    conn.execute(
                        "UPDATE notify_conditions SET announced_at = ? WHERE key = ?",
                        (at, r["key"]),
                    )
            for r in due["remind"]:
                conn.execute(
                    "UPDATE notify_conditions SET reminded_at = ? WHERE key = ?", (at, r["key"])
                )
            for r in due["closed"]:
                conn.execute(
                    "UPDATE notify_conditions SET closed_told_at = ? WHERE key = ?",
                    (at, r["key"]),
                )
    out["sent"] = sum(1 for r in results if r[1])
    out["failed"] = sum(1 for r in results if not r[1])
    out["state"] = "sent" if ok else "failed"
    return out


# -- the loop in the web service ----------------------------------------------------


def run_pass(cfg: Config, owner: str, now: Callable[[], _dt.datetime] | None = None) -> None:
    """One guarded pass on a fresh connection. Never raises."""
    clock = now or (lambda: _dt.datetime.now(_dt.UTC))
    try:
        conn = connect(cfg.db_path)
        try:
            migrate(conn)
            if take_lease(conn, owner, clock()):
                tick(conn, cfg, clock())
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - a pass must never take the page down
        safelog.emit(NOTIFY_PASS_FAILED, **safelog.exc_fields(exc))


def start(cfg: Config) -> threading.Event:
    """Start the notify loop in a daemon thread. Set the event to stop it."""
    stop = threading.Event()
    owner = f"web-{_secrets.token_hex(6)}"

    def loop() -> None:
        while not stop.is_set():
            run_pass(cfg, owner)
            stop.wait(PASS_S)
        try:
            conn = connect(cfg.db_path)
            try:
                drop_lease(conn, owner)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            safelog.emit(NOTIFY_PASS_FAILED, **safelog.exc_fields(exc))

    threading.Thread(target=loop, name="siftar-notify", daemon=True).start()
    return stop
