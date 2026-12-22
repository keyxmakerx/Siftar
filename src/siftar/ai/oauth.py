"""Sign-in for AI apps that can't be given a key: OAuth for one kind of client.

Siftar is its own small authorization server. There is no registration: the
operator makes a connection, gets its client id, and types that into the app.
So a stranger can't write anything here, and Siftar never fetches an address
someone else gives it. Codes and tokens only ever go to ``REDIRECT``.

A connection can be linked only while its window is open: for an hour after it
was made, or after "Link again", and once per window. Without that, whoever
learns a client id could send the operator a link that ties Siftar to someone
else's account.

Codes and tokens are random and kept as hashes. What an app may do is not in
them: every call looks up the connection's permissions, so changing those,
disconnecting or turning AI access off works at once.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

from ..auth.store import sha
from ..config import Config
from ..db import tx, utcnow
from .permissions import read
from .store import AiRefused, Connection, audit, enabled

REDIRECT = "https://claude.ai/api/mcp/auth_callback"

CLIENT_PREFIX = "siftar-"
CODE_PREFIX, ACCESS_PREFIX, REFRESH_PREFIX = "siftar_ac_", "siftar_at_", "siftar_rt_"
WINDOW = _dt.timedelta(hours=1)
CODE_TTL = _dt.timedelta(seconds=60)
ACCESS_TTL = _dt.timedelta(hours=1)
REFRESH_TTL = _dt.timedelta(days=60)  # after its last use, since each use gives a new one
GRACE = _dt.timedelta(seconds=60)  # a refresh whose answer got lost may be sent once more
KEEP_USED = _dt.timedelta(days=60)  # used ones are remembered, to notice them coming back

_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


class TokenRefused(Exception):  # noqa: N818 - reads better at the call site
    """``code`` is an OAuth error word."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


def _iso(t: _dt.datetime) -> str:
    return t.isoformat(timespec="microseconds")


def issuer(cfg: Config) -> str | None:
    """Siftar's own address, if sign-in can work at all: it needs https."""
    url = cfg.api.public_url
    return url if url and url.startswith("https://") else None


def resource(cfg: Config) -> str:
    return f"{issuer(cfg)}/mcp"


def is_resource(cfg: Config, given: str) -> bool:
    try:
        p = urlsplit(given)
        same = f"{p.scheme.lower()}://{p.netloc.lower()}{p.path}"
    except ValueError:
        return False
    return not (p.query or p.fragment) and same == resource(cfg)


# -- the connection ------------------------------------------------------------------


def new_client_id() -> str:
    return CLIENT_PREFIX + secrets.token_urlsafe(24)  # 192 random bits


def window_end() -> str:
    return _iso(_now() + WINDOW)


def open_window(conn: sqlite3.Connection, cid: int) -> None:
    """Let the app be linked (again) within the hour. A link that works keeps
    working until the new one is complete."""
    with tx(conn):
        done = conn.execute(
            "UPDATE ai_connections SET link_until = ? WHERE id = ? AND client_id IS NOT NULL"
            " AND revoked_at IS NULL",
            (window_end(), cid),
        ).rowcount
        if not done:
            raise KeyError("connection")
        audit(conn, "ai.link_open")


def view(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any] | None:
    """For the signed-in page. None for a connection with a key."""
    if r["client_id"] is None:
        return None
    now = _iso(_now())
    linked = conn.execute(
        "SELECT 1 FROM ai_tokens WHERE conn_id = ? AND kind = 'refresh' AND uses = 0"
        " AND expires_at > ? LIMIT 1",
        (r["id"], now),
    ).fetchone()
    is_open = r["link_until"] is not None and r["link_until"] > now
    return {
        "client_id": r["client_id"],
        "linked": linked is not None,
        "open_until": r["link_until"] if is_open else None,
    }


# -- the request to link ---------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """What the app asks for, as it came. Nothing in it is trusted."""

    client_id: str = ""
    redirect_uri: str = ""
    response_type: str = ""
    code_challenge: str = ""
    code_challenge_method: str = ""
    resource: str = ""
    state: str = ""


class LinkRefused(Exception):  # noqa: N818
    """``code`` is an OAuth error word that may be sent back to the app."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check(conn: sqlite3.Connection, cfg: Config, a: Link) -> sqlite3.Row:
    """The connection this would link. ``AiRefused`` when there is nobody to
    answer (unknown client, other address, closed window: all alike), and
    ``LinkRefused`` for what the app itself may be told."""
    r = None
    if issuer(cfg) and enabled(conn) and a.client_id and a.redirect_uri == REDIRECT:
        r = conn.execute(
            "SELECT * FROM ai_connections WHERE client_id = ? AND revoked_at IS NULL"
            " AND link_until > ?",
            (a.client_id, _iso(_now())),
        ).fetchone()
    if r is None:
        raise AiRefused("ai_link_closed")
    if a.response_type != "code":
        raise LinkRefused("unsupported_response_type")
    if a.code_challenge_method != "S256" or not _CHALLENGE.fullmatch(a.code_challenge):
        raise LinkRefused("invalid_request")
    if not is_resource(cfg, a.resource):
        raise LinkRefused("invalid_target")
    return r


def back(cfg: Config, a: Link, **values: str) -> str:
    """Where the browser goes next: always ``REDIRECT``, whatever was asked."""
    q = {**values, "iss": issuer(cfg) or ""}
    if a.state:
        q["state"] = a.state
    return f"{REDIRECT}?{urlencode(q)}"


def allow(conn: sqlite3.Connection, cfg: Config, a: Link) -> str:
    """The operator said yes, with their password. Checks everything again and
    closes the window. Older tokens stay until the app fetches its new ones."""
    code = CODE_PREFIX + secrets.token_urlsafe(32)
    with tx(conn):
        r = check(conn, cfg, a)
        prune(conn)
        conn.execute("UPDATE ai_connections SET link_until = NULL WHERE id = ?", (r["id"],))
        _put(conn, int(r["id"]), "code", code, CODE_TTL, {"challenge": a.code_challenge})
        audit(conn, "ai.link_allowed")
    return back(cfg, a, code=code)


# -- tokens ------------------------------------------------------------------------------


def _put(
    conn: sqlite3.Connection,
    cid: int,
    kind: str,
    secret: str,
    ttl: _dt.timedelta,
    bound: dict[str, str] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO ai_tokens(conn_id, kind, hash, bound, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (cid, kind, sha(secret), json.dumps(bound or {}), utcnow(), _iso(_now() + ttl)),
    )


def _pair(conn: sqlite3.Connection, cid: int) -> dict[str, Any]:
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    _put(conn, cid, "access", access, ACCESS_TTL)
    _put(conn, cid, "refresh", refresh, REFRESH_TTL)
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh,
    }


def forget(conn: sqlite3.Connection, cid: int) -> None:
    """Every code and token of a connection. Call inside a transaction."""
    conn.execute("DELETE FROM ai_tokens WHERE conn_id = ?", (cid,))


def prune(conn: sqlite3.Connection) -> None:
    """Drop what is of no more use. Call inside a transaction."""
    now = _now()
    conn.execute(
        "DELETE FROM ai_tokens WHERE expires_at <= ? AND (used_at IS NULL OR used_at <= ?)",
        (_iso(now), _iso(now - KEEP_USED)),
    )


def _find(conn: sqlite3.Connection, kind: str, secret: str, client_id: str) -> sqlite3.Row:
    r = conn.execute(
        "SELECT t.*, c.client_id FROM ai_tokens t JOIN ai_connections c ON c.id = t.conn_id"
        " WHERE t.hash = ? AND t.kind = ? AND c.revoked_at IS NULL",
        (sha(secret), kind),
    ).fetchone()
    if r is None or not hmac.compare_digest(
        str(r["client_id"]).encode(), client_id.encode("utf-8", "replace")
    ):
        raise TokenRefused("invalid_grant")
    return r


def _use(conn: sqlite3.Connection, r: sqlite3.Row) -> None:
    conn.execute(
        "UPDATE ai_tokens SET uses = uses + 1, used_at = COALESCE(used_at, ?) WHERE id = ?",
        (_iso(_now()), r["id"]),
    )


def _came_back(conn: sqlite3.Connection, r: sqlite3.Row) -> None:
    """One that was used up is sent again: someone else may have it. The link
    ends, for everyone who holds a part of it."""
    forget(conn, int(r["conn_id"]))
    audit(conn, "ai.link_reused")


def exchange(
    conn: sqlite3.Connection, *, client_id: str, code: str, verifier: str, to: str
) -> dict[str, Any]:
    """A code for the first pair of tokens. It replaces the link before it."""
    with tx(conn):
        r = _find(conn, "code", code, client_id)
        if to != REDIRECT:
            raise TokenRefused("invalid_grant")
        digest = hashlib.sha256(verifier.encode("utf-8", "replace")).digest()
        got = base64.urlsafe_b64encode(digest).rstrip(b"=")
        want = json.loads(r["bound"])["challenge"].encode()
        if not _VERIFIER.fullmatch(verifier) or not hmac.compare_digest(got, want):
            raise TokenRefused("invalid_grant")
        if r["uses"]:
            _came_back(conn, r)
            out = None
        elif r["expires_at"] <= _iso(_now()):
            raise TokenRefused("invalid_grant")
        else:
            cid = int(r["conn_id"])
            conn.execute("DELETE FROM ai_tokens WHERE conn_id = ? AND id != ?", (cid, r["id"]))
            _use(conn, r)
            out = _pair(conn, cid)
            audit(conn, "ai.linked")
    if out is None:  # after the commit: the link's end must stick
        raise TokenRefused("invalid_grant")
    return out


def refresh(conn: sqlite3.Connection, *, client_id: str, token: str) -> dict[str, Any]:
    """A new pair for a refresh token, which is used up by it. For a minute it
    may be sent once more, for an app that never got the answer. More than that
    is refused, but only one that comes back after the minute ends the link: an
    app that refreshes several times at once is likelier than a thief."""
    with tx(conn):
        r = _find(conn, "refresh", token, client_id)
        now = _now()
        if r["uses"] and _iso(now - GRACE) > r["used_at"]:
            _came_back(conn, r)
            out = None
        elif r["uses"] > 1 or r["expires_at"] <= _iso(now):
            raise TokenRefused("invalid_grant")
        else:
            _use(conn, r)
            out = _pair(conn, int(r["conn_id"]))
            prune(conn)
    if out is None:
        raise TokenRefused("invalid_grant")
    return out


def by_token(conn: sqlite3.Connection, token: str) -> Connection | None:
    """The live connection an access token belongs to, if AI access is on."""
    if not enabled(conn) or not token.startswith(ACCESS_PREFIX) or len(token) > 200:
        return None
    r = conn.execute(
        "SELECT c.* FROM ai_tokens t JOIN ai_connections c ON c.id = t.conn_id"
        " WHERE t.hash = ? AND t.kind = 'access' AND t.expires_at > ? AND c.revoked_at IS NULL",
        (sha(token), _iso(_now())),
    ).fetchone()
    if r is None:
        return None
    return Connection(int(r["id"]), r["instance"], read(r["permissions"]))
