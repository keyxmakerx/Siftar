"""API routes for model updates: check now, switch (dry run first), keep current.

Undoing a switch goes through ``POST /api/jobs/{id}/undo`` like every other job.
Refusals come back as 409 with a code from ``models.switch.Refusal``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import Config
from ..models import switch as msw


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SwitchBody(_Body):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")
    version: str = Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,31}$")
    live: bool = False


class OffBody(_Body):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")
    live: bool = False


class CatalogueBody(_Body):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")


class KeepBody(SwitchBody):
    undo: bool = False


def refused(exc: msw.SwitchRefused) -> JSONResponse:
    return JSONResponse({"error": exc.why.value}, status_code=409)


def undo(conn: Any, cfg: Config, job_id: int, *, live: bool) -> JSONResponse:
    try:
        out = msw.undo_switch(conn, cfg, job_id, live=live, actor="api")
    except msw.SwitchRefused as exc:
        return refused(exc)
    return JSONResponse(
        {**out, "mode": "live" if live else "dry_run"}, status_code=201 if live else 200
    )


def routes(cfg: Config, endpoint: Callable[[Callable[..., Any]], Any]) -> list[Route]:
    def post_check(conn, request, body):  # noqa: ANN001, ANN202
        try:
            at = msw.ask_for_check(conn, cfg, actor="api")
        except OSError:
            # The request folder isn't mounted writable for the web service.
            return JSONResponse({"error": "fetcher_unreachable"}, status_code=503)
        return JSONResponse({"requested_at": at}, status_code=202)

    def post_switch(conn, request, body):  # noqa: ANN001, ANN202
        sb = SwitchBody.model_validate(body)
        try:
            if not sb.live:
                jid, p = msw.plan_switch(conn, cfg, sb.name, sb.version, actor="api")
                return JSONResponse({"job": jid, "mode": "dry_run", "preview": p}, status_code=201)
            jid = msw.switch(conn, cfg, sb.name, sb.version, actor="api")
        except msw.SwitchRefused as exc:
            return refused(exc)
        return JSONResponse({"job": jid, "mode": "live"}, status_code=201)

    def post_switch_off(conn, request, body):  # noqa: ANN001, ANN202
        ob = OffBody.model_validate(body)
        try:
            out = msw.switch_off(conn, cfg, ob.name, live=ob.live, actor="api")
        except msw.SwitchRefused as exc:
            return refused(exc)
        return JSONResponse(out, status_code=201)

    def post_delete(conn, request, body):  # noqa: ANN001, ANN202
        from ..models.delete import delete

        sb = SwitchBody.model_validate(body)
        try:
            out = delete(conn, cfg, sb.name, sb.version, live=sb.live, actor="api")
        except msw.SwitchRefused as exc:
            return refused(exc)
        except OSError:
            return JSONResponse({"error": "fetcher_unreachable"}, status_code=503)
        return JSONResponse(out, status_code=201)

    def post_keep(conn, request, body):  # noqa: ANN001, ANN202
        kb = KeepBody.model_validate(body)
        if kb.live:
            return JSONResponse({"error": "invalid"}, status_code=422)
        try:
            return JSONResponse(
                msw.keep_current(conn, cfg, kb.name, kb.version, undo=kb.undo, actor="api")
            )
        except msw.SwitchRefused as exc:
            return refused(exc)

    def post_catalogue(conn, request, body):  # noqa: ANN001, ANN202
        cb = CatalogueBody.model_validate(body)
        from ..models import catalogue
        from ..models.delete import waiting

        if any(name == cb.name for name, _ in waiting(cfg.models.dir)):
            return JSONResponse({"error": "model_deleting"}, status_code=409)
        try:
            catalogue.request_add(cfg.models.dir, cb.name)
        except catalogue.NotInCatalogue:
            return JSONResponse({"error": "not_in_catalogue"}, status_code=404)
        except OSError:
            return JSONResponse({"error": "fetcher_unreachable"}, status_code=503)
        msw.audit_add(conn, "api")
        return JSONResponse({"requested": cb.name}, status_code=202)

    def post_catalogue_cancel(conn, request, body):  # noqa: ANN001, ANN202
        cb = CatalogueBody.model_validate(body)
        from ..models import catalogue

        try:
            catalogue.request_cancel(cfg.models.dir, cb.name)
        except catalogue.NotInCatalogue:
            return JSONResponse({"error": "not_in_catalogue"}, status_code=404)
        except OSError:
            return JSONResponse({"error": "fetcher_unreachable"}, status_code=503)
        msw.audit_add(conn, "api", cancel=True)
        return JSONResponse({"cancelled": cb.name}, status_code=202)

    return [
        Route("/api/models/catalogue", endpoint(post_catalogue), methods=["POST"]),
        Route("/api/models/catalogue/cancel", endpoint(post_catalogue_cancel), methods=["POST"]),
        Route("/api/models/check", endpoint(post_check), methods=["POST"]),
        Route("/api/models/switch", endpoint(post_switch), methods=["POST"]),
        Route("/api/models/switch-off", endpoint(post_switch_off), methods=["POST"]),
        Route("/api/models/delete", endpoint(post_delete), methods=["POST"]),
        Route("/api/models/keep", endpoint(post_keep), methods=["POST"]),
    ]
