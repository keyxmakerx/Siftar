"""AI connections: keys, permissions, requests, hidden tags and the log.

Two callers. The signed-in page (``api/ai_routes.py``) makes and changes
connections and answers requests. The MCP endpoint (``api/mcp.py``) looks a
key up, checks a permission and leaves requests. Nothing an AI app can reach
writes a permission, a hidden tag or an answer.

Whatever gives an app more needs the password again: turning AI access on, a
new connection, a wider permission, showing a hidden tag. Taking away never
does, and works at once.
"""

from __future__ import annotations

import datetime as _dt
import enum
import json
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..auth.store import sha
from ..db import kv_get, kv_set, tx, utcnow
from ..instances import ensure_row
from . import counts, own
from .hidden import TAG_MAX, Scope, fold
from .permissions import Permission, Setting, dump, read, widens

ENABLED_KV = "ai.enabled"
KEY_PREFIX = "siftar_ai_"
MAX_CONNECTIONS = 20
MAX_HIDDEN = 500
MAX_WAITING = 10  # per connection
REASON_MAX = 300
REQUEST_TTL = _dt.timedelta(days=7)
APPROVAL_TTL = _dt.timedelta(hours=1)
DENIED_FOR = _dt.timedelta(hours=24)  # the same request again is refused meanwhile
LOG_KEEP = 1000


class AiRefused(Exception):  # noqa: N818 - reads better at the call site
    """``code`` is a fixed word the page or the AI app gets words for."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Kind(enum.StrEnum):
    USE = "use"
    PERMISSION = "permission"


class Answer(enum.StrEnum):
    ONCE = "once"
    ALWAYS = "always"
    DENY = "deny"


class Outcome(enum.StrEnum):
    OK = "ok"
    ASKED = "asked"
    DENIED = "denied"
    NOT_READY = "not_ready"


@dataclass(frozen=True)
class Connection:
    id: int
    instance: str
    permissions: Mapping[Permission, Setting]


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


def _iso(t: _dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def audit(conn: sqlite3.Connection, action: str) -> None:
    """Call inside a transaction."""
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
        (utcnow(), action),
    )


def plain(text: object, limit: int) -> str:
    """Text as one plain line: no control, invisible or direction-changing
    characters, so what the operator reads is what was sent."""
    if not isinstance(text, str):
        return ""
    kept = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    return " ".join(kept.split())[:limit]


# -- the switch ----------------------------------------------------------------


def enabled(conn: sqlite3.Connection) -> bool:
    return kv_get(conn, ENABLED_KV) == "1"


def set_enabled(conn: sqlite3.Connection, on: bool) -> None:
    with tx(conn):
        kv_set(conn, ENABLED_KV, "1" if on else None)
        own.prune(conn)
        audit(conn, "ai.on" if on else "ai.off")


# -- connections ---------------------------------------------------------------


def _get(conn: sqlite3.Connection, cid: int) -> sqlite3.Row:
    r = conn.execute(
        "SELECT * FROM ai_connections WHERE id = ? AND revoked_at IS NULL", (cid,)
    ).fetchone()
    if r is None:
        raise KeyError("connection")
    return r


def create(
    conn: sqlite3.Connection,
    name: str,
    instance: str,
    permissions: Mapping[Permission, Setting],
    *,
    signs_in: bool = False,
) -> tuple[int, str]:
    """A new connection and its key. The key is returned once and kept as a
    hash. With ``signs_in`` it gets a client id instead (see ``oauth``), and
    the key returned is one nobody should be given."""
    from . import oauth

    name = plain(name, 60)
    if not name:
        raise AiRefused("ai_name")
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    with tx(conn):
        live = conn.execute(
            "SELECT COUNT(*) FROM ai_connections WHERE revoked_at IS NULL"
        ).fetchone()[0]
        if live >= MAX_CONNECTIONS:
            raise AiRefused("ai_too_many")
        ensure_row(conn, instance)
        cur = conn.execute(
            "INSERT INTO ai_connections(name, instance, key_hash, permissions, created_at,"
            " client_id, link_until) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                instance,
                sha(key),
                dump({**read(None), **permissions}),
                utcnow(),
                oauth.new_client_id() if signs_in else None,
                oauth.window_end() if signs_in else None,
            ),
        )
        audit(conn, "ai.connect")
    return int(cur.lastrowid or 0), key


def by_key(conn: sqlite3.Connection, key: str) -> Connection | None:
    """The live connection with this key, if AI access is on."""
    if not enabled(conn) or not key.startswith(KEY_PREFIX) or len(key) > 200:
        return None
    r = conn.execute(
        "SELECT * FROM ai_connections WHERE key_hash = ? AND client_id IS NULL"
        " AND revoked_at IS NULL",
        (sha(key),),
    ).fetchone()
    if r is None:
        return None
    return Connection(int(r["id"]), r["instance"], read(r["permissions"]))


def is_wider(conn: sqlite3.Connection, cid: int, new: Mapping[Permission, Setting]) -> bool:
    return widens(read(_get(conn, cid)["permissions"]), new)


def set_permissions(
    conn: sqlite3.Connection,
    cid: int,
    new: Mapping[Permission, Setting],
    *,
    may_widen: bool,
) -> None:
    """``may_widen``: the password was just checked. Decided again here, inside
    the transaction, so a change in between can't slip a wider setting in."""
    with tx(conn):
        old = read(_get(conn, cid)["permissions"])
        if widens(old, new) and not may_widen:
            raise AiRefused("password_needed")
        conn.execute(
            "UPDATE ai_connections SET permissions = ? WHERE id = ?", (dump({**old, **new}), cid)
        )
        # Whatever was approved or waiting under the old setting starts over.
        for p, s in new.items():
            if s is not old[p]:
                conn.execute(
                    "DELETE FROM ai_requests WHERE conn_id = ? AND permission = ?", (cid, p.value)
                )
        own.prune(conn)
        audit(conn, "ai.permissions")


def revoke(conn: sqlite3.Connection, cid: int) -> None:
    from . import oauth

    with tx(conn):
        _get(conn, cid)
        conn.execute("UPDATE ai_connections SET revoked_at = ? WHERE id = ?", (utcnow(), cid))
        conn.execute("DELETE FROM ai_requests WHERE conn_id = ?", (cid,))
        oauth.forget(conn, cid)
        own.prune(conn)
        audit(conn, "ai.disconnect")


# -- requests ------------------------------------------------------------------


def _find(
    conn: sqlite3.Connection, cid: int, kind: Kind, permission: Permission, args: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ai_requests WHERE conn_id = ? AND kind = ? AND permission = ?"
        " AND args = ? AND expires_at > ? ORDER BY id DESC LIMIT 1",
        (cid, kind.value, permission.value, args, _iso(_now())),
    ).fetchone()


def ask(
    conn: sqlite3.Connection,
    c: Connection,
    kind: Kind,
    permission: Permission,
    args: Mapping[str, Any] | None = None,
    reason: object = "",
) -> str:
    """Leave a request, or find the same one. Returns its state: ``waiting``,
    ``approved`` or ``denied``."""
    raw = json.dumps(dict(args or {}), sort_keys=True)
    with tx(conn):
        got = _find(conn, c.id, kind, permission, raw)
        if got is not None:
            return str(got["state"])
        n = conn.execute(
            "SELECT COUNT(*) FROM ai_requests WHERE conn_id = ? AND state = 'waiting'"
            " AND expires_at > ?",
            (c.id, _iso(_now())),
        ).fetchone()[0]
        if n >= MAX_WAITING:
            raise AiRefused("too_many_requests")
        conn.execute("DELETE FROM ai_requests WHERE expires_at <= ?", (_iso(_now()),))
        conn.execute(
            "INSERT INTO ai_requests(conn_id, kind, permission, args, reason, state, at,"
            " expires_at) VALUES (?, ?, ?, ?, ?, 'waiting', ?, ?)",
            (
                c.id,
                kind.value,
                permission.value,
                raw,
                plain(reason, REASON_MAX),
                utcnow(),
                _iso(_now() + REQUEST_TTL),
            ),
        )
    return "waiting"


def check(
    conn: sqlite3.Connection,
    c: Connection,
    permission: Permission,
    args: Mapping[str, Any] | None = None,
) -> Outcome:
    """May this app do this now? "Ask me" leaves a request for these exact
    arguments and says yes only once the operator approved it."""
    setting = c.permissions.get(permission, Setting.DENIED)
    if setting is Setting.ALLOWED:
        return Outcome.OK
    if setting is not Setting.ASK:
        return Outcome.DENIED
    state = ask(conn, c, Kind.USE, permission, args)
    return {"approved": Outcome.OK, "waiting": Outcome.ASKED}.get(state, Outcome.DENIED)


def may_now(conn: sqlite3.Connection, c: Connection, permission: Permission) -> bool:
    """Like ``check``, without leaving a request."""
    setting = c.permissions.get(permission, Setting.DENIED)
    if setting is not Setting.ASK:
        return setting is Setting.ALLOWED
    got = _find(conn, c.id, Kind.USE, permission, "{}")
    return got is not None and got["state"] == "approved"


def waiting(conn: sqlite3.Connection) -> int:
    if not enabled(conn):
        return 0
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM ai_requests WHERE state = 'waiting' AND expires_at > ?",
            (_iso(_now()),),
        ).fetchone()[0]
    )


def request(conn: sqlite3.Connection, rid: int) -> sqlite3.Row:
    r = conn.execute(
        "SELECT * FROM ai_requests WHERE id = ? AND state = 'waiting' AND expires_at > ?",
        (rid, _iso(_now())),
    ).fetchone()
    if r is None:
        raise KeyError("request")
    return r


def answer(conn: sqlite3.Connection, rid: int, how: Answer) -> None:
    """The operator's answer. "Once" covers those exact arguments for an hour.
    "Always" allows the permission from now on; the route has checked the
    password by then."""
    r = request(conn, rid)
    if how is Answer.ALWAYS:
        set_permissions(
            conn, int(r["conn_id"]), {Permission(r["permission"]): Setting.ALLOWED}, may_widen=True
        )
        return
    if how is Answer.ONCE and r["kind"] != Kind.USE.value:
        raise AiRefused("invalid")
    yes = how is Answer.ONCE
    with tx(conn):
        cur = conn.execute(
            "UPDATE ai_requests SET state = ?, decided_at = ?, expires_at = ?"
            " WHERE id = ? AND state = 'waiting'",
            (
                "approved" if yes else "denied",
                utcnow(),
                _iso(_now() + (APPROVAL_TTL if yes else DENIED_FOR)),
                rid,
            ),
        )
        if cur.rowcount != 1:
            raise KeyError("request")
        audit(conn, "ai.approve" if yes else "ai.deny")


# -- hidden tags ---------------------------------------------------------------


def hide(conn: sqlite3.Connection, tags: Iterable[str], scope: Scope, *, may_show: bool) -> None:
    """Hide tags, or change how much of them is hidden: all of them, or none if
    one is refused. Going from items to name only shows more, so it needs
    ``may_show`` (the password was checked)."""
    with tx(conn):
        for raw in tags:
            _hide(conn, raw, scope, may_show)
        audit(conn, "ai.hide")


def _hide(conn: sqlite3.Connection, raw: str, scope: Scope, may_show: bool) -> None:
    tag = plain(raw, TAG_MAX + 1)
    key = fold(tag)
    if not key or len(tag) > TAG_MAX:
        raise AiRefused("ai_tag")
    old = conn.execute("SELECT scope FROM ai_hidden WHERE tag_key = ?", (key,)).fetchone()
    if old is not None and old["scope"] == Scope.ITEMS.value and scope is Scope.NAME:
        if not may_show:
            raise AiRefused("password_needed")
    if old is None and conn.execute("SELECT COUNT(*) FROM ai_hidden").fetchone()[0] >= (MAX_HIDDEN):
        raise AiRefused("ai_too_many")
    conn.execute(
        "INSERT INTO ai_hidden(tag, tag_key, scope, at) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(tag_key) DO UPDATE SET scope = excluded.scope",
        (tag, key, scope.value, utcnow()),
    )


def show(conn: sqlite3.Connection, ids: Iterable[int]) -> None:
    """Stop hiding these tags, all or none. The route has checked the password."""
    with tx(conn):
        for hid in ids:
            if conn.execute("DELETE FROM ai_hidden WHERE id = ?", (hid,)).rowcount != 1:
                raise KeyError("hidden")
        audit(conn, "ai.show")


# -- the log -------------------------------------------------------------------


def log(conn: sqlite3.Connection, c: Connection, tool: str, outcome: Outcome, n: int = 0) -> None:
    """``tool`` is one of the endpoint's own tool names, never what was sent."""
    with tx(conn):
        conn.execute(
            "INSERT INTO ai_log(conn_id, at, tool, outcome, n) VALUES (?, ?, ?, ?, ?)",
            (c.id, utcnow(), tool, outcome.value, n),
        )
        conn.execute("DELETE FROM ai_log WHERE id <= (SELECT MAX(id) FROM ai_log) - ?", (LOG_KEEP,))
        conn.execute("UPDATE ai_connections SET last_used = ? WHERE id = ?", (utcnow(), c.id))


# -- the page ------------------------------------------------------------------


def view(conn: sqlite3.Connection) -> dict[str, Any]:
    """Everything Settings > AI access shows. Never a key or its hash."""
    from . import oauth

    now = _iso(_now())
    return {
        "enabled": enabled(conn),
        "permissions": [p.value for p in Permission],
        "connections": [
            {
                "id": r["id"],
                "name": r["name"],
                "instance": r["instance"],
                "permissions": {p.value: s.value for p, s in read(r["permissions"]).items()},
                "created_at": r["created_at"],
                "last_used": r["last_used"],
                "link": oauth.view(conn, r),
            }
            for r in conn.execute(
                "SELECT * FROM ai_connections WHERE revoked_at IS NULL ORDER BY id"
            )
        ],
        "requests": [
            {
                "id": r["id"],
                "connection": r["name"],
                "kind": r["kind"],
                "permission": r["permission"],
                "reason": r["reason"],
                "at": r["at"],
            }
            for r in conn.execute(
                "SELECT q.*, c.name FROM ai_requests q JOIN ai_connections c ON c.id = q.conn_id"
                " WHERE q.state = 'waiting' AND q.expires_at > ? ORDER BY q.id",
                (now,),
            )
        ],
        "hidden": [
            {"id": r["id"], "tag": r["tag"], "scope": r["scope"], "matched": r["matched"]}
            for r in conn.execute("SELECT * FROM ai_hidden ORDER BY tag_key")
        ],
        "log": [
            {
                "at": r["at"],
                "connection": r["name"],
                "tool": r["tool"],
                "outcome": r["outcome"],
                "n": r["n"],
            }
            for r in conn.execute(
                "SELECT l.*, c.name FROM ai_log l JOIN ai_connections c ON c.id = l.conn_id"
                " ORDER BY l.id DESC LIMIT 50"
            )
        ],
    }


def want_counts(conn: sqlite3.Connection, instance: str) -> None:
    with tx(conn):
        counts.want(conn, instance)
