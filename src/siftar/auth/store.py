"""The account, its sessions, two-factor, recovery codes and passkeys, in the
database. Every function takes an open connection; callers own transactions
unless a function says it opens its own.
"""

from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import hmac
import secrets
import sqlite3
from dataclasses import dataclass

from ..config import PLAIN_ADDRESS, PLAIN_ADDRESS_MAX
from ..db import tx, utcnow
from . import passwords, totp

SESSION_IDLE = _dt.timedelta(hours=24)  # signed out after a day unused
SESSION_MAX = _dt.timedelta(days=30)  # and after a month in any case
PENDING_TTL = _dt.timedelta(minutes=5)  # password done, waiting for the code
ENROL_TTL = _dt.timedelta(minutes=30)  # password done, no passkey or app set up yet
RESET_TTL = _dt.timedelta(minutes=30)  # a "Forgot password" link
RESET_LIVE_MAX = 3  # unused, unexpired reset links at once
CHALLENGE_TTL = _dt.timedelta(minutes=5)
FAIL_WINDOW = _dt.timedelta(minutes=15)
FAIL_LIMIT = 10
USERNAME_MAX = 64
RECOVERY_CODES = 10


class AuthRefused(ValueError):
    """A sign-in step was refused. ``code`` is shown to the page as is."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


def _iso(t: _dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _parse(s: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(s)


def sha(token: str | bytes) -> str:
    data = token.encode() if isinstance(token, str) else token
    return hashlib.sha256(data).hexdigest()


# -- the account -------------------------------------------------------------


def has_account(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM auth_account WHERE id = 1").fetchone() is not None


def check_username(username: object) -> str:
    if not isinstance(username, str):
        raise AuthRefused("bad_username")
    u = username.strip()
    if not 1 <= len(u) <= USERNAME_MAX or any(c in u for c in "\r\n\t\x00"):
        raise AuthRefused("bad_username")
    return u


def create_account(conn: sqlite3.Connection, username: object, password: object) -> None:
    """First-run setup. Refused once an account exists."""
    u = check_username(username)
    try:
        hashed = passwords.hash_password(passwords.check_policy(password))
    except passwords.WeakPassword:
        raise AuthRefused("weak_password") from None
    now = utcnow()
    with tx(conn):
        if has_account(conn):
            raise AuthRefused("already_set_up")
        conn.execute(
            "INSERT INTO auth_account(id, username, password, user_handle, created_at, changed_at)"
            " VALUES (1, ?, ?, ?, ?, ?)",
            (u, hashed, secrets.token_bytes(16), now, now),
        )


def account(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM auth_account WHERE id = 1").fetchone()


def check_password(conn: sqlite3.Connection, password: object, username: object = None) -> bool:
    """True when the password (and the username, if given) match the account.

    Always runs the slow hash, even without an account, so timing says nothing.
    """
    row = account(conn)
    stored = row["password"] if row else _dummy_hash()
    ok = passwords.verify_password(password, stored)
    if username is not None and row is not None:
        ok = ok and isinstance(username, str) and username.strip() == row["username"]
    return ok and row is not None


def require_password(conn: sqlite3.Connection, password: object) -> None:
    """The one re-check for anything that changes how you sign in (adding
    two-factor or a passkey, changing the password, ...). Refuses with
    ``password_needed``, ``too_many_attempts`` or ``wrong_password``; a wrong
    password counts towards the lockout.

    Call it before opening the change's transaction: it writes the failure
    in its own, so a rollback can't erase it. Raises RuntimeError if called
    inside one.
    """
    if conn.in_transaction:
        raise RuntimeError("require_password must run outside a transaction")
    if not isinstance(password, str) or not password:
        raise AuthRefused("password_needed")
    if locked_out(conn):
        raise AuthRefused("too_many_attempts")
    if not check_password(conn, password):
        record_failure(conn)
        raise AuthRefused("wrong_password")


def set_password(conn: sqlite3.Connection, new_password: object) -> None:
    try:
        hashed = passwords.hash_password(passwords.check_policy(new_password))
    except passwords.WeakPassword:
        raise AuthRefused("weak_password") from None
    conn.execute(
        "UPDATE auth_account SET password = ?, changed_at = ? WHERE id = 1", (hashed, utcnow())
    )


def set_username(conn: sqlite3.Connection, username: object) -> None:
    conn.execute(
        "UPDATE auth_account SET username = ?, changed_at = ? WHERE id = 1",
        (check_username(username), utcnow()),
    )


def reset_all(conn: sqlite3.Connection) -> None:
    """Recovery: forget the account and everything with it. The page then shows
    first-run setup again. Run from the server only (``siftar auth reset``)."""
    with tx(conn):
        for table in (
            "auth_sessions",
            "auth_challenges",
            "auth_passkeys",
            "auth_recovery_codes",
            "auth_totp",
            "auth_reset_tokens",
            "auth_account",
            "auth_failures",
        ):
            conn.execute(f"DELETE FROM {table}")  # noqa: S608 (fixed names)


# -- failed attempts -----------------------------------------------------------


def locked_out(conn: sqlite3.Connection) -> bool:
    since = _iso(_now() - FAIL_WINDOW)
    n = conn.execute("SELECT COUNT(*) FROM auth_failures WHERE at > ?", (since,)).fetchone()[0]
    return n >= FAIL_LIMIT


def record_failure(conn: sqlite3.Connection) -> None:
    with tx(conn):
        conn.execute("INSERT INTO auth_failures(at) VALUES (?)", (utcnow(),))
        conn.execute("DELETE FROM auth_failures WHERE at < ?", (_iso(_now() - FAIL_WINDOW),))


def clear_failures(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM auth_failures")


# -- sessions ------------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    id: str  # sha256 of the cookie token
    # "full"; "second" (password done, a code or the passkey is due); or
    # "enrol" (password done, no passkey or app yet: may only add one)
    level: str
    created_at: _dt.datetime


def new_session(conn: sqlite3.Connection, level: str) -> str:
    """Start a session and return its cookie token (kept only as a hash)."""
    token = secrets.token_urlsafe(32)
    now = _now()
    ttl = {"second": PENDING_TTL, "enrol": ENROL_TTL}.get(level, SESSION_IDLE)
    expires = now + ttl
    conn.execute(
        "INSERT INTO auth_sessions(id, level, created_at, last_seen, expires_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (sha(token), level, _iso(now), _iso(now), _iso(expires)),
    )
    return token


def session(conn: sqlite3.Connection, token: str | None, *, touch: bool = True) -> Session | None:
    if not token or len(token) > 128:
        return None
    sid = sha(token)
    row = conn.execute("SELECT * FROM auth_sessions WHERE id = ?", (sid,)).fetchone()
    if row is None:
        return None
    now = _now()
    created = _parse(row["created_at"])
    if now >= _parse(row["expires_at"]) or now - created >= SESSION_MAX:
        conn.execute("DELETE FROM auth_sessions WHERE id = ?", (sid,))
        return None
    if touch and row["level"] == "full":
        last = _parse(row["last_seen"])
        if now - last > _dt.timedelta(minutes=1):  # don't write on every request
            conn.execute(
                "UPDATE auth_sessions SET last_seen = ?, expires_at = ? WHERE id = ?",
                (_iso(now), _iso(min(now + SESSION_IDLE, created + SESSION_MAX)), sid),
            )
    return Session(sid, row["level"], created)


def end_session(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute("DELETE FROM auth_sessions WHERE id = ?", (session_id,))


def revoke_sessions(conn: sqlite3.Connection, keep: str | None = None) -> int:
    """Sign out every session except ``keep`` (a session id). Returns how many."""
    cur = conn.execute("DELETE FROM auth_sessions WHERE id IS NOT ?", (keep,))
    return cur.rowcount


def sessions_summary(conn: sqlite3.Connection, current: str | None = None) -> dict[str, object]:
    rows = conn.execute(
        "SELECT id, created_at, last_seen FROM auth_sessions WHERE level = 'full'"
        " ORDER BY last_seen DESC"
    ).fetchall()
    others = [r for r in rows if r["id"] != current]
    return {
        "signed_in_elsewhere": len(others),
        "last_seen_elsewhere": others[0]["last_seen"] if others else None,
    }


def prune(conn: sqlite3.Connection) -> None:
    now = _iso(_now())
    conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now,))
    conn.execute(
        "DELETE FROM auth_challenges WHERE created_at <= ?", (_iso(_now() - CHALLENGE_TTL),)
    )


# -- two-factor ------------------------------------------------------------------


def totp_enabled(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT enabled FROM auth_totp WHERE id = 1").fetchone()
    return bool(row and row["enabled"])


def totp_begin(conn: sqlite3.Connection) -> str:
    """Start (or restart) setting up two-factor. Returns the new secret.

    Refused while two-factor is on: turn it off first.
    """
    if totp_enabled(conn):
        raise AuthRefused("totp_already_on")
    secret = totp.new_secret()
    conn.execute(
        "INSERT INTO auth_totp(id, secret, enabled, last_step, created_at)"
        " VALUES (1, ?, 0, NULL, ?)"
        " ON CONFLICT(id) DO UPDATE SET secret = excluded.secret, enabled = 0,"
        " last_step = NULL, created_at = excluded.created_at",
        (secret, utcnow()),
    )
    return secret


def _totp_match(conn: sqlite3.Connection, code: object, *, enabled: bool) -> bool:
    row = conn.execute("SELECT * FROM auth_totp WHERE id = 1").fetchone()
    if row is None or bool(row["enabled"]) != enabled:
        return False
    step = totp.match(row["secret"], code, last_step=row["last_step"])
    if step is None:
        return False
    conn.execute("UPDATE auth_totp SET last_step = ? WHERE id = 1", (step,))
    return True


def totp_enable(conn: sqlite3.Connection, code: object) -> list[str]:
    """Finish setting up two-factor with a code from the app.

    Returns a fresh set of recovery codes, shown once.
    """
    if not _totp_match(conn, code, enabled=False):
        raise AuthRefused("wrong_code")
    conn.execute("UPDATE auth_totp SET enabled = 1 WHERE id = 1")
    return recovery_codes_new(conn)


def totp_check(conn: sqlite3.Connection, code: object) -> bool:
    """A current code for the two-factor that is on (each code works once)."""
    return _totp_match(conn, code, enabled=True)


def totp_disable(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM auth_totp")
    conn.execute("DELETE FROM auth_recovery_codes")


# -- recovery codes ----------------------------------------------------------------


def _norm_code(code: object) -> str | None:
    if not isinstance(code, str):
        return None
    c = code.replace("-", "").replace(" ", "").lower()
    return c if len(c) == 10 and c.isalnum() else None


def recovery_codes_new(conn: sqlite3.Connection) -> list[str]:
    """Replace the recovery codes. Returns the new ones, shown to the owner once."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["".join(secrets.choice(alphabet) for _ in range(10)) for _ in range(RECOVERY_CODES)]
    now = utcnow()
    conn.execute("DELETE FROM auth_recovery_codes")
    conn.executemany(
        "INSERT INTO auth_recovery_codes(code_hash, created_at) VALUES (?, ?)",
        [(sha(c), now) for c in codes],
    )
    return [f"{c[:5]}-{c[5:]}" for c in codes]


def recovery_codes_left(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM auth_recovery_codes WHERE used_at IS NULL"
    ).fetchone()[0]


def recovery_code_use(conn: sqlite3.Connection, code: object) -> bool:
    c = _norm_code(code)
    if c is None:
        return False
    cur = conn.execute(
        "UPDATE auth_recovery_codes SET used_at = ? WHERE code_hash = ? AND used_at IS NULL",
        (utcnow(), sha(c)),
    )
    return cur.rowcount == 1


# -- passkeys ------------------------------------------------------------------------


def challenge_new(
    conn: sqlite3.Connection, kind: str, session_id: str | None = None
) -> tuple[str, bytes]:
    cid = secrets.token_urlsafe(18)
    challenge = secrets.token_bytes(32)
    conn.execute(
        "INSERT INTO auth_challenges(id, kind, challenge, session, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (cid, kind, challenge, session_id, utcnow()),
    )
    return cid, challenge


def challenge_take(
    conn: sqlite3.Connection, cid: object, kind: str, session_id: str | None = None
) -> bytes:
    """Use up a challenge. Each one works once, for five minutes."""
    if not isinstance(cid, str) or len(cid) > 64:
        raise AuthRefused("challenge_expired")
    row = conn.execute("SELECT * FROM auth_challenges WHERE id = ?", (cid,)).fetchone()
    conn.execute("DELETE FROM auth_challenges WHERE id = ?", (cid,))
    if (
        row is None
        or row["kind"] != kind
        or row["session"] != session_id
        or _now() - _parse(row["created_at"]) > CHALLENGE_TTL
    ):
        raise AuthRefused("challenge_expired")
    return bytes(row["challenge"])


def passkeys_list(conn: sqlite3.Connection) -> list[dict[str, object]]:
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "created_at": r["created_at"],
            "last_used": r["last_used"],
        }
        for r in conn.execute("SELECT * FROM auth_passkeys ORDER BY id")
    ]


def passkey_ids(conn: sqlite3.Connection) -> list[bytes]:
    return [bytes(r[0]) for r in conn.execute("SELECT cred_id FROM auth_passkeys ORDER BY id")]


def check_passkey_name(name: object) -> str:
    if not isinstance(name, str):
        raise AuthRefused("bad_name")
    n = name.strip()
    if not 1 <= len(n) <= 64 or any(c in n for c in "\r\n\t\x00"):
        raise AuthRefused("bad_name")
    return n


def passkey_add(
    conn: sqlite3.Connection,
    *,
    name: object,
    cred_id: bytes,
    public_key: bytes,
    alg: int,
    sign_count: int,
) -> int:
    n = check_passkey_name(name)
    if conn.execute("SELECT COUNT(*) FROM auth_passkeys").fetchone()[0] >= 20:
        raise AuthRefused("too_many_passkeys")
    try:
        cur = conn.execute(
            "INSERT INTO auth_passkeys(cred_id, public_key, alg, sign_count, name, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (cred_id, public_key, alg, sign_count, n, utcnow()),
        )
    except sqlite3.IntegrityError:
        raise AuthRefused("passkey_exists") from None
    return int(cur.lastrowid or 0)


def passkey_by_cred(conn: sqlite3.Connection, cred_id: bytes) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM auth_passkeys WHERE cred_id = ?", (cred_id,)).fetchone()


def passkey_used(conn: sqlite3.Connection, passkey_id: int, sign_count: int) -> None:
    conn.execute(
        "UPDATE auth_passkeys SET sign_count = ?, last_used = ? WHERE id = ?",
        (sign_count, utcnow(), passkey_id),
    )


def passkey_rename(conn: sqlite3.Connection, passkey_id: int, name: object) -> bool:
    cur = conn.execute(
        "UPDATE auth_passkeys SET name = ? WHERE id = ?", (check_passkey_name(name), passkey_id)
    )
    return cur.rowcount == 1


def passkey_delete(conn: sqlite3.Connection, passkey_id: int) -> bool:
    return conn.execute("DELETE FROM auth_passkeys WHERE id = ?", (passkey_id,)).rowcount == 1


def second_methods(conn: sqlite3.Connection) -> list[str]:
    """What can finish a password sign-in: "app" (a code or recovery code)
    and/or "passkey"."""
    p = protection(conn)
    return {"both": ["app", "passkey"], "app": ["app"], "passkey": ["passkey"]}.get(p, [])


def protection(conn: sqlite3.Connection) -> str:
    """The second check set up besides the password: "passkey", "app",
    "both" or "none". With "none", a password sign-in only gets an "enrol"
    session, good for adding one and nothing else."""
    pk = conn.execute("SELECT 1 FROM auth_passkeys LIMIT 1").fetchone() is not None
    app = totp_enabled(conn)
    return "both" if pk and app else "passkey" if pk else "app" if app else "none"


# -- email and "Forgot password" -------------------------------------------------


def check_email(email: object) -> str:
    """A plain address (no display name, no control characters), or
    ``AuthRefused("bad_email")``."""
    if not isinstance(email, str):
        raise AuthRefused("bad_email")
    e = email.strip()
    if len(e) > PLAIN_ADDRESS_MAX or not PLAIN_ADDRESS.fullmatch(e):
        raise AuthRefused("bad_email")
    return e


def set_email(conn: sqlite3.Connection, email: object) -> None:
    """Set the address for reset links; an empty string removes it."""
    value = None if email in ("", None) else check_email(email)
    conn.execute(
        "UPDATE auth_account SET email = ?, changed_at = ? WHERE id = 1", (value, utcnow())
    )


def account_email(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT email FROM auth_account WHERE id = 1").fetchone()
    return row["email"] if row else None


def email_matches(conn: sqlite3.Connection, email: object) -> bool:
    stored = account_email(conn)
    if not stored or not isinstance(email, str):
        return False
    return hmac.compare_digest(stored.casefold().encode(), email.strip().casefold().encode())


def reset_new(conn: sqlite3.Connection) -> str | None:
    """A new reset link token (kept only as a hash), or None when enough
    links are already waiting."""
    now = _now()
    live = conn.execute(
        "SELECT COUNT(*) FROM auth_reset_tokens WHERE used_at IS NULL AND expires_at > ?",
        (_iso(now),),
    ).fetchone()[0]
    if live >= RESET_LIVE_MAX:
        return None
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO auth_reset_tokens(id, created_at, expires_at) VALUES (?, ?, ?)",
        (sha(token), _iso(now), _iso(now + RESET_TTL)),
    )
    return token


def reset_use(conn: sqlite3.Connection, token: object, new_password: object) -> None:
    """Use a reset link: set the new password, end every session and every
    other link, clear failed attempts. Only the password changes: passkeys
    and the authenticator app stay, so they are still needed to sign in."""
    if not isinstance(token, str) or not 16 <= len(token) <= 128:
        raise AuthRefused("reset_link_expired")
    row = conn.execute("SELECT * FROM auth_reset_tokens WHERE id = ?", (sha(token),)).fetchone()
    if row is None or row["used_at"] is not None or _now() >= _parse(row["expires_at"]):
        raise AuthRefused("reset_link_expired")
    set_password(conn, new_password)
    conn.execute("UPDATE auth_reset_tokens SET used_at = ? WHERE id = ?", (utcnow(), row["id"]))
    conn.execute("DELETE FROM auth_reset_tokens WHERE id != ?", (row["id"],))
    conn.execute("DELETE FROM auth_sessions")
    conn.execute("DELETE FROM auth_challenges")
    clear_failures(conn)


def summary(conn: sqlite3.Connection) -> dict[str, object]:
    """Counts only, for ``siftar auth status``."""
    return {
        "account": has_account(conn),
        "two_factor": totp_enabled(conn),
        "recovery_codes_left": recovery_codes_left(conn),
        "passkeys": conn.execute("SELECT COUNT(*) FROM auth_passkeys").fetchone()[0],
        "sessions": conn.execute(
            "SELECT COUNT(*) FROM auth_sessions WHERE level = 'full'"
        ).fetchone()[0],
    }


@functools.cache
def _dummy_hash() -> str:
    """A real scrypt hash of a random password, so a check without an account
    takes as long as one with an account. Made on first use, not at import."""
    return passwords.hash_password(secrets.token_urlsafe(16))
