"""API routes for duplicate videos Immich misses (see dupvideo/).

``GET /api/dup-videos`` gives the last search of a server and its groups:
item ids, lengths, sizes and dimensions, never a picture or a name. A search
has two steps: ``POST /api/dup-videos`` reads Immich's list, ``.../read`` then
reads and compares the videos. The answers about a group change nothing in
Immich; the duplicates rule goes by them (rules/job.py). Refusals are 409 with
a code from ``dupvideo.store.DupRefused``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import Config
from ..dupvideo import store


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerBody(_Body):
    instance: str = Field(min_length=1, max_length=64)


class ApartBody(_Body):
    only: str | None = Field(None, min_length=1, max_length=64)


def routes(cfg: Config, endpoint: Callable, servers: Callable[[Any], Config]) -> list[Route]:
    def route(path: str, fn: Callable[..., Any], method: str = "POST") -> Route:
        def run(conn, request, body):  # noqa: ANN001, ANN202
            try:
                return fn(conn, request, body)
            except store.DupRefused as exc:
                return JSONResponse({"error": exc.code}, status_code=409)

        return Route(path, endpoint(run), methods=[method])

    def known(conn: Any, name: str) -> str:
        servers(conn).instance(name)  # KeyError -> 404
        return name

    def named(conn: Any, body: Any) -> str:
        return known(conn, ServerBody.model_validate(body).instance)

    def shown(conn: Any, name: str) -> JSONResponse:
        return JSONResponse(store.view(conn, servers(conn), name))

    def get_all(conn, request, body):  # noqa: ANN001, ANN202
        return shown(conn, known(conn, request.query_params.get("instance", "")))

    def begin(step: str) -> Callable[..., Any]:
        def post(conn, request, body):  # noqa: ANN001, ANN202
            job = store.start(conn, servers(conn), named(conn, body), step)
            return JSONResponse({"job": job}, status_code=201)

        return post

    def post_same(conn, request, body):  # noqa: ANN001, ANN202
        return shown(conn, store.say_same(conn, servers(conn), int(request.path_params["id"])))

    def post_apart(conn, request, body):  # noqa: ANN001, ANN202
        only = ApartBody.model_validate(body).only
        gid = int(request.path_params["id"])
        return shown(conn, store.say_apart(conn, servers(conn), gid, only))

    def post_back(conn, request, body):  # noqa: ANN001, ANN202
        return shown(conn, store.take_back(conn, int(request.path_params["id"])))

    def post_forget(conn, request, body):  # noqa: ANN001, ANN202
        name = named(conn, body)
        store.forget(conn, name)
        return shown(conn, name)

    def post_forget_apart(conn, request, body):  # noqa: ANN001, ANN202
        name = named(conn, body)
        store.forget_apart(conn, name)
        return shown(conn, name)

    return [
        route("/api/dup-videos", get_all, "GET"),
        route("/api/dup-videos", begin(store.LIST)),
        route("/api/dup-videos/read", begin(store.READ)),
        route("/api/dup-videos/forget", post_forget),
        route("/api/dup-videos/forget-apart", post_forget_apart),
        route("/api/dup-videos/{id:int}/same", post_same),
        route("/api/dup-videos/{id:int}/apart", post_apart),
        route("/api/dup-videos/{id:int}/back", post_back),
    ]
