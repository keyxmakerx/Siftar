"""API routes for the accuracy check (see check/).

``GET /api/check/items/{id}/picture`` returns a picture. Only
``/api/teach/items/{id}/picture`` (learned_routes.py) does too, under the same
rules. It needs a full session like every other route, answers only for an
unanswered item of the open round, and runs the child-safety check on every
request. The picture comes from the RAM disk the worker filled: this service
still has no Immich key and no way to reach Immich.

Tag names are the operator's own settings: returned to the signed-in page,
never logged or audited. Refusals are 409 with a code from ``CheckRefused``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..check import store
from ..config import Config
from ..db import tx, utcnow
from ..instances import ensure_row
from ..jobs import JobKind, JobMode, create_job
from ..tagging import layer as tag_layer
from ..tagging.job import tag_rules_version


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartBody(_Body):
    instance: str = Field(min_length=1, max_length=64)
    kind: Literal["quick", "tag"]
    tag: str | None = Field(None, min_length=1, max_length=255)


class Cutoff(_Body):
    model: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=200)
    at: float = Field(gt=0, lt=1)


class CutoffsBody(_Body):
    instance: str = Field(min_length=1, max_length=64)
    cutoffs: list[Cutoff] = Field(min_length=1, max_length=200)


class BackBody(_Body):
    instance: str = Field(min_length=1, max_length=64)


class AnswerBody(_Body):
    answer: Literal["yes", "no", "unsure"]


def routes(
    cfg: Config,
    endpoint: Callable[[Callable[..., Any]], Any],
    servers: Callable[[Any], Config] | None = None,
) -> list[Route]:
    def eff(conn: Any) -> Config:
        return servers(conn) if servers is not None else cfg

    def _id(request: Any) -> int:
        try:
            return int(request.path_params["id"])
        except (KeyError, ValueError):
            raise KeyError("id") from None

    def acting(fn: Callable[..., Any]) -> Any:
        def run(conn, request, body):  # noqa: ANN001, ANN202
            try:
                return fn(conn, request, body)
            except store.CheckRefused as exc:
                return JSONResponse({"error": exc.code}, status_code=409)
            except tag_layer.LayerRefused as exc:
                return JSONResponse({"error": exc.code}, status_code=409)

        return endpoint(run)

    def get_view(conn, request, body):  # noqa: ANN001, ANN202
        c = eff(conn)
        name = request.query_params.get("instance") or ""
        c.instance(name)  # KeyError -> 404
        return JSONResponse(store.view(conn, c, name))

    def post_start(conn, request, body):  # noqa: ANN001, ANN202
        sb = StartBody.model_validate(body)
        c = eff(conn)
        c.instance(sb.instance)
        with tx(conn):
            ensure_row(conn, sb.instance)
        rid, jid = store.start(conn, c, sb.instance, sb.kind, sb.tag)
        return JSONResponse({"round": rid, "job": jid}, status_code=201)

    def get_next(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(store.next_item(conn, cfg, _id(request)))

    def get_picture(conn, request, body):  # noqa: ANN001, ANN202
        return Response(
            store.picture(conn, cfg, _id(request)),
            media_type="image/jpeg",
            headers={
                "cross-origin-resource-policy": "same-origin",
                "content-disposition": "inline",
            },
        )

    def post_answer(conn, request, body):  # noqa: ANN001, ANN202
        ab = AnswerBody.model_validate(body)
        iid = _id(request)
        store.answer(conn, cfg, iid, ab.answer)
        return JSONResponse(store.next_item(conn, cfg, store.item_row(conn, iid)["round_id"]))

    def post_back(conn, request, body):  # noqa: ANN001, ANN202
        store.back(conn, cfg, _id(request))
        return JSONResponse(store.next_item(conn, cfg, _id(request)))

    def post_pictures(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse({"job": store.fetch_again(conn, cfg, _id(request))}, status_code=201)

    def post_end(conn, request, body):  # noqa: ANN001, ANN202
        store.end(conn, cfg, _id(request))
        return JSONResponse({"ended": _id(request)})

    def _dry_run(conn: Any, instance: str) -> int:
        """A changed cutoff needs a new dry run before any real one: queue it."""
        with tx(conn):
            ensure_row(conn, instance)
        jid = create_job(
            conn,
            JobKind.TAG,
            JobMode.DRY_RUN,
            instance=instance,
            rules_version=tag_rules_version(conn, cfg.tagging.mapping, instance),
        )
        with tx(conn):
            conn.execute(
                "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', 'create.tag', ?)",
                (utcnow(), jid),
            )
        return jid

    def post_cutoffs(conn, request, body):  # noqa: ANN001, ANN202
        cb = CutoffsBody.model_validate(body)
        c = eff(conn)
        c.instance(cb.instance)
        wanted = [(x.model, x.label, x.at) for x in cb.cutoffs]
        sid = store.use_cutoffs(conn, c, cb.instance, wanted)
        return JSONResponse(
            {"save": sid, "job": _dry_run(conn, cb.instance), "mode": "dry_run"}, status_code=201
        )

    def post_cutoffs_back(conn, request, body):  # noqa: ANN001, ANN202
        bb = BackBody.model_validate(body)
        eff(conn).instance(bb.instance)
        sid = store.switch_back(conn)
        return JSONResponse(
            {"save": sid, "job": _dry_run(conn, bb.instance), "mode": "dry_run"}, status_code=201
        )

    def post_forget(conn, request, body):  # noqa: ANN001, ANN202
        store.forget(conn, cfg)
        return JSONResponse({"forgotten": True})

    return [
        Route("/api/check", acting(get_view)),
        Route("/api/check", acting(post_start), methods=["POST"]),
        Route("/api/check/cutoffs", acting(post_cutoffs), methods=["POST"]),
        Route("/api/check/cutoffs/back", acting(post_cutoffs_back), methods=["POST"]),
        Route("/api/check/forget", acting(post_forget), methods=["POST"]),
        Route("/api/check/rounds/{id}/next", acting(get_next)),
        Route("/api/check/rounds/{id}/back", acting(post_back), methods=["POST"]),
        Route("/api/check/rounds/{id}/pictures", acting(post_pictures), methods=["POST"]),
        Route("/api/check/rounds/{id}/end", acting(post_end), methods=["POST"]),
        Route("/api/check/items/{id}/picture", acting(get_picture)),
        Route("/api/check/items/{id}/answer", acting(post_answer), methods=["POST"]),
    ]
