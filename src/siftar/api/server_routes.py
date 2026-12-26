"""API routes for Immich servers set up on the web page (see server_settings.py).

An API key arrives once, in ``POST /api/servers/check``, and is sealed for the
worker before anything else happens. No answer ever holds a key, sealed or
not. Refusals come back as 409 with a fixed code the page turns into words.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import server_settings as ss
from ..config import Config, Role

Name = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CheckBody(_Body):
    # adding: a new server. Otherwise a known one: test what is saved, or with
    # a new URL and/or key (a new URL needs the key typed).
    name: str = Name
    adding: bool = False
    url: str | None = Field(None, max_length=2048)
    # SecretStr keeps the key out of reprs and validation errors.
    api_key: SecretStr | None = Field(None, min_length=8, max_length=512)


class SaveBody(_Body):
    name: str = Name
    check: int
    roles: list[Role] = Field(min_length=1, max_length=4)
    confirm_name: str | None = Field(None, max_length=64)
    # Optional: the machine-learning service's address. Left out: keep; "": remove.
    ml_url: str | None = Field(None, max_length=2048)
    # Optional: where links to it open. Left out: keep; "": the server's own address.
    open_url: str | None = Field(None, max_length=2048)


class LinkBody(_Body):
    open_url: str = Field(max_length=2048)


class AcceptBody(_Body):
    # The passed test, and the two versions and the jobs the button named.
    check: int
    old: str = Field(max_length=32)
    new: str = Field(max_length=32)
    jobs: list[int] = Field(default_factory=list, max_length=100)


class PatchesBody(_Body):
    on: StrictBool


class RemoveBody(_Body):
    confirm_name: str | None = Field(None, max_length=64)


def refused(exc: ss.Refused) -> JSONResponse:
    return JSONResponse({"error": exc.code}, status_code=409)


def routes(cfg: Config, endpoint: Callable[[Callable[..., Any]], Any]) -> list[Route]:
    def _id(request: Any, name: str) -> int:
        try:
            return int(request.path_params[name])
        except (KeyError, ValueError):
            raise KeyError(name) from None

    def get_servers(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(ss.listing(cfg, conn))

    def post_check(conn, request, body):  # noqa: ANN001, ANN202
        cb = CheckBody.model_validate(body)
        key = cb.api_key.get_secret_value().strip() if cb.api_key is not None else None
        if key is not None and (not key or any(c.isspace() for c in key)):
            return JSONResponse({"error": "invalid", "fields": ["api_key"]}, status_code=422)
        try:
            cid = ss.queue_check(cfg, conn, name=cb.name, adding=cb.adding, url=cb.url, api_key=key)
        except ss.Refused as exc:
            return refused(exc)
        return JSONResponse({"check": cid, "state": "pending"}, status_code=202)

    def get_check(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(ss.check_view(conn, _id(request, "id")))

    def post_save(conn, request, body):  # noqa: ANN001, ANN202
        sb = SaveBody.model_validate(body)
        try:
            change = ss.save(
                cfg,
                conn,
                name=sb.name,
                check_id=sb.check,
                roles=sb.roles,
                confirm_name=sb.confirm_name,
                ml_url=(sb.ml_url or "").strip() if "ml_url" in sb.model_fields_set else ss.KEEP,
                open_url=(sb.open_url or "") if "open_url" in sb.model_fields_set else ss.KEEP,
            )
        except ss.Refused as exc:
            return refused(exc)
        return JSONResponse({"change": change, "server": sb.name}, status_code=201)

    def post_link(conn, request, body):  # noqa: ANN001, ANN202
        name = request.path_params.get("name", "")
        try:
            change = ss.set_open_url(cfg, conn, name, LinkBody.model_validate(body).open_url)
        except ss.Refused as exc:
            return refused(exc)
        return JSONResponse({"change": change, "server": name})

    def post_accept(conn, request, body):  # noqa: ANN001, ANN202
        ab = AcceptBody.model_validate(body)
        name = request.path_params.get("name", "")
        try:
            change, jobs = ss.accept_version(
                cfg, conn, name=name, check_id=ab.check, old=ab.old, new=ab.new, jobs=ab.jobs
            )
        except ss.Refused as exc:
            return refused(exc)
        return JSONResponse({"change": change, "server": name, "jobs": jobs})

    def post_patches(conn, request, body):  # noqa: ANN001, ANN202
        on = PatchesBody.model_validate(body).on
        ss.set_patches(conn, on)
        return JSONResponse({"take_patches": on})

    def post_remove(conn, request, body):  # noqa: ANN001, ANN202
        rb = RemoveBody.model_validate(body)
        name = request.path_params.get("name", "")
        try:
            change = ss.remove(cfg, conn, name, confirm_name=rb.confirm_name)
        except ss.Refused as exc:
            return refused(exc)
        return JSONResponse({"change": change, "server": name})

    def post_undo(conn, request, body):  # noqa: ANN001, ANN202
        try:
            change = ss.undo(conn, _id(request, "id"))
        except ss.Refused as exc:
            return refused(exc)
        return JSONResponse({"undone": _id(request, "id"), "change": change})

    return [
        Route("/api/servers", endpoint(get_servers)),
        Route("/api/servers", endpoint(post_save), methods=["POST"]),
        Route("/api/servers/check", endpoint(post_check), methods=["POST"]),
        Route("/api/servers/checks/{id}", endpoint(get_check)),
        Route("/api/servers/patches", endpoint(post_patches), methods=["POST"]),
        Route("/api/servers/{name}/accept", endpoint(post_accept), methods=["POST"]),
        Route("/api/servers/{name}/link", endpoint(post_link), methods=["POST"]),
        Route("/api/servers/{name}/remove", endpoint(post_remove), methods=["POST"]),
        Route("/api/servers/changes/{id}/undo", endpoint(post_undo), methods=["POST"]),
    ]
