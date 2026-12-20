"""API routes for Siftar's text blocks: reading text in pictures (OCR).

Switching on is a setting only; every run still starts as a dry run from
``POST /api/jobs`` with ``kind = "ocr"``. Answers are counts and states only:
no text read from any picture is ever sent to the page.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..config import Config
from ..db import kv_get, tx, utcnow
from ..describe import state
from ..describe.blocks import Kind
from ..describe.job import is_on, set_on
from ..models import store as mstore
from ..ocr.job import IMMICH_OCR_KV


class SwitchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool


def view(conn: Any, cfg: Config) -> dict[str, Any]:
    version = mstore.active_version(conn, cfg.ocr.model)
    held = conn.execute("SELECT COUNT(*) FROM safety_holds").fetchone()[0]
    servers = []
    for i in cfg.instances:
        v = kv_get(conn, IMMICH_OCR_KV + i.name)
        servers.append({"name": i.name, "immich_ocr": None if v is None else v == "1"})
    return {
        "ocr": {
            "on": is_on(conn, Kind.OCR),
            "model": cfg.ocr.model,
            "version": version,
            "all_images": cfg.ocr.all_images or not cfg.routing.enabled or not cfg.ocr.styles,
            "styles": list(cfg.ocr.styles),
            "safety_held": int(held),
            "servers": servers,
            **state.counts(conn, None, Kind.OCR),
        }
    }


def routes(
    cfg: Config,
    endpoint: Callable[[Callable[..., Any]], Any],
    servers: Callable[[Any], Config] | None = None,
) -> list[Route]:
    def eff(conn: Any) -> Config:
        return servers(conn) if servers is not None else cfg

    def get_text(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(view(conn, eff(conn)))

    def post_ocr(conn, request, body):  # noqa: ANN001, ANN202
        sb = SwitchBody.model_validate(body)
        set_on(conn, Kind.OCR, sb.on)
        with tx(conn):
            conn.execute(
                "INSERT INTO audit(at, actor, action) VALUES (?, 'api', ?)",
                (utcnow(), "ocr.on" if sb.on else "ocr.off"),
            )
        return JSONResponse(view(conn, eff(conn)))

    return [
        Route("/api/text", endpoint(get_text), methods=["GET"]),
        Route("/api/text/ocr", endpoint(post_ocr), methods=["POST"]),
    ]
