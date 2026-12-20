"""Settings > Notifications: test a channel, switch it on or off, undo.

Switching follows the same rails as every other write in Siftar:

* **Dry run first.** The Test button sends a test message. A channel can be
  switched on only with a passed test of the same destination (by its
  fingerprint) from the last 15 minutes. If the address, URL or token changes
  afterwards, the channel stops sending ("needs a new test") until tested and
  switched on again.
* **Ledger.** Every switch is a ``notify_changes`` row with before and after
  snapshots, plus an audit row with the action name only.
* **Safety rails.** One test per channel per 30 seconds; messages are rate
  limited (see core.py).
* **Undo.** A change can be undone while the channel is as it left it. Undo
  of a switch-off switches it on again, so it needs a fresh test too.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from typing import Any

from .. import safelog
from ..config import Config
from ..db import tx, utcnow
from ..safelog import Event
from . import channels
from .channels import Channel, SendCode, SendFailed
from .words import Code, Message, lines

TEST_MAX_AGE_S = 15 * 60
TEST_GAP_S = 30

NOTIFY_TESTED = Event("notify.tested")
NOTIFY_CHANGED = Event("notify.changed")


class Refused(Exception):
    """A change the rails refused. ``code`` is a fixed word the page translates."""

    def __init__(self, code: str, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


def _iso(d: _dt.datetime) -> str:
    return d.isoformat(timespec="seconds")


def _audit(conn: sqlite3.Connection, action: str) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
        (utcnow(), action),
    )


def _row(conn: sqlite3.Connection, channel: Channel) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM notify_channels WHERE channel = ?", (channel.value,)
    ).fetchone()


def snapshot(conn: sqlite3.Connection, channel: Channel) -> dict[str, Any]:
    r = _row(conn, channel)
    if r is None:
        return {"enabled": False, "fingerprint": None}
    return {"enabled": bool(r["enabled"]), "fingerprint": r["fingerprint"]}


def _write(conn: sqlite3.Connection, channel: Channel, snap: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO notify_channels(channel, enabled, fingerprint, updated_at)"
        " VALUES (?, ?, ?, ?) ON CONFLICT(channel) DO UPDATE SET enabled = excluded.enabled,"
        " fingerprint = excluded.fingerprint, updated_at = excluded.updated_at",
        (channel.value, int(snap["enabled"]), snap["fingerprint"], utcnow()),
    )


def current_fingerprint(conn: sqlite3.Connection, cfg: Config, channel: Channel) -> str | None:
    try:
        return channels.fingerprint(conn, channels.destination(conn, cfg, channel))
    except SendFailed:
        return None


def state(conn: sqlite3.Connection, cfg: Config, channel: Channel) -> str:
    """not_set_up, off, on, or needs_test (on, but where it sends changed)."""
    if not channels.available(cfg, channel):
        return "not_set_up"
    snap = snapshot(conn, channel)
    if not snap["enabled"]:
        return "off"
    if current_fingerprint(conn, cfg, channel) != snap["fingerprint"]:
        return "needs_test"
    return "on"


def sending(conn: sqlite3.Connection, cfg: Config) -> list[Channel]:
    """Channels that are on and still send where they were tested."""
    return [c for c in Channel if state(conn, cfg, c) == "on"]


# -- test (the dry run) ------------------------------------------------------------


def test(conn: sqlite3.Connection, cfg: Config, channel: Channel) -> dict[str, Any]:
    """Send a test message now. Returns {ok, code}; the row is the dry run."""
    if not channels.available(cfg, channel):
        raise Refused("not_set_up")
    last = conn.execute(
        "SELECT at FROM notify_tests WHERE channel = ? ORDER BY id DESC LIMIT 1",
        (channel.value,),
    ).fetchone()
    if last is not None and last["at"] > _iso(_now() - _dt.timedelta(seconds=TEST_GAP_S)):
        raise Refused("too_soon", 429)
    fp: str | None = None
    code = SendCode.OK
    try:
        dest = channels.destination(conn, cfg, channel)
        fp = channels.fingerprint(conn, dest)
        msg = Message("test", {}, {}, link(cfg))
        channels.send(cfg, dest, msg, utcnow())
    except SendFailed as exc:
        code = exc.code
    ok = code is SendCode.OK
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO notify_tests(at, channel, fingerprint, ok, code) VALUES (?, ?, ?, ?, ?)",
            (utcnow(), channel.value, fp, int(ok), None if ok else code.value),
        )
        conn.execute(
            "INSERT INTO notify_sends(at, channel, kind, ok, code) VALUES (?, ?, 'test', ?, ?)",
            (utcnow(), channel.value, int(ok), None if ok else code.value),
        )
        _audit(conn, "notify.test")
    safelog.emit(NOTIFY_TESTED, channel=channel, code=code)
    return {"ok": ok, "code": None if ok else code.value, "test": cur.lastrowid}


def _passed_test(conn: sqlite3.Connection, cfg: Config, channel: Channel) -> tuple[int, str]:
    fp = current_fingerprint(conn, cfg, channel)
    if fp is None:
        raise Refused("test_required")
    since = _iso(_now() - _dt.timedelta(seconds=TEST_MAX_AGE_S))
    r = conn.execute(
        "SELECT id FROM notify_tests WHERE channel = ? AND ok = 1 AND fingerprint = ?"
        " AND at >= ? ORDER BY id DESC LIMIT 1",
        (channel.value, fp, since),
    ).fetchone()
    if r is None:
        raise Refused("test_required")
    return int(r["id"]), fp


# -- switch on / off, undo ---------------------------------------------------------


def _change(
    conn: sqlite3.Connection,
    channel: Channel,
    kind: str,
    after: dict[str, Any],
    test_id: int | None,
) -> int:
    before = snapshot(conn, channel)
    with tx(conn):
        _write(conn, channel, after)
        cur = conn.execute(
            "INSERT INTO notify_changes(at, channel, kind, before, after, test_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                utcnow(),
                channel.value,
                kind,
                json.dumps(before, sort_keys=True),
                json.dumps(after, sort_keys=True),
                test_id,
            ),
        )
        _audit(conn, f"notify.{kind}")
    safelog.emit(NOTIFY_CHANGED, channel=channel, on=bool(after["enabled"]))
    return int(cur.lastrowid or 0)


def switch(conn: sqlite3.Connection, cfg: Config, channel: Channel, on: bool) -> int:
    """Switch a channel on (needs a passed test) or off. Returns the change id."""
    if on:
        if not channels.available(cfg, channel):
            raise Refused("not_set_up")
        if state(conn, cfg, channel) == "on":
            raise Refused("no_change")
        test_id, fp = _passed_test(conn, cfg, channel)
        return _change(conn, channel, "on", {"enabled": True, "fingerprint": fp}, test_id)
    snap = snapshot(conn, channel)
    if not snap["enabled"]:
        raise Refused("no_change")
    return _change(conn, channel, "off", {**snap, "enabled": False}, None)


def undo(conn: sqlite3.Connection, cfg: Config, change_id: int) -> int:
    r = conn.execute("SELECT * FROM notify_changes WHERE id = ?", (change_id,)).fetchone()
    if r is None:
        raise KeyError(change_id)
    if r["undone_by"] is not None:
        raise Refused("already_undone")
    channel = Channel(r["channel"])
    if snapshot(conn, channel) != json.loads(r["after"]):
        raise Refused("changed_since")
    target = json.loads(r["before"])
    test_id = None
    if target["enabled"]:
        # Switching back on is a switch-on: it needs a passed test, of where it
        # sends now. If that moved, the old fingerprint can't come back.
        test_id, fp = _passed_test(conn, cfg, channel)
        if fp != target["fingerprint"]:
            raise Refused("test_required")
    new_id = _change(conn, channel, "undo", target, test_id)
    with tx(conn):
        conn.execute("UPDATE notify_changes SET undone_by = ? WHERE id = ?", (new_id, change_id))
    return new_id


# -- the page ---------------------------------------------------------------------


def link(cfg: Config) -> str | None:
    return f"{cfg.api.public_url}/" if cfg.api.public_url else None


def view(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    """Counts, states and codes only. Never an address, URL or token."""
    from .core import preview

    n = cfg.notify
    out_channels = []
    for c in Channel:
        last = conn.execute(
            "SELECT at, ok, code FROM notify_tests WHERE channel = ? ORDER BY id DESC LIMIT 1",
            (c.value,),
        ).fetchone()
        out_channels.append(
            {
                "channel": c.value,
                "state": state(conn, cfg, c),
                "signed": c is Channel.WEBHOOK and n.webhook_secret_file is not None,
                "token": c is Channel.PUSH and n.push_token_file is not None,
                "last_test": dict(last) if last else None,
            }
        )
    sends = [
        dict(r)
        for r in conn.execute(
            "SELECT id, at, channel, kind, ok, code, waiting, resolved FROM notify_sends"
            " ORDER BY id DESC LIMIT 20"
        )
    ]
    changes = [
        {
            "id": r["id"],
            "at": r["at"],
            "channel": r["channel"],
            "kind": r["kind"],
            "on": bool(json.loads(r["after"])["enabled"]),
            "undone": r["undone_by"] is not None,
        }
        for r in conn.execute("SELECT * FROM notify_changes ORDER BY id DESC LIMIT 10")
    ]
    waiting = preview(conn, cfg)
    return {
        "channels": out_channels,
        "public_url_set": bool(cfg.api.public_url),
        "mail_configured": cfg.mail.configured,
        "min_gap_minutes": n.min_gap_minutes,
        "max_per_day": n.max_per_day,
        "remind_hours": n.remind_hours,
        "server_down_minutes": n.server_down_minutes,
        "disk_percent": n.disk_percent,
        "waiting": [{"code": c.value, "count": k} for c, k in waiting.items()],
        "preview": lines(waiting, minutes=n.server_down_minutes, percent=n.disk_percent),
        "sends": sends,
        "changes": changes,
        "codes": [c.value for c in Code],
    }
