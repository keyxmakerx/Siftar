"""The addresses an AI app uses to sign in to ``/mcp`` (see ai/oauth.py).

None of them exist (404) while AI access is off or ``api.public_url`` isn't
https. ``/oauth/authorize`` decides nothing: the session cookie is
SameSite=Strict, so it is missing when the browser arrives from the app's
site. It hands the request to Siftar's own page, behind the ``#`` where no
server sees it, and the page asks ``/api/ai/oauth`` with the cookie.

That page is served at ``/link`` for this. The app may have opened a small
window for it and wait for that window to come back, which
Cross-Origin-Opener-Policy would prevent, so ``POPUP`` goes without it.

Nothing here is logged: the address of ``/oauth/authorize`` holds the app's
``state``, and the token address is sent codes and tokens.
"""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, fields
from typing import Any
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from ..ai import oauth, store
from ..ai.oauth import Link, LinkRefused, TokenRefused
from ..ai.store import AiRefused
from ..config import Config

MAX_BODY = 16 * 1024
MAX_STATE = 4096
METADATA = "/.well-known/oauth-protected-resource"
PAGE = "/link"
POPUP = ("/oauth/authorize", PAGE)  # browsers look at the redirect's header too
NAMES = tuple(f.name for f in fields(Link))


def challenge(cfg: Config, *, bad: bool) -> str:
    """``WWW-Authenticate`` for a call to ``/mcp`` without a valid key or token."""
    out = []
    if bad:
        out.append('error="invalid_token"')
    if site := oauth.issuer(cfg):
        out.append(f'resource_metadata="{site}{METADATA}/mcp"')
    return " ".join(("Bearer", ", ".join(out))).strip()


def routes(cfg: Config, db: Callable[[], sqlite3.Connection], bad_tries: Any) -> list[Route]:
    """``bad_tries``: the limit all unknown clients and wrong tokens share. It
    only ever slows those down; what is right is always looked up first."""
    site = oauth.issuer(cfg)
    if site is None:
        return []

    def endpoint(fn: Callable[..., Response]) -> Callable[[Request], Any]:
        async def run(request: Request) -> Response:
            raw = b""
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > MAX_BODY:
                    return _error("invalid_request", 413)
            conn = db()
            try:
                if not store.enabled(conn):
                    return JSONResponse({"error": "not_found"}, status_code=404)
                return fn(conn, request, raw)
            finally:
                conn.close()

        return run

    def _error(code: str, status: int = 400) -> Response:
        return JSONResponse({"error": code}, status_code=status)

    def _slow() -> Response:
        return JSONResponse({"error": "slow_down"}, status_code=429, headers={"Retry-After": "60"})

    def about_mcp(conn, request, raw):  # noqa: ANN001, ANN202
        return JSONResponse(
            {
                "resource": oauth.resource(cfg),
                "authorization_servers": [site],
                "bearer_methods_supported": ["header"],
                "resource_name": "Siftar",
            }
        )

    def about_sign_in(conn, request, raw):  # noqa: ANN001, ANN202
        return JSONResponse(
            {
                "issuer": site,
                "authorization_endpoint": f"{site}/oauth/authorize",
                "token_endpoint": f"{site}/oauth/token",
                "response_types_supported": ["code"],
                "response_modes_supported": ["query"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "authorization_response_iss_parameter_supported": True,
            }
        )

    def _to_page(what: str) -> Response:
        return RedirectResponse(f"{site}{PAGE}#/link/{what}", status_code=302)

    def authorize(conn, request, raw):  # noqa: ANN001, ANN202
        given = request.query_params.multi_items()
        q = {k: v for k, v in given if k in NAMES}
        twice = len(q) != sum(k in NAMES for k, _ in given)
        ask = Link(**q)
        if twice or len(ask.state) > MAX_STATE:
            return _to_page("closed")
        try:
            oauth.check(conn, cfg, ask)
        except AiRefused:
            return _to_page("closed") if bad_tries.take(0) else _slow()
        except LinkRefused as exc:
            return RedirectResponse(oauth.back(cfg, ask, error=exc.code), status_code=302)
        packed = base64.urlsafe_b64encode(json.dumps(asdict(ask)).encode()).rstrip(b"=")
        return _to_page(packed.decode())

    def token(conn, request, raw):  # noqa: ANN001, ANN202
        kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind != "application/x-www-form-urlencoded":
            return _error("invalid_request")
        try:
            pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, max_num_fields=30)
        except ValueError:  # UnicodeDecodeError is one too
            return _error("invalid_request")
        q = dict(pairs)
        if len(q) != len(pairs):
            return _error("invalid_request")
        try:
            if "resource" in q and not oauth.is_resource(cfg, q["resource"]):
                raise TokenRefused("invalid_target")
            who = q.get("client_id", "")
            if q.get("grant_type") == "authorization_code":
                out = oauth.exchange(
                    conn,
                    client_id=who,
                    code=q.get("code", ""),
                    verifier=q.get("code_verifier", ""),
                    to=q.get("redirect_uri", ""),
                )
            elif q.get("grant_type") == "refresh_token":
                out = oauth.refresh(conn, client_id=who, token=q.get("refresh_token", ""))
            else:
                raise TokenRefused("unsupported_grant_type")
        except TokenRefused as exc:
            return _error(exc.code) if bad_tries.take(0) else _slow()
        return JSONResponse(out)

    return [
        Route(METADATA, endpoint(about_mcp)),
        Route(f"{METADATA}/mcp", endpoint(about_mcp)),
        Route("/.well-known/oauth-authorization-server", endpoint(about_sign_in)),
        Route("/oauth/authorize", endpoint(authorize)),
        Route("/oauth/token", endpoint(token), methods=["POST"]),
    ]
