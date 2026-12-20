"""Sign-in routes: first-run setup, sign-in (password, two-factor code or
recovery code, passkey), sign-out, and adding two-factor or a passkey.

Everything under ``/api/auth`` that doesn't need a session is here. Routes
that need one are wrapped with the app's ``endpoint`` like every other API
route. Refusals come back with a fixed code, never with the server's text.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..auth import store, totp
from ..auth import webauthn as wa
from ..auth.store import AuthRefused
from ..config import Config
from ..db import tx, utcnow

COOKIE = "siftar_session"
COOKIE_MAX_AGE = int(store.SESSION_MAX.total_seconds())


def _err(code: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def origin_of(request: Request) -> str | None:
    """The page's address, from the browser's Origin header."""
    o = request.headers.get("origin")
    return o if o and o != "null" else None


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    secure = (origin_of(request) or "").startswith("https://") or request.url.scheme == "https"
    response.set_cookie(
        COOKIE,
        token,
        max_age=COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="strict",
        secure=secure,
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")


def _signed_in(
    request: Request, conn: Any, level: str, extra: dict[str, Any] | None = None
) -> JSONResponse:
    token = store.new_session(conn, level)
    body: dict[str, Any] = {"signed_in": level == "full", **(extra or {})}
    if level == "totp":
        body["step"] = "totp"
    resp = JSONResponse(body)
    set_session_cookie(resp, request, token)
    return resp


def _audit(conn: Any, action: str) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
        (utcnow(), action),
    )


def _need_origin(request: Request) -> str:
    o = origin_of(request)
    if o is None:
        raise AuthRefused("no_origin")
    return o


def routes(
    cfg: Config,
    public: Callable[[Callable[..., Any]], Any],
    endpoint: Callable[[Callable[..., Any]], Any],
) -> list[Route]:
    def current(conn: Any, request: Request) -> store.Session | None:
        return store.session(conn, request.cookies.get(COOKIE), touch=False)

    def refused(exc: AuthRefused, status: int = 400) -> JSONResponse:
        return _err(exc.code, status)

    # -- no session needed -----------------------------------------------------

    def get_state(conn, request, body):  # noqa: ANN001, ANN202
        with tx(conn):
            store.prune(conn)
        s = current(conn, request)
        o = origin_of(request) or f"{request.url.scheme}://{request.headers.get('host', '')}"
        out: dict[str, Any] = {
            "setup": not store.has_account(conn),
            "signed_in": bool(s and s.level == "full"),
            "step": "totp" if s and s.level == "totp" else None,
            "passkeys_possible": wa.passkeys_possible(o),
        }
        if out["signed_in"]:
            acct = store.account(conn)
            out["username"] = acct["username"] if acct else None
        return JSONResponse(out)

    def post_setup(conn, request, body):  # noqa: ANN001, ANN202
        try:
            store.create_account(conn, body.get("username"), body.get("password"))
        except AuthRefused as exc:
            return refused(exc, 409 if exc.code == "already_set_up" else 422)
        with tx(conn):
            _audit(conn, "auth.setup")
            resp = _signed_in(request, conn, "full")
        resp.status_code = 201
        return resp

    def post_login(conn, request, body):  # noqa: ANN001, ANN202
        if store.locked_out(conn):
            return _err("too_many_attempts", 429)
        if not store.has_account(conn):
            return _err("setup_needed", 409)
        if not store.check_password(conn, body.get("password"), body.get("username")):
            store.record_failure(conn)
            with tx(conn):
                _audit(conn, "auth.login_failed")
            return _err("wrong_sign_in", 401)
        with tx(conn):
            if store.totp_enabled(conn):
                return _signed_in(request, conn, "totp")
            store.clear_failures(conn)
            _audit(conn, "auth.login")
            return _signed_in(request, conn, "full")

    def post_login_totp(conn, request, body):  # noqa: ANN001, ANN202
        if store.locked_out(conn):
            return _err("too_many_attempts", 429)
        s = current(conn, request)
        if s is None or s.level != "totp":
            return _err("start_again", 401)
        code = body.get("code")
        with tx(conn):
            ok = store.totp_check(conn, code)
            used_recovery = False
            if not ok:
                used_recovery = ok = store.recovery_code_use(conn, code)
        if not ok:
            store.record_failure(conn)
            with tx(conn):
                _audit(conn, "auth.login_failed")
            return _err("wrong_code", 401)
        with tx(conn):
            store.end_session(conn, s.id)
            store.clear_failures(conn)
            _audit(conn, "auth.login_recovery_code" if used_recovery else "auth.login")
            extra = (
                {"recovery_codes_left": store.recovery_codes_left(conn)} if used_recovery else None
            )
            return _signed_in(request, conn, "full", extra)

    def post_passkey_login_begin(conn, request, body):  # noqa: ANN001, ANN202
        if store.locked_out(conn):
            return _err("too_many_attempts", 429)
        try:
            origin = _need_origin(request)
            rp_id = wa.rp_id_for(origin)
        except (AuthRefused, wa.PasskeyRefused) as exc:
            return _err(exc.code, 400)
        with tx(conn):
            cid, challenge = store.challenge_new(conn, "login")
        return JSONResponse(
            {
                "challenge_id": cid,
                "publicKey": {
                    "challenge": wa.b64url(challenge),
                    "rpId": rp_id,
                    "userVerification": "required",
                    "timeout": 120000,
                    "allowCredentials": [],
                },
            }
        )

    def post_passkey_login_finish(conn, request, body):  # noqa: ANN001, ANN202
        if store.locked_out(conn):
            return _err("too_many_attempts", 429)
        try:
            origin = _need_origin(request)
            with tx(conn):
                challenge = store.challenge_take(conn, body.get("challenge_id"), "login")
            cred_id = wa.b64url_decode(body.get("id"))
            row = store.passkey_by_cred(conn, cred_id)
            if row is None:
                raise wa.PasskeyRefused("unknown_passkey")
            count = wa.verify_assertion(
                challenge=challenge,
                origin=origin,
                client_data=wa.b64url_decode(body.get("clientDataJSON")),
                authenticator_data=wa.b64url_decode(body.get("authenticatorData")),
                signature=wa.b64url_decode(body.get("signature")),
                public_key=bytes(row["public_key"]),
                alg=int(row["alg"]),
                stored_count=int(row["sign_count"]),
            )
        except AuthRefused as exc:
            return _err(exc.code, 400)
        except wa.PasskeyRefused as exc:
            store.record_failure(conn)
            with tx(conn):
                _audit(conn, "auth.login_failed")
            return _err(exc.code, 401)
        with tx(conn):
            store.passkey_used(conn, int(row["id"]), count)
            old = current(conn, request)
            if old is not None:
                store.end_session(conn, old.id)
            store.clear_failures(conn)
            _audit(conn, "auth.login_passkey")
            return _signed_in(request, conn, "full")

    def post_logout(conn, request, body):  # noqa: ANN001, ANN202
        s = current(conn, request)
        with tx(conn):
            if s is not None:
                store.end_session(conn, s.id)
                _audit(conn, "auth.logout")
        resp = JSONResponse({"signed_in": False})
        clear_session_cookie(resp)
        return resp

    # -- adding two-factor or a passkey (signed in) ------------------------------

    def recheck(conn: Any, request: Request, body: dict[str, Any]) -> JSONResponse | None:
        """Adding a sign-in method needs the password, unless the sign-in is
        under ten minutes old (as right after first-run setup)."""
        s = current(conn, request)
        if s is not None and s.fresh and "password" not in body:
            return None
        if "password" not in body:
            return _err("password_needed", 401)
        if store.locked_out(conn):
            return _err("too_many_attempts", 429)
        if not store.check_password(conn, body.get("password")):
            store.record_failure(conn)
            return _err("wrong_password", 401)
        return None

    def post_totp_begin(conn, request, body):  # noqa: ANN001, ANN202
        if (no := recheck(conn, request, body)) is not None:
            return no
        acct = store.account(conn)
        try:
            with tx(conn):
                secret = store.totp_begin(conn)
        except AuthRefused as exc:
            return refused(exc, 409)
        link = totp.uri(secret, acct["username"] if acct else "owner")
        return JSONResponse({"secret": secret, "uri": link, "qr": totp.qr_rows(link)})

    def post_totp_enable(conn, request, body):  # noqa: ANN001, ANN202
        try:
            with tx(conn):
                codes = store.totp_enable(conn, body.get("code"))
                _audit(conn, "auth.totp_on")
        except AuthRefused as exc:
            return refused(exc, 400)
        return JSONResponse({"two_factor": True, "recovery_codes": codes})

    def post_passkey_register_begin(conn, request, body):  # noqa: ANN001, ANN202
        if (no := recheck(conn, request, body)) is not None:
            return no
        try:
            origin = _need_origin(request)
            rp_id = wa.rp_id_for(origin)
        except (AuthRefused, wa.PasskeyRefused) as exc:
            return _err(exc.code, 400)
        acct = store.account(conn)
        if acct is None:
            return _err("setup_needed", 409)
        with tx(conn):
            cid, challenge = store.challenge_new(conn, "register", request.state.session_id)
        return JSONResponse(
            {
                "challenge_id": cid,
                "publicKey": {
                    "challenge": wa.b64url(challenge),
                    "rp": {"id": rp_id, "name": "Siftar"},
                    "user": {
                        "id": wa.b64url(bytes(acct["user_handle"])),
                        "name": acct["username"],
                        "displayName": acct["username"],
                    },
                    "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in wa.ALGORITHMS],
                    "authenticatorSelection": {
                        "residentKey": "required",
                        "requireResidentKey": True,
                        "userVerification": "required",
                    },
                    "attestation": "none",
                    "timeout": 120000,
                    "excludeCredentials": [
                        {"type": "public-key", "id": wa.b64url(c)} for c in store.passkey_ids(conn)
                    ],
                },
            }
        )

    def post_passkey_register_finish(conn, request, body):  # noqa: ANN001, ANN202
        try:
            origin = _need_origin(request)
            store.check_passkey_name(body.get("name"))
            with tx(conn):
                challenge = store.challenge_take(
                    conn, body.get("challenge_id"), "register", request.state.session_id
                )
            alg = body.get("publicKeyAlgorithm")
            if not isinstance(alg, int):
                raise wa.PasskeyRefused("unsupported_key")
            new = wa.verify_registration(
                challenge=challenge,
                origin=origin,
                credential_id=wa.b64url_decode(body.get("id")),
                client_data=wa.b64url_decode(body.get("clientDataJSON")),
                authenticator_data=wa.b64url_decode(body.get("authenticatorData")),
                public_key=wa.b64url_decode(body.get("publicKey")),
                alg=alg,
            )
            with tx(conn):
                pid = store.passkey_add(
                    conn,
                    name=body.get("name"),
                    cred_id=new.credential_id,
                    public_key=new.public_key,
                    alg=new.alg,
                    sign_count=new.sign_count,
                )
                _audit(conn, "auth.passkey_added")
        except (AuthRefused, wa.PasskeyRefused) as exc:
            return _err(exc.code, 400)
        return JSONResponse({"id": pid}, status_code=201)

    return [
        Route("/api/auth/state", public(get_state)),
        Route("/api/auth/setup", public(post_setup), methods=["POST"]),
        Route("/api/auth/login", public(post_login), methods=["POST"]),
        Route("/api/auth/login/totp", public(post_login_totp), methods=["POST"]),
        Route("/api/auth/passkey/login/begin", public(post_passkey_login_begin), methods=["POST"]),
        Route(
            "/api/auth/passkey/login/finish", public(post_passkey_login_finish), methods=["POST"]
        ),
        Route("/api/auth/logout", public(post_logout), methods=["POST"]),
        Route("/api/auth/totp/begin", endpoint(post_totp_begin), methods=["POST"]),
        Route("/api/auth/totp/enable", endpoint(post_totp_enable), methods=["POST"]),
        Route(
            "/api/auth/passkey/register/begin",
            endpoint(post_passkey_register_begin),
            methods=["POST"],
        ),
        Route(
            "/api/auth/passkey/register/finish",
            endpoint(post_passkey_register_finish),
            methods=["POST"],
        ),
    ]
