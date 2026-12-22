"""API routes for the leave-alone list (see leave/).

Adding and taking off are settings: the worker reads the list from Immich
between jobs, and every job that writes reads it again first. An album or a
person goes in by its Immich address and comes back as its id; a tag goes in
and comes back by name. None of them is logged or audited. Refusals are 409
with a code from ``leave.store.Refused``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import Config
from ..leave import store


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddBody(_Body):
    instance: str = Field(min_length=1, max_length=64)
    kind: store.Kind
    target: str = Field(min_length=1, max_length=2000)


class ServerBody(_Body):
    instance: str = Field(min_length=1, max_length=64)


def routes(cfg: Config, endpoint: Callable, servers: Callable[[Any], Config]) -> list[Route]:
    def known(conn: Any, name: str) -> str:
        if name not in {i.name for i in servers(conn).instances}:
            raise KeyError("instance")
        return name

    def get_list(conn, request, body):  # noqa: ANN001, ANN202
        name = known(conn, request.query_params.get("instance", ""))
        return JSONResponse(store.view(conn, name))

    def post_add(conn, request, body):  # noqa: ANN001, ANN202
        b = AddBody.model_validate(body)
        name = known(conn, b.instance)
        try:
            store.add(conn, name, b.kind, b.target, cfg.siftar.parent_tag)
        except store.LeaveRefused as exc:
            return JSONResponse({"error": exc.reason.value}, status_code=409)
        return JSONResponse(store.view(conn, name), status_code=201)

    def post_remove(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(store.view(conn, store.remove(conn, int(request.path_params["id"]))))

    def post_read(conn, request, body):  # noqa: ANN001, ANN202
        name = known(conn, ServerBody.model_validate(body).instance)
        store.read_again(conn, name)
        return JSONResponse(store.view(conn, name))

    return [
        Route("/api/leave-alone", endpoint(get_list), methods=["GET"]),
        Route("/api/leave-alone", endpoint(post_add), methods=["POST"]),
        Route("/api/leave-alone/read", endpoint(post_read), methods=["POST"]),
        Route("/api/leave-alone/{id:int}/remove", endpoint(post_remove), methods=["POST"]),
    ]
