"""API routes for the Photos page (see photos/).

These say which item has which tag, and ``GET /api/photos/pictures/{id}`` returns
a picture, under the same rules as the accuracy check's (check_routes.py): a
full session, the child-safety check on every request, and a RAM disk the
worker filled. This service still has no Immich key and no way to reach
Immich. Nothing about an item is logged or audited, and AI apps have no way
to any of it (api/mcp.py doesn't know this module).

Refusals are 409 with a code from ``PhotosRefused``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..config import Config
from ..photos import pics, view

AssetId = Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance: str = Field(min_length=1, max_length=64)


class ListBody(_Body):
    """A POST, so that no tag's name ends up in a proxy's log of addresses."""

    tag: str | None = Field(None, min_length=1, max_length=500)
    kind: Literal["image", "video"] | None = None
    sort: Literal["unsure", "new"] = "unsure"
    page: int = Field(0, ge=0, le=1_000_000)


class AskBody(_Body):
    items: list[AssetId] = Field(min_length=1, max_length=pics.MAX_ASK)
    size: Literal["tile", "large"] = "tile"


class RetryBody(_Body):
    """One of ``items`` or ``code``; neither means all of them."""

    items: list[AssetId] | None = Field(None, min_length=1, max_length=view.PAGE)
    code: str | None = Field(None, pattern=r"^[a-z0-9_]{1,40}$")


def routes(
    cfg: Config,
    endpoint: Callable[[Callable[..., Any]], Any],
    servers: Callable[[Any], Config] | None = None,
) -> list[Route]:
    shelf = view.Shelf()

    def eff(conn: Any, name: str) -> Config:
        c = servers(conn) if servers is not None else cfg
        c.instance(name)  # KeyError -> 404
        return c

    def _number(text: str | None) -> int:
        return int(text) if text and text.isdecimal() and len(text) < 10 else 0

    def acting(fn: Callable[..., Any]) -> Any:
        def run(conn, request, body):  # noqa: ANN001, ANN202
            try:
                return fn(conn, request, body)
            except view.PhotosRefused as exc:
                return JSONResponse({"error": exc.code}, status_code=409)

        return endpoint(run)

    def post_list(conn, request, body):  # noqa: ANN001, ANN202
        lb = ListBody.model_validate(body)
        c = eff(conn, lb.instance)
        return JSONResponse(
            view.listing(
                conn, c, shelf, lb.instance, tag=lb.tag, kind=lb.kind, sort=lb.sort, page=lb.page
            )
        )

    def post_ask(conn, request, body):  # noqa: ANN001, ANN202
        ab = AskBody.model_validate(body)
        c = eff(conn, ab.instance)
        return JSONResponse(
            {"pictures": pics.ask(conn, c, ab.instance, ab.items, pics.Size(ab.size))}
        )

    def get_states(conn, request, body):  # noqa: ANN001, ANN202
        ids = [_number(x) for x in (request.query_params.get("ids") or "").split(",")]
        got = pics.states(conn, ids[: pics.MAX_ASK])
        return JSONResponse({"pictures": {str(k): v for k, v in got.items()}})

    def get_picture(conn, request, body):  # noqa: ANN001, ANN202
        return Response(
            pics.picture(conn, cfg, _number(request.path_params["id"])),
            media_type="image/jpeg",
            headers={
                "cross-origin-resource-policy": "same-origin",
                "content-disposition": "inline",
            },
        )

    def get_failed(conn, request, body):  # noqa: ANN001, ANN202
        q = request.query_params
        name = q.get("instance") or ""
        return JSONResponse(
            view.failures(
                conn, eff(conn, name), name, code=q.get("code"), page=_number(q.get("page"))
            )
        )

    def post_retry(conn, request, body):  # noqa: ANN001, ANN202
        rb = RetryBody.model_validate(body)
        c = eff(conn, rb.instance)
        return JSONResponse(
            view.retry(conn, c, rb.instance, asset_ids=rb.items, code=rb.code), status_code=201
        )

    return [
        Route("/api/photos/list", acting(post_list), methods=["POST"]),
        Route("/api/photos/pictures", acting(post_ask), methods=["POST"]),
        Route("/api/photos/pictures", acting(get_states)),
        Route("/api/photos/pictures/{id}", acting(get_picture)),
        Route("/api/photos/failed", acting(get_failed)),
        Route("/api/photos/failed/retry", acting(post_retry), methods=["POST"]),
    ]
