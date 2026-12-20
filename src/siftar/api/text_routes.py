"""API routes for Siftar's text blocks: reading text in pictures (OCR) and
describing pictures (captions).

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


class CaptionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool | None = None
    nightly: bool | None = None


def caption_view(conn: Any, cfg: Config) -> dict[str, Any]:
    import datetime as dt

    from ..captions import window
    from ..captions.job import STATUS_KV, nightly

    c = cfg.captions
    raw = kv_get(conn, STATUS_KV) or ""
    st, backend, code = ([*raw.split(":"), "", "", ""])[:3]
    now = dt.datetime.now(dt.UTC)
    night = window.current(now, c.window, c.timezone)
    return {
        "on": is_on(conn, Kind.CAPTION),
        "nightly": nightly(conn),
        "model": c.model,
        "version": mstore.active_version(conn, c.model),
        "window": c.window,
        "timezone": c.timezone,
        "in_window": night is not None,
        "next_start": None
        if night is not None
        else window.next_start(now, c.window, c.timezone).isoformat(timespec="minutes"),
        "captioner": {"state": st or None, "backend": backend or None, "code": code or None},
        **state.counts(conn, None, Kind.CAPTION),
    }


def speech_view(conn: Any, cfg: Config) -> dict[str, Any]:
    import datetime as dt

    from ..captions import window
    from ..speech.audio import ffmpeg_path
    from ..speech.job import nightly

    s = cfg.speech
    now = dt.datetime.now(dt.UTC)
    night = window.current(now, s.window, s.timezone)
    return {
        "on": is_on(conn, Kind.SPEECH),
        "nightly": nightly(conn),
        "model": s.model,
        "version": mstore.active_version(conn, s.model),
        "window": s.window,
        "timezone": s.timezone,
        "language": s.language,
        "max_seconds": s.max_seconds,
        "in_window": night is not None,
        # Whether this web service's image has the tools; the worker uses the same image.
        "tools": s.whisper_cli.is_file() and ffmpeg_path() is not None,
        **state.counts(conn, None, Kind.SPEECH),
    }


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
        },
        "caption": caption_view(conn, cfg),
        "speech": speech_view(conn, cfg),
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

    def post_caption(conn, request, body):  # noqa: ANN001, ANN202
        from ..captions.job import set_nightly

        cb = CaptionBody.model_validate(body)
        acts: list[str] = []
        if cb.on is not None:
            set_on(conn, Kind.CAPTION, cb.on)
            acts.append("caption.on" if cb.on else "caption.off")
            if not cb.on:
                set_nightly(conn, False)
        if cb.nightly is not None:
            if cb.nightly and not is_on(conn, Kind.CAPTION):
                return JSONResponse({"error": "captions_off"}, status_code=409)
            set_nightly(conn, cb.nightly)
            acts.append("caption.nightly_on" if cb.nightly else "caption.nightly_off")
        with tx(conn):
            for a in acts:
                conn.execute(
                    "INSERT INTO audit(at, actor, action) VALUES (?, 'api', ?)", (utcnow(), a)
                )
        return JSONResponse(view(conn, eff(conn)))

    def post_speech(conn, request, body):  # noqa: ANN001, ANN202
        from ..speech.job import set_nightly

        cb = CaptionBody.model_validate(body)
        acts: list[str] = []
        if cb.on is not None:
            set_on(conn, Kind.SPEECH, cb.on)
            acts.append("speech.on" if cb.on else "speech.off")
            if not cb.on:
                set_nightly(conn, False)
        if cb.nightly is not None:
            if cb.nightly and not is_on(conn, Kind.SPEECH):
                return JSONResponse({"error": "speech_off"}, status_code=409)
            set_nightly(conn, cb.nightly)
            acts.append("speech.nightly_on" if cb.nightly else "speech.nightly_off")
        with tx(conn):
            for a in acts:
                conn.execute(
                    "INSERT INTO audit(at, actor, action) VALUES (?, 'api', ?)", (utcnow(), a)
                )
        return JSONResponse(view(conn, eff(conn)))

    return [
        Route("/api/text", endpoint(get_text), methods=["GET"]),
        Route("/api/text/ocr", endpoint(post_ocr), methods=["POST"]),
        Route("/api/text/caption", endpoint(post_caption), methods=["POST"]),
        Route("/api/text/speech", endpoint(post_speech), methods=["POST"]),
    ]
