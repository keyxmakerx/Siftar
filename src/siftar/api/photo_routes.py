"""API routes for the Photos page (see photos/).

These say which item has which tag, and ``GET /api/photos/pictures/{id}`` returns
a picture, under the same rules as the accuracy check's (check_routes.py): a
full session, the child-safety check on every request, and a RAM disk the
worker filled. This service still has no Immich key and no way to reach
Immich. Nothing about an item is logged or audited, and AI apps have no way
to any of it (api/mcp.py doesn't know this module).

Refusals are 409 with a code from ``PhotosRefused`` or ``FixRefused``. A
correction is previewed here and written with ``POST /api/jobs/{id}/write``,
like any other dry run.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..config import Config
from ..photos import fix, pics, view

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


TagPath = Annotated[str, Field(min_length=1, max_length=500)]


class FixItems(BaseModel):
    """The same change for some items: those named, or every one with a tag."""

    model_config = ConfigDict(extra="forbid")
    items: list[AssetId] | None = Field(None, min_length=1, max_length=fix.MAX_ITEMS)
    every: TagPath | None = None
    kind: Literal["image", "video"] | None = None
    add: list[TagPath] = Field(default_factory=list, max_length=fix.MAX_TAGS)
    remove: list[TagPath] = Field(default_factory=list, max_length=fix.MAX_TAGS)

    @model_validator(mode="after")
    def _one_of(self) -> FixItems:
        if (self.items is None) == (self.every is None):
            raise ValueError("items or every")
        return self


class FixBody(_Body):
    changes: list[FixItems] = Field(min_length=1, max_length=fix.MAX_ITEMS)


class FixUndoBody(_Body):
    id: int = Field(ge=1)
    live: bool = False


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
            except (view.PhotosRefused, fix.FixRefused) as exc:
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

    def post_fix(conn, request, body):  # noqa: ANN001, ANN202
        fb = FixBody.model_validate(body)
        c = eff(conn, fb.instance)
        changes: dict[str, tuple[set[str], set[str]]] = {}
        over = 0  # of a change for every item with a tag: what the limit leaves for later
        for x in fb.changes:
            ids = (
                x.items
                if x.items is not None
                else view.everything(
                    conn, c, shelf, fb.instance, str(x.every), x.kind, add=x.add, remove=x.remove
                )
            )
            over += max(0, len(ids) - fix.MAX_ITEMS)
            for a in ids[: fix.MAX_ITEMS]:
                on, off = changes.setdefault(a, (set(), set()))
                on.update(x.add)
                off.update(x.remove)
        got = fix.preview(conn, c, fb.instance, changes)
        return JSONResponse({**got, "later": over}, status_code=201)

    def get_fixes(conn, request, body):  # noqa: ANN001, ANN202
        q = request.query_params
        name = q.get("instance") or ""
        return JSONResponse(view.corrections(conn, eff(conn, name), name, _number(q.get("page"))))

    def post_fix_undo(conn, request, body):  # noqa: ANN001, ANN202
        ub = FixUndoBody.model_validate(body)
        eff(conn, ub.instance)
        got = fix.undo_one(conn, ub.instance, ub.id, live=ub.live)
        return JSONResponse(got, status_code=201 if ub.live else 200)

    return [
        Route("/api/photos/fixes", acting(post_fix), methods=["POST"]),
        Route("/api/photos/fixes", acting(get_fixes)),
        Route("/api/photos/fixes/undo", acting(post_fix_undo), methods=["POST"]),
        Route("/api/photos/list", acting(post_list), methods=["POST"]),
        Route("/api/photos/pictures", acting(post_ask), methods=["POST"]),
        Route("/api/photos/pictures", acting(get_states)),
        Route("/api/photos/pictures/{id}", acting(get_picture)),
        Route("/api/photos/failed", acting(get_failed)),
        Route("/api/photos/failed/retry", acting(post_retry), methods=["POST"]),
    ]
