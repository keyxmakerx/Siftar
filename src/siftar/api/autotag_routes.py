"""API routes for tag new uploads, and for rules on new uploads: switch a
server on or off, undo a day.

Switching on (and approving again after the models or mapping changed) is
refused with 409 and a code from ``autotag.Refused`` until a matching tag dry
run has finished (for rules: ``autorules.Refused``, a rules dry run and a real
run). The server's state comes with ``/api/status``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import autorules, autotag
from ..config import Config
from ..db import tx, utcnow
from ..jobs import JobKind


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SwitchBody(_Body):
    on: bool


class UndoDayBody(_Body):
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    live: bool = False


def routes(
    cfg: Config,
    endpoint: Callable[[Callable[..., Any]], Any],
    servers: Callable[[Any], Config] | None = None,
) -> list[Route]:
    def eff(conn: Any) -> Config:
        return servers(conn) if servers is not None else cfg

    def audit(conn: Any, action: str, job_id: int | None = None) -> None:
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, ?)",
            (utcnow(), action, job_id),
        )

    def instance(conn: Any, request: Any) -> tuple[Config, str]:
        c = eff(conn)
        name = request.path_params["instance"]
        c.instance(name)  # KeyError -> 404
        return c, name

    def post_switch(conn, request, body):  # noqa: ANN001, ANN202
        sb = SwitchBody.model_validate(body)
        c, name = instance(conn, request)
        if sb.on:
            try:
                autotag.switch_on(conn, c, name)
            except autotag.CannotSwitchOn as exc:
                return JSONResponse({"error": exc.reason.value}, status_code=409)
        else:
            autotag.switch_off(conn, name)
        with tx(conn):
            audit(conn, "autotag.on" if sb.on else "autotag.off")
        return JSONResponse(autotag.view(conn, c, name))

    def post_undo_day(conn, request, body):  # noqa: ANN001, ANN202
        return undo_day(conn, request, body, JobKind.TAG)

    def post_rules_switch(conn, request, body):  # noqa: ANN001, ANN202
        sb = SwitchBody.model_validate(body)
        c, name = instance(conn, request)
        if sb.on:
            try:
                autorules.switch_on(conn, c, name)
            except autorules.CannotSwitchOn as exc:
                return JSONResponse({"error": exc.reason.value}, status_code=409)
        else:
            autorules.switch_off(conn, name)
        with tx(conn):
            audit(conn, "autorules.on" if sb.on else "autorules.off")
        return JSONResponse(autorules.view(conn, c, name))

    def post_rules_undo_day(conn, request, body):  # noqa: ANN001, ANN202
        return undo_day(conn, request, body, JobKind.REORGANIZE)

    def undo_day(conn, request, body, kind):  # noqa: ANN001, ANN202
        ub = UndoDayBody.model_validate(body)
        _, name = instance(conn, request)
        batches = autotag.day_batches(conn, name, ub.day, kind)
        # Tags only: items the rules sorted since. Their albums stay.
        sorted_too = autotag.sorted_since(conn, name, batches) if kind is JobKind.TAG else 0
        try:
            jobs = autotag.undo_day(conn, name, ub.day, live=ub.live, kind=kind)
        except autotag.NothingToUndo:
            return JSONResponse({"error": "nothing_to_undo"}, status_code=409)
        except autotag.CannotSwitchOn as exc:
            return JSONResponse({"error": exc.reason.value}, status_code=409)
        with tx(conn):
            for j in jobs:
                audit(conn, "undo.live" if ub.live else "undo.dry_run", j)
        return JSONResponse(
            {
                "jobs": jobs,
                "mode": "live" if ub.live else "dry_run",
                "items_sorted_by_rules": sorted_too,
            },
            status_code=201,
        )

    return [
        Route("/api/autotag/{instance}", endpoint(post_switch), methods=["POST"]),
        Route("/api/autotag/{instance}/undo-day", endpoint(post_undo_day), methods=["POST"]),
        Route("/api/autorules/{instance}", endpoint(post_rules_switch), methods=["POST"]),
        Route(
            "/api/autorules/{instance}/undo-day", endpoint(post_rules_undo_day), methods=["POST"]
        ),
    ]
