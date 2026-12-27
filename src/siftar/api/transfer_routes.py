"""API routes for the albums New transfer offers (see transfer/albums.py).

The worker reads them from Immich when asked. The transfer itself is an ordinary
job (``POST /api/jobs``), dry run first.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import Config
from ..transfer import albums


class AskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance: str = Field(min_length=1, max_length=64)


def routes(cfg: Config, endpoint: Callable, servers: Callable[[Any], Config]) -> list[Route]:
    def known(conn: Any, name: str) -> str:
        servers(conn).instance(name)  # KeyError -> 404
        return name

    def get_albums(conn, request, body):  # noqa: ANN001, ANN202
        name = known(conn, request.query_params.get("instance", ""))
        return JSONResponse(albums.view(conn, name))

    def post_albums(conn, request, body):  # noqa: ANN001, ANN202
        name = known(conn, AskBody.model_validate(body).instance)
        albums.ask(conn, name)
        return JSONResponse(albums.view(conn, name), status_code=202)

    return [
        Route("/api/transfers/albums", endpoint(get_albums)),
        Route("/api/transfers/albums", endpoint(post_albums), methods=["POST"]),
    ]
