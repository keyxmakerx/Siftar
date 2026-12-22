"""API routes for second opinions: a large picture model that checks tags.

Switches only; every run starts as a dry run from ``POST /api/jobs`` with
``kind = "judge"``. Answers are counts and states: no tag, question or answer
is ever sent to the page.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..captions import window
from ..captions.job import STATUS_KV
from ..config import Config
from ..db import kv_get, tx, utcnow
from ..describe import state as dstate
from ..failures import SiftarError
from ..judge import questions, state
from ..judge.job import load
from ..models import store as mstore
from ..tagging import layer as tag_layer


class JudgeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = Field(None, pattern=r"^[a-z][a-z0-9-]{0,31}$")
    on: bool | None = None
    nightly: bool | None = None
    allday: bool | None = None


def offered(conn: Any, cfg: Config) -> list[str]:
    """The models in the settings, and any still on that was taken out of them."""
    return list(dict.fromkeys([*cfg.judge.models, *state.switched_on(conn)]))


def _model(conn: Any, name: str) -> dict[str, Any]:
    from ..models.catalogue import NotInCatalogue
    from ..models.catalogue import get as entry

    v = mstore.active_version(conn, name)
    seen = 0
    if v is not None:
        seen = conn.execute(
            "SELECT COUNT(*) FROM scores WHERE model = ? AND model_version = ?",
            (name, state.answers_version(v)),
        ).fetchone()[0]
    try:
        card = entry(name).card()
    except NotInCatalogue:
        card = {}
    return {
        "name": name,
        "title": card.get("title"),
        "bytes": card.get("bytes"),
        "ram_bytes": card.get("ram_bytes"),
        "version": v,
        "on": state.is_on(conn, name),
        "pictures": int(seen),
    }


def view(conn: Any, cfg: Config) -> dict[str, Any]:
    from .learned_routes import _has_safety_model

    c = cfg.captions
    now = dt.datetime.now(dt.UTC)
    st, backend, code = ([*(kv_get(conn, STATUS_KV) or "").split(":"), "", "", ""])[:3]
    asked, matters = 0, False
    try:
        mapping = load(cfg)
        qs = questions.build(mapping, dstate.key(conn))
        asked, matters = len(qs), questions.can_change_a_tag(mapping, tag_layer.load(conn), qs)
    except SiftarError:
        pass  # no mapping yet: nothing to ask
    held = conn.execute("SELECT COUNT(*) FROM safety_holds WHERE source = 'judge'").fetchone()[0]
    total = conn.execute(
        "SELECT COUNT(*) FROM assets WHERE type = 'image' AND status != 'parked'"
    ).fetchone()[0]
    return {
        "models": [_model(conn, m) for m in offered(conn, cfg)],
        "nightly": state.flag(conn, state.NIGHTLY_KV),
        "allday": state.flag(conn, state.ALLDAY_KV),
        "tags_asked": asked,
        "can_change_a_tag": matters,
        "safety_model": _has_safety_model(conn, cfg),
        "held": int(held),
        "library_pictures": int(total),
        "turn_minutes": cfg.judge.turn_minutes,
        "window": c.window,
        "timezone": c.timezone,
        "in_window": window.current(now, c.window, c.timezone) is not None,
        "captioner": {"state": st or None, "backend": backend or None, "code": code or None},
    }


def refusal(conn: Any, cfg: Config, model: str | None) -> tuple[str, int] | None:
    """Why a run of ``model`` can't be queued now, as a code and a status."""
    from .learned_routes import _has_safety_model

    if model is None or model not in offered(conn, cfg):
        return "judge_unknown", 422
    if mstore.active_version(conn, model) is None:
        return "judge_model_missing", 422
    if not state.is_on(conn, model):
        return "judge_off", 409
    try:
        if not questions.build(load(cfg), dstate.key(conn)):
            return "judge_no_tags", 422
    except SiftarError:
        return "mapping_missing", 422
    if not _has_safety_model(conn, cfg):
        return "judge_needs_safety_model", 409
    return None


def routes(
    cfg: Config,
    endpoint: Callable[[Callable[..., Any]], Any],
    servers: Callable[[Any], Config],
) -> list[Route]:
    def get_judge(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(view(conn, servers(conn)))

    def post_judge(conn, request, body):  # noqa: ANN001, ANN202
        jb = JudgeBody.model_validate(body)
        eff = servers(conn)
        acts: list[str] = []
        if jb.on is not None:
            if jb.model is None or jb.model not in offered(conn, eff):
                return JSONResponse({"error": "judge_unknown"}, status_code=422)
            if jb.on and mstore.active_version(conn, jb.model) is None:
                return JSONResponse({"error": "judge_model_missing"}, status_code=422)
            state.set_on(conn, jb.model, jb.on)
            acts.append("judge.on" if jb.on else "judge.off")
        for key, value, name in (
            (state.NIGHTLY_KV, jb.nightly, "nightly"),
            (state.ALLDAY_KV, jb.allday, "allday"),
        ):
            if value is None:
                continue
            if value and not state.switched_on(conn):
                return JSONResponse({"error": "judge_off"}, status_code=409)
            state.set_flag(conn, key, value)
            acts.append(f"judge.{name}_{'on' if value else 'off'}")
        with tx(conn):
            for a in acts:
                conn.execute(
                    "INSERT INTO audit(at, actor, action) VALUES (?, 'api', ?)", (utcnow(), a)
                )
        return JSONResponse(view(conn, eff))

    return [
        Route("/api/judge", endpoint(get_judge), methods=["GET"]),
        Route("/api/judge", endpoint(post_judge), methods=["POST"]),
    ]
