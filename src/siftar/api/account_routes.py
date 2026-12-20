"""API routes for managing the signed-in account from Settings > Security.

First-run setup, signing in and enrolment (turning two-factor on, adding a
passkey) live in ``auth_routes``. These routes change the account afterwards:

* ``GET  /api/auth/security``: dates, on/off and counts. Never a secret.
* ``POST /api/auth/password``: current + new password. Signs out every other
  session.
* ``POST /api/auth/totp/disable``: password + a current code or a recovery code.
* ``POST /api/auth/recovery-codes``: password + code. Returns new codes, once.
* ``POST /api/auth/passkey/{id}/rename``: a new name.
* ``POST /api/auth/passkey/{id}/delete``: password.

The account always keeps a passkey or an authenticator app (or both): removing
the last one is refused with ``409 last_factor``.
* ``POST /api/auth/sessions/revoke``: password. Signs out every other session.

Every route sits behind ``endpoint()``, so it needs a full session. Every
change asks for the password again, even in a fresh session. A wrong password
or code counts towards the same lockout as signing in. No answer is cached. Every change writes an
audit row with a fixed action code; nothing typed is ever logged or stored as
is (passwords as scrypt hashes, recovery codes as SHA-256 hashes).
"""

from __future__ import annotations

import enum
import sqlite3
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import safelog
from ..auth import store
from ..config import Config
from ..db import tx, utcnow
from . import auth_routes

ACCOUNT_CHANGED = safelog.Event("auth.account_changed")


class What(enum.StrEnum):
    PASSWORD = "password"  # noqa: S105 (a log code, not a password)
    TOTP_OFF = "totp_off"
    RECOVERY_CODES = "recovery_codes"
    PASSKEY_REMOVED = "passkey_removed"
    SESSIONS_REVOKED = "sessions_revoked"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class PasswordBody(_Body):
    current: str = Field(max_length=1024)
    new: str = Field(max_length=1024)


class ConfirmBody(_Body):
    password: str = Field(max_length=1024)


class ConfirmCodeBody(ConfirmBody):
    code: str | None = Field(default=None, max_length=32)


class RenameBody(_Body):
    name: str = Field(max_length=256)


def _err(code: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def _audit(conn: sqlite3.Connection, action: str) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
        (utcnow(), action),
    )


def _session_id(request: Request) -> str:
    sid = getattr(request.state, "session_id", None)
    if not isinstance(sid, str) or not sid:
        # endpoint() always sets it; without one there is nothing to keep.
        raise PermissionError
    return sid


class _Refused(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _check_password(conn: sqlite3.Connection, password: str) -> None:
    """The shared re-check: lockout first, and a wrong password counts."""
    store.require_password(conn, password)


def _check_code(conn: sqlite3.Connection, code: str | None) -> None:
    """A current authenticator code, or an unused recovery code (used up here).

    Call inside the transaction that makes the change, so a recovery code is
    spent only if the change happens.
    """
    c = (code or "").replace(" ", "")
    ok = store.totp_check(conn, c) if c.isdigit() else store.recovery_code_use(conn, c)
    if not ok:
        raise _Refused("wrong_code", 403)


def _passkey_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM auth_passkeys").fetchone()[0])


def _keep_a_factor(conn: sqlite3.Connection, *, dropping: str) -> None:
    """Every account keeps a passkey or an authenticator app (or both), so
    the last of them can't be removed. ``dropping`` is "totp" or "passkey"."""
    others = _passkey_count(conn) - (1 if dropping == "passkey" else 0)
    app = store.totp_enabled(conn) and dropping != "totp"
    if others <= 0 and not app:
        raise _Refused("last_factor", 409)


def security(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    acct = store.account(conn)
    if acct is None:
        raise KeyError("account")
    me = conn.execute("SELECT created_at FROM auth_sessions WHERE id = ?", (session_id,)).fetchone()
    totp_row = conn.execute("SELECT enabled, created_at FROM auth_totp WHERE id = 1").fetchone()
    on = bool(totp_row and totp_row["enabled"])
    elsewhere = store.sessions_summary(conn, session_id)
    return {
        "password_changed_at": acct["changed_at"],
        "two_factor": {"on": on, "since": totp_row["created_at"] if on else None},
        "recovery_codes_left": store.recovery_codes_left(conn) if on else 0,
        "passkeys": store.passkeys_list(conn),
        "sessions": {
            "this_since": me["created_at"] if me else None,
            "others": elsewhere["signed_in_elsewhere"],
            "others_last_seen": elsewhere["last_seen_elsewhere"],
        },
    }


def routes(cfg: Config, endpoint: Callable[[Callable[..., Any]], Any]) -> list[Route]:
    def guarded(fn: Callable[..., JSONResponse]) -> Callable[..., JSONResponse]:
        def inner(conn, request, body):  # noqa: ANN001, ANN202
            try:
                return fn(conn, request, body)
            except _Refused as exc:
                return _err(exc.code, exc.status)
            except store.AuthRefused as exc:
                return _err(exc.code, auth_routes.STATUS.get(exc.code, 422))
            except PermissionError:
                return _err("unauthorised", 401)

        def no_store(conn, request, body):  # noqa: ANN001, ANN202
            return auth_routes.no_store(inner(conn, request, body))

        return no_store

    def get_security(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(security(conn, _session_id(request)))

    def post_password(conn, request, body):  # noqa: ANN001, ANN202
        pb = PasswordBody.model_validate(body)
        sid = _session_id(request)
        _check_password(conn, pb.current)
        if pb.new == pb.current:
            raise _Refused("same_password", 422)
        with tx(conn):
            store.set_password(conn, pb.new)  # AuthRefused("weak_password") -> 422
            # Everyone else is signed out, and this browser gets a new token.
            n = store.revoke_sessions(conn, keep=sid)
            store.end_session(conn, sid)
            token = store.new_session(conn, "full")
            store.clear_failures(conn)
            _audit(conn, "auth.password_changed")
        safelog.emit(ACCOUNT_CHANGED, what=What.PASSWORD, signed_out=n)
        resp = JSONResponse({"changed": True, "signed_out": n})
        auth_routes.set_session_cookie(resp, request, token, cfg)
        return resp

    def post_totp_disable(conn, request, body):  # noqa: ANN001, ANN202
        cb = ConfirmCodeBody.model_validate(body)
        _session_id(request)
        if not store.totp_enabled(conn):
            raise _Refused("totp_off", 409)
        _keep_a_factor(conn, dropping="totp")  # before asking for anything
        _check_password(conn, cb.password)
        try:
            with tx(conn):
                _keep_a_factor(conn, dropping="totp")  # and again, atomically
                _check_code(conn, cb.code)
                store.totp_disable(conn)
                _audit(conn, "auth.totp_off")
        except _Refused as exc:
            if exc.code == "wrong_code":
                store.record_failure(conn)
            raise
        safelog.emit(ACCOUNT_CHANGED, what=What.TOTP_OFF)
        return JSONResponse({"two_factor": False})

    def post_recovery_codes(conn, request, body):  # noqa: ANN001, ANN202
        cb = ConfirmCodeBody.model_validate(body)
        _session_id(request)
        _check_password(conn, cb.password)
        if not store.totp_enabled(conn):
            raise _Refused("totp_off", 409)
        try:
            with tx(conn):
                _check_code(conn, cb.code)
                codes = store.recovery_codes_new(conn)
                _audit(conn, "auth.recovery_codes_new")
        except _Refused:
            store.record_failure(conn)
            raise
        safelog.emit(ACCOUNT_CHANGED, what=What.RECOVERY_CODES, count=len(codes))
        return JSONResponse({"codes": codes})  # no-store, like every route here

    def _passkey_id(request: Request) -> int:
        pid = request.path_params["id"]
        if not isinstance(pid, int):
            raise KeyError("id")
        return pid

    def post_passkey_rename(conn, request, body):  # noqa: ANN001, ANN202
        rb = RenameBody.model_validate(body)
        _session_id(request)
        pid = _passkey_id(request)
        with tx(conn):
            if not store.passkey_rename(conn, pid, rb.name):
                raise KeyError("passkey")
            _audit(conn, "auth.passkey_renamed")
        return JSONResponse({"id": pid, "renamed": True})

    def post_passkey_delete(conn, request, body):  # noqa: ANN001, ANN202
        cb = ConfirmBody.model_validate(body)
        _session_id(request)
        pid = _passkey_id(request)
        if conn.execute("SELECT 1 FROM auth_passkeys WHERE id = ?", (pid,)).fetchone() is None:
            raise KeyError("passkey")
        _keep_a_factor(conn, dropping="passkey")
        _check_password(conn, cb.password)
        with tx(conn):
            _keep_a_factor(conn, dropping="passkey")
            if not store.passkey_delete(conn, pid):
                raise KeyError("passkey")
            _audit(conn, "auth.passkey_removed")
        safelog.emit(ACCOUNT_CHANGED, what=What.PASSKEY_REMOVED)
        return JSONResponse({"id": pid, "removed": True})

    def post_sessions_revoke(conn, request, body):  # noqa: ANN001, ANN202
        cb = ConfirmBody.model_validate(body)
        sid = _session_id(request)
        _check_password(conn, cb.password)
        with tx(conn):
            n = store.revoke_sessions(conn, keep=sid)
            _audit(conn, "auth.sessions_revoked")
        safelog.emit(ACCOUNT_CHANGED, what=What.SESSIONS_REVOKED, signed_out=n)
        return JSONResponse({"signed_out": n})

    post = ["POST"]
    return [
        Route("/api/auth/security", endpoint(guarded(get_security))),
        Route("/api/auth/password", endpoint(guarded(post_password)), methods=post),
        Route("/api/auth/totp/disable", endpoint(guarded(post_totp_disable)), methods=post),
        Route("/api/auth/recovery-codes", endpoint(guarded(post_recovery_codes)), methods=post),
        Route(
            "/api/auth/passkey/{id:int}/rename",
            endpoint(guarded(post_passkey_rename)),
            methods=post,
        ),
        Route(
            "/api/auth/passkey/{id:int}/delete",
            endpoint(guarded(post_passkey_delete)),
            methods=post,
        ),
        Route("/api/auth/sessions/revoke", endpoint(guarded(post_sessions_revoke)), methods=post),
    ]
