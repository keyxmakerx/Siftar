"""Sign-in routes: first-run setup, sign-in (password, two-factor code or
recovery code, passkey), sign-out, and adding two-factor or a passkey.

Everything under ``/api/auth`` that doesn't need a session is here. Routes
that need one are wrapped with the app's ``endpoint`` like every other API
route. Refusals come back with a fixed code, never with the server's text.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..auth import mail, store, totp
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
    return o.lower() if o and o != "null" else None


def page_origin(cfg: Config, request: Request) -> str | None:
    """The page's address for this request, once it is checked.

    With ``api.public_url`` set (a reverse proxy in front), the browser's
    Origin must be exactly that. Without it, the Origin's host and port must
    match the Host header (the scheme is not compared: behind a proxy the app
    sees plain http). None when the request has no Origin (not a browser).
    Raises ``AuthRefused("bad_origin")`` on a mismatch.
    """
    o = origin_of(request)
    if o is None:
        return None
    if cfg.api.public_url:
        if o != cfg.api.public_url:
            raise AuthRefused("bad_origin")
        return o
    if o.split("://", 1)[-1] != request.headers.get("host", "").lower():
        raise AuthRefused("bad_origin")
    return o


def site_address(cfg: Config, request: Request) -> str:
    """Best guess at the page's address, for GETs (which carry no Origin)."""
    if cfg.api.public_url:
        return cfg.api.public_url
    try:
        o = page_origin(cfg, request)
    except AuthRefused:
        o = None
    return o or f"{request.url.scheme}://{request.headers.get('host', '')}"


def no_store(response: Response) -> Response:
    """Keep a response out of every cache (secrets, codes, sign-in state)."""
    response.headers["Cache-Control"] = "no-store"
    return response


def set_session_cookie(response: Response, request: Request, token: str, cfg: Config) -> None:
    """The one place the session cookie is written: HttpOnly, SameSite=Strict,
    Path=/, 30 days, and Secure whenever the page is on https."""
    secure = site_address(cfg, request).startswith("https://") or request.url.scheme == "https"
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
    cfg: Config, request: Request, conn: Any, level: str, extra: dict[str, Any] | None = None
) -> JSONResponse:
    """A new session, always with a new token (never an old one raised)."""
    token = store.new_session(conn, level)
    body: dict[str, Any] = {"signed_in": level == "full", **(extra or {})}
    if level == "second":
        body["step"] = "second"
        body["methods"] = store.second_methods(conn)
    elif level == "enrol":
        body["step"] = "choose"
    resp = JSONResponse(body)
    set_session_cookie(resp, request, token, cfg)
    return resp


def _audit(conn: Any, action: str) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
        (utcnow(), action),
    )


def _need_origin(cfg: Config, request: Request) -> str:
    o = page_origin(cfg, request)
    if o is None:
        raise AuthRefused("no_origin")
    return o


# HTTP status for each refusal the sign-in routes give.
STATUS = {
    "password_needed": 401,
    "wrong_password": 403,
    "too_many_attempts": 429,
    "already_set_up": 409,
    "setup_needed": 409,
    "totp_already_on": 409,
    "bad_email": 422,
    "weak_password": 422,
    "reset_link_expired": 400,
    "reset_unavailable": 409,
    "no_email": 409,
    "mail_not_set_up": 409,
}


def reset_available(cfg: Config) -> bool:
    """Reset links need mail, and an address to put in the link that doesn't
    come from the request (a forged Host would aim the link elsewhere)."""
    return cfg.mail.configured and bool(cfg.api.public_url)


def _check_passkey(
    origin: str, challenge: bytes, body: dict[str, Any], conn: Any
) -> tuple[Any, int]:
    """Check a passkey's answer. Returns its row and new counter."""
    row = store.passkey_by_cred(conn, wa.b64url_decode(body.get("id")))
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
    return row, count


def routes(
    cfg: Config,
    public: Callable[[Callable[..., Any]], Any],
    endpoint: Callable[..., Any],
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
        o = site_address(cfg, request)
        steps = {"second": "second", "enrol": "choose"}
        out: dict[str, Any] = {
            "setup": not store.has_account(conn),
            "signed_in": bool(s and s.level == "full"),
            "step": steps.get(s.level) if s else None,
            "passkeys_possible": wa.passkeys_possible(o),
            "reset_available": reset_available(cfg),
        }
        if out["step"] == "second":
            out["methods"] = store.second_methods(conn)
        if out["signed_in"] or out["step"] == "choose":
            acct = store.account(conn)
            out["username"] = acct["username"] if acct else None
            # Which second check is set up besides the password.
            out["protection"] = store.protection(conn)
        return JSONResponse(out)

    def post_setup(conn, request, body):  # noqa: ANN001, ANN202
        email = body.get("email") or None
        try:
            if email is not None:
                store.check_email(email)
            store.create_account(conn, body.get("username"), body.get("password"))
        except AuthRefused as exc:
            return refused(exc, 409 if exc.code == "already_set_up" else 422)
        with tx(conn):
            if email is not None:
                store.set_email(conn, email)
            _audit(conn, "auth.setup")
            # No passkey or app yet: good only for adding one.
            resp = _signed_in(cfg, request, conn, "enrol")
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
            if store.protection(conn) != "none":
                # A password alone is never enough: a code or the passkey next.
                return _signed_in(cfg, request, conn, "second")
            # No passkey or app yet (setup left half-done): may only add one.
            store.clear_failures(conn)
            _audit(conn, "auth.login")
            return _signed_in(cfg, request, conn, "enrol")

    def post_login_totp(conn, request, body):  # noqa: ANN001, ANN202
        if store.locked_out(conn):
            return _err("too_many_attempts", 429)
        s = current(conn, request)
        if s is None or s.level != "second":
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
            return _signed_in(cfg, request, conn, "full", extra)

    # -- the passkey as the second step, after the password ----------------------

    def post_step_passkey_begin(conn, request, body):  # noqa: ANN001, ANN202
        s = current(conn, request)
        if s is None or s.level != "second":
            return _err("start_again", 401)
        try:
            rp_id = wa.rp_id_for(_need_origin(cfg, request))
        except (AuthRefused, wa.PasskeyRefused) as exc:
            return _err(exc.code, 400)
        ids = store.passkey_ids(conn)
        if not ids:
            return _err("unknown_passkey", 400)
        with tx(conn):
            # Tied to this pending session: no other session can use it.
            cid, challenge = store.challenge_new(conn, "step", s.id)
        return JSONResponse(
            {
                "challenge_id": cid,
                "publicKey": {
                    "challenge": wa.b64url(challenge),
                    "rpId": rp_id,
                    "userVerification": "required",
                    "timeout": 120000,
                    "allowCredentials": [{"type": "public-key", "id": wa.b64url(c)} for c in ids],
                },
            }
        )

    def post_step_passkey_finish(conn, request, body):  # noqa: ANN001, ANN202
        s = current(conn, request)
        if s is None or s.level != "second":
            return _err("start_again", 401)
        try:
            origin = _need_origin(cfg, request)
            with tx(conn):
                challenge = store.challenge_take(conn, body.get("challenge_id"), "step", s.id)
            row, count = _check_passkey(origin, challenge, body, conn)
        except AuthRefused as exc:
            return _err(exc.code, 400)
        except wa.PasskeyRefused as exc:
            store.record_failure(conn)
            with tx(conn):
                _audit(conn, "auth.login_failed")
            return _err(exc.code, 401)
        with tx(conn):
            store.passkey_used(conn, int(row["id"]), count)
            store.end_session(conn, s.id)
            store.clear_failures(conn)
            _audit(conn, "auth.login")
            return _signed_in(cfg, request, conn, "full")

    # Passkey sign-in still works during a lockout: a passkey can't be
    # guessed, so a password guesser can't keep the owner out.
    def post_passkey_login_begin(conn, request, body):  # noqa: ANN001, ANN202
        try:
            origin = _need_origin(cfg, request)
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
        try:
            origin = _need_origin(cfg, request)
            with tx(conn):
                challenge = store.challenge_take(conn, body.get("challenge_id"), "login")
            row, count = _check_passkey(origin, challenge, body, conn)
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
            return _signed_in(cfg, request, conn, "full")

    # -- "Forgot password" ---------------------------------------------------------

    def post_reset_request(conn, request, body):  # noqa: ANN001, ANN202
        if not reset_available(cfg):
            return _err("reset_unavailable", 409)
        if store.locked_out(conn):
            return _err("too_many_attempts", 429)
        store.record_failure(conn)  # every request counts towards the lockout
        task = None
        with tx(conn):
            _audit(conn, "auth.reset_requested")
            if store.has_account(conn) and store.email_matches(conn, body.get("email")):
                token = store.reset_new(conn)
                to = store.account_email(conn)
                if token is not None and to:
                    _audit(conn, "auth.reset_mailed")
                    link = f"{cfg.api.public_url}/#/reset/{token}"
                    minutes = int(store.RESET_TTL.total_seconds() // 60)
                    # Sent after the answer has gone out, so how long the
                    # answer takes says nothing about the address.
                    task = BackgroundTask(mail.send_reset, cfg, to, link, minutes)
        return JSONResponse({"sent": True}, status_code=202, background=task)

    def post_reset_finish(conn, request, body):  # noqa: ANN001, ANN202
        try:
            with tx(conn):
                store.reset_use(conn, body.get("token"), body.get("password"))
                _audit(conn, "auth.reset_done")
        except AuthRefused as exc:
            return _err(exc.code, STATUS.get(exc.code, 400))
        resp = JSONResponse({"reset": True})
        clear_session_cookie(resp)
        return resp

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

    def upgrade(
        conn: Any, request: Request, body: dict[str, Any], status: int
    ) -> JSONResponse | None:
        """Right after the first passkey or app is added on an "enrol"
        session: end it and give a new, full session. None otherwise."""
        sid = request.state.session_id
        s = current(conn, request)
        if s is None or s.id != sid or s.level != "enrol":
            return None
        store.end_session(conn, s.id)
        resp = _signed_in(cfg, request, conn, "full", body)
        resp.status_code = status
        return resp

    def recheck(conn: Any, request: Request, body: dict[str, Any]) -> JSONResponse | None:
        """Adding a sign-in method always needs the password, so a stolen
        session alone can't add a code app or a passkey."""
        try:
            store.require_password(conn, body.get("password"))
        except AuthRefused as exc:
            return _err(exc.code, STATUS.get(exc.code, 400))
        return None

    # -- email address and mail (signed in) ---------------------------------------

    def post_email(conn, request, body):  # noqa: ANN001, ANN202
        if (no := recheck(conn, request, body)) is not None:
            return no
        try:
            with tx(conn):
                store.set_email(conn, body.get("email"))
                _audit(conn, "auth.email_set")
        except AuthRefused as exc:
            return _err(exc.code, STATUS.get(exc.code, 400))
        return JSONResponse({"email_set": store.account_email(conn) is not None})

    def get_mail(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(
            {
                "configured": cfg.mail.configured,
                "public_url_set": bool(cfg.api.public_url),
                "email_set": store.account_email(conn) is not None,
            }
        )

    def post_mail_test(conn, request, body):  # noqa: ANN001, ANN202
        if (no := recheck(conn, request, body)) is not None:
            return no
        if not cfg.mail.configured:
            return _err("mail_not_set_up", 409)
        to = store.account_email(conn)
        if not to:
            return _err("no_email", 409)
        with tx(conn):
            _audit(conn, "auth.mail_test")
        try:
            mail.send(cfg, to, mail.TEST_SUBJECT, mail.TEST_BODY)
        except mail.MailFailed:
            return _err("mail_failed", 502)
        return JSONResponse({"sent": True})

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
                out = {"two_factor": True, "recovery_codes": codes}
                if (up := upgrade(conn, request, out, 200)) is not None:
                    return up
        except AuthRefused as exc:
            return refused(exc, 400)
        return JSONResponse(out)

    def post_passkey_register_begin(conn, request, body):  # noqa: ANN001, ANN202
        if (no := recheck(conn, request, body)) is not None:
            return no
        try:
            origin = _need_origin(cfg, request)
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
            origin = _need_origin(cfg, request)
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
                if (up := upgrade(conn, request, {"id": pid}, 201)) is not None:
                    return up
        except (AuthRefused, wa.PasskeyRefused) as exc:
            return _err(exc.code, 400)
        return JSONResponse({"id": pid}, status_code=201)

    def ns(fn: Callable[..., Response]) -> Callable[..., Response]:
        def inner(conn: Any, request: Request, body: dict[str, Any]) -> Response:
            return no_store(fn(conn, request, body))

        return inner

    return [
        Route("/api/auth/state", public(ns(get_state))),
        Route("/api/auth/setup", public(ns(post_setup)), methods=["POST"]),
        Route("/api/auth/login", public(ns(post_login)), methods=["POST"]),
        Route("/api/auth/login/totp", public(ns(post_login_totp)), methods=["POST"]),
        Route(
            "/api/auth/login/passkey/begin", public(ns(post_step_passkey_begin)), methods=["POST"]
        ),
        Route(
            "/api/auth/login/passkey/finish",
            public(ns(post_step_passkey_finish)),
            methods=["POST"],
        ),
        Route(
            "/api/auth/passkey/login/begin", public(ns(post_passkey_login_begin)), methods=["POST"]
        ),
        Route(
            "/api/auth/passkey/login/finish",
            public(ns(post_passkey_login_finish)),
            methods=["POST"],
        ),
        Route("/api/auth/logout", public(ns(post_logout)), methods=["POST"]),
        Route("/api/auth/reset/request", public(ns(post_reset_request)), methods=["POST"]),
        Route("/api/auth/reset/finish", public(ns(post_reset_finish)), methods=["POST"]),
        Route("/api/auth/email", endpoint(ns(post_email)), methods=["POST"]),
        Route("/api/auth/mail", endpoint(ns(get_mail))),
        Route("/api/auth/mail/test", endpoint(ns(post_mail_test)), methods=["POST"]),
        Route("/api/auth/totp/begin", endpoint(ns(post_totp_begin), enrol=True), methods=["POST"]),
        Route(
            "/api/auth/totp/enable", endpoint(ns(post_totp_enable), enrol=True), methods=["POST"]
        ),
        Route(
            "/api/auth/passkey/register/begin",
            endpoint(ns(post_passkey_register_begin), enrol=True),
            methods=["POST"],
        ),
        Route(
            "/api/auth/passkey/register/finish",
            endpoint(ns(post_passkey_register_finish), enrol=True),
            methods=["POST"],
        ),
    ]
