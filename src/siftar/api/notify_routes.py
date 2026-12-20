"""API routes for Settings > Notifications: see, test, switch, undo.

Nothing here returns an address, URL or token: only states, codes and counts.
Switching a channel on is refused with 409 ``test_required`` until a test of
the same destination passed in the last 15 minutes (the test is the dry run).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import Config
from ..notify import settings
from ..notify.channels import Channel


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SwitchBody(_Body):
    on: bool


def routes(cfg: Config, endpoint: Callable[[Callable[..., Any]], Any]) -> list[Route]:
    def channel(request: Any) -> Channel:
        try:
            return Channel(request.path_params["channel"])
        except ValueError:
            raise KeyError("channel") from None

    def refused(exc: settings.Refused) -> JSONResponse:
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    def get_notify(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(settings.view(conn, cfg))

    def post_test(conn, request, body):  # noqa: ANN001, ANN202
        _Body.model_validate(body)
        try:
            res = settings.test(conn, cfg, channel(request))
        except settings.Refused as exc:
            return refused(exc)
        # A failed test is a result, not an error: {"ok": false, "code": ...}.
        return JSONResponse(res)

    def post_switch(conn, request, body):  # noqa: ANN001, ANN202
        sb = SwitchBody.model_validate(body)
        try:
            change = settings.switch(conn, cfg, channel(request), sb.on)
        except settings.Refused as exc:
            return refused(exc)
        return JSONResponse({"change": change, **settings.view(conn, cfg)})

    def post_undo(conn, request, body):  # noqa: ANN001, ANN202
        _Body.model_validate(body)
        try:
            change_id = int(request.path_params["id"])
        except ValueError:
            raise KeyError("id") from None
        try:
            new_id = settings.undo(conn, cfg, change_id)
        except settings.Refused as exc:
            return refused(exc)
        return JSONResponse({"undone": change_id, "change": new_id, **settings.view(conn, cfg)})

    return [
        Route("/api/notify", endpoint(get_notify)),
        Route("/api/notify/changes/{id}/undo", endpoint(post_undo), methods=["POST"]),
        Route("/api/notify/{channel}/test", endpoint(post_test), methods=["POST"]),
        Route("/api/notify/{channel}", endpoint(post_switch), methods=["POST"]),
    ]
