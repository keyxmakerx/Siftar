"""API routes for changes to the tag mapping saved from the web page.

Merged tags, cutoffs per model label and how many models must agree, kept on
top of the operator's mapping file (see tagging/layer.py). Names are the
operator's own settings: returned to the signed-in page, never logged or
audited. ``check`` is the dry run of a save. Saving writes nothing to Immich;
the next live tag run then needs a new dry run.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import Config
from ..rules import merged
from ..rules.model import Rules, load_rules
from ..tagging import layer as tag_layer
from ..tagging import tagmap
from ..tagging.vocab import TagPath


class TrashOkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule: int = Field(ge=0)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ApartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tags: tuple[TagPath, TagPath]
    apart: bool = True


def _refused(exc: tag_layer.LayerRefused) -> JSONResponse:
    if exc.problems:
        return JSONResponse({"error": exc.code, "problems": exc.problems}, status_code=422)
    return JSONResponse({"error": exc.code}, status_code=409)


def _rules(cfg: Config) -> Rules | None:
    try:
        return load_rules(cfg.rules.file)
    except (OSError, ValueError):
        return None


def _waiting(conn: Any, cfg: Config, layer: tag_layer.Layer) -> dict[int, str]:
    rules = _rules(cfg)
    return {} if rules is None else merged.held(conn, rules, layer)


def view(conn: Any, cfg: Config) -> dict[str, Any]:
    layer = tag_layer.load(conn)
    rules = _rules(cfg)
    rows = conn.execute("SELECT DISTINCT instance FROM mapping_written ORDER BY instance")
    servers = [r["instance"] for r in rows]
    return {
        "version": tag_layer.version(layer),
        "merges": [{"tag": old, "into": into} for old, into in sorted(layer.merges.items())],
        "cutoffs": [
            {"model": m, "label": lb, "at": at} for (m, lb), at in sorted(layer.cutoffs.items())
        ],
        "agreement": [{"tag": t, "models": n} for t, n in sorted(layer.agreement.items())],
        # By place in the rules file, like GET /api/rules.
        "trash_rules_waiting": [
            {"rule": i, "fingerprint": fp} for i, fp in _waiting(conn, cfg, layer).items()
        ],
        # Items on that server still carry tags from a merge that was split or
        # undone. A tag run there puts them right; nothing to confirm.
        "trash_rules_waiting_for_tag_run": [
            {"rule": i, "instance": name}
            for name in servers
            for i in sorted(merged.unsettled(conn, name, rules, layer))
        ]
        if rules is not None
        else [],
        "saves": tag_layer.saves(conn),
    }


def routes(
    cfg: Config,
    endpoint: Callable[[Callable[..., Any]], Any],
    servers: Callable[[Any], Config],
) -> list[Route]:
    def get_layer(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(view(conn, cfg))

    def post_check(conn, request, body):  # noqa: ANN001, ANN202
        try:
            return JSONResponse(tag_layer.check(conn, cfg, body))
        except tag_layer.LayerRefused as exc:
            return _refused(exc)

    def post_save(conn, request, body):  # noqa: ANN001, ANN202
        try:
            save_id = tag_layer.save(conn, cfg, body)
        except tag_layer.LayerRefused as exc:
            return _refused(exc)
        now = tag_layer.version(tag_layer.load(conn))
        return JSONResponse({"save": save_id, "version": now}, status_code=201)

    def post_undo(conn, request, body):  # noqa: ANN001, ANN202
        try:
            sid = int(request.path_params["id"])
        except ValueError:
            raise KeyError("id") from None
        try:
            new_id = tag_layer.undo(conn, sid)
        except tag_layer.LayerRefused as exc:
            return _refused(exc)
        return JSONResponse({"undone": sid, "save": new_id})

    def post_trash_ok(conn, request, body):  # noqa: ANN001, ANN202
        ok = TrashOkBody.model_validate(body)
        if _waiting(conn, cfg, tag_layer.load(conn)).get(ok.rule) != ok.fingerprint:
            # The rule or its merges changed since the page was loaded.
            return JSONResponse({"error": "mapping_changed"}, status_code=409)
        merged.confirm(conn, ok.fingerprint)
        return JSONResponse({"rule": ok.rule, "confirmed": True})

    def get_map(conn, request, body):  # noqa: ANN001, ANN202
        instance = request.query_params.get("instance", "")
        servers(conn).instance(instance)  # KeyError -> 404 for an unknown server
        return JSONResponse(tagmap.view(conn, cfg, instance))

    def post_apart(conn, request, body):  # noqa: ANN001, ANN202
        b = ApartBody.model_validate(body)
        tagmap.set_apart(conn, *b.tags, b.apart)  # KeyError -> 404: never suggested
        return JSONResponse({"apart": b.apart})

    return [
        Route("/api/tag-map", endpoint(get_map)),
        Route("/api/tag-map/apart", endpoint(post_apart), methods=["POST"]),
        Route("/api/mapping", endpoint(get_layer)),
        Route("/api/mapping", endpoint(post_save), methods=["POST"]),
        Route("/api/mapping/check", endpoint(post_check), methods=["POST"]),
        Route("/api/mapping/saves/{id}/undo", endpoint(post_undo), methods=["POST"]),
        Route("/api/mapping/trash-ok", endpoint(post_trash_ok), methods=["POST"]),
    ]
