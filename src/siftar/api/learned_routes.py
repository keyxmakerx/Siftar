"""API routes for learned tags (tags taught by example).

The operator names the tag and the example tag or album; the worker checks
the examples (``check.state`` goes ``pending`` -> ``passed`` or ``failed``
with a code). Learning and finding matches are worker jobs that write nothing
to Immich. Turning a version on changes the tag plan, so the next live tag
run needs a new dry run; switching back goes through
``POST /api/jobs/{id}/undo`` like a model switch. Refusals are 409 with a
code from ``learned.store.Refused``. Names and words (a tag's phrase) are the
operator's own settings: returned here to the signed-in page, never logged
or audited. Changing the words of a tag that has learned before queues a new
learn at once, so they make a new version (off until switched on, which then
needs a new dry run, as a strictness change does).

``/api/teach/...`` asks yes or no about the pictures a tag is least sure of
(see learned/answers.py). ``GET /api/teach/items/{id}/picture`` returns a
picture under the same rules as the accuracy check's route: a full session,
an unanswered item of the open round, and the child-safety check on every
request. Answers change nothing until the tag learns again.

``/api/piles`` searches for look-alike photos without tags and lists what was
found, as numbers (see learned/piles.py). ``/api/piles/{id}/look`` makes a round
of ``/api/teach/...`` about a pile, and ``/api/piles/{id}/name`` makes the pile an
own tag, with the same checks on its name as any other.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..check import pictures
from ..config import Config
from ..db import tx
from ..instances import ensure_row
from ..learned import answers, embed, piles
from ..learned import job as ljob
from ..learned import store as lstore


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewBody(_Body):
    instance: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=64)
    kind: str = Field(pattern=r"^(tag|album)$")
    source: str = Field(min_length=1, max_length=lstore.SOURCE_MAX)
    phrase: str | None = Field(None, max_length=lstore.PHRASE_MAX * 2)


class PhraseBody(_Body):
    phrase: str | None = Field(None, max_length=lstore.PHRASE_MAX * 2)


class SourceBody(_Body):
    kind: str = Field(pattern=r"^(tag|album)$")
    source: str = Field(min_length=1, max_length=lstore.SOURCE_MAX)


class SwitchBody(_Body):
    version: int | None = Field(None, ge=1)


class FindBody(_Body):
    instance: str = Field(min_length=1, max_length=64)
    most: Literal[0, 2] = 0


class InstanceBody(_Body):
    instance: str = Field(min_length=1, max_length=64)


class NameBody(_Body):
    name: str = Field(min_length=1, max_length=64)
    phrase: str | None = Field(None, max_length=lstore.PHRASE_MAX * 2)


class AnswerBody(_Body):
    answer: Literal["yes", "no", "unsure"]


class ThresholdBody(_Body):
    at: float = Field(gt=0, lt=1)


def refused(exc: lstore.LearnedRefused) -> JSONResponse:
    return JSONResponse({"error": exc.reason.value}, status_code=409)


def undo(conn: Any, job_id: int, *, live: bool) -> JSONResponse:
    try:
        out = lstore.undo_switch(conn, job_id, live=live, actor="api")
    except lstore.LearnedRefused as exc:
        return refused(exc)
    return JSONResponse(
        {**out, "mode": "live" if live else "dry_run"}, status_code=201 if live else 200
    )


def _library(conn: Any, instance: str, types: tuple[str, ...]) -> int:
    marks = ",".join("?" * len(types))
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM assets WHERE instance = ? AND type IN ({marks})"  # noqa: S608
            " AND status != 'parked'",
            (instance, *types),
        ).fetchone()[0]
    )


def _has_safety_model(conn: Any, cfg: Config) -> bool:
    """True if a model in the mapping carries child-safety labels. Without one,
    learned tags are held everywhere (the tag plan fails closed)."""
    from ..tagging.job import model_versions, seeing_models
    from ..tagging.vocab import load_mapping

    try:
        versions = model_versions(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        return False
    # Detectors and sound models never unlock the gate (tagging/job.py).
    return bool(seeing_models(cfg, versions))


def view(conn: Any, cfg: Config) -> dict[str, Any]:
    answers.tidy(conn, cfg)
    types = ("image", "video") if cfg.video.enabled else ("image",)
    key = embed.clip_key(cfg.routing.clip_model)
    items = lstore.listing(conn)
    for it in items:
        lib = _library(conn, it["instance"], types)
        it["library_items"] = lib
        it["teach"] = answers.view(conn, it["id"])
        for v in it["versions"]:
            v["current_clip"] = (
                conn.execute(
                    "SELECT clip FROM learned_versions WHERE learned_id = ? AND version = ?",
                    (it["id"], v["version"]),
                ).fetchone()["clip"]
                == key
            )
    safe = _has_safety_model(conn, cfg)
    servers = {
        name: {"ml": embed.available(cfg, name), "safety_model": safe}
        for name in sorted(i.name for i in cfg.instances)
    }
    return {
        "learned": items,
        "piles": {name: piles.view(conn, cfg, name) for name in servers},
        "servers": servers,
        "family": "Custom",
        "parent": cfg.siftar.parent_tag,
        "min_examples": ljob.MIN_EXAMPLES,
        "phrase_max": lstore.PHRASE_MAX,
        "target_precision": 0.9,
        "pictures": pictures.problem(cfg.check.pictures_dir),
        "ask": answers.ASK,
    }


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

    def get_all(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(view(conn, eff(conn)))

    def post_new(conn, request, body):  # noqa: ANN001, ANN202
        nb = NewBody.model_validate(body)
        c = eff(conn)
        c.instance(nb.instance)  # KeyError -> 404
        with tx(conn):
            ensure_row(conn, nb.instance)
        try:
            lid = lstore.create(
                conn, nb.instance, nb.name, nb.kind, nb.source, c.siftar.parent_tag, nb.phrase
            )
        except lstore.LearnedRefused as exc:
            return refused(exc)
        return JSONResponse({"id": lid, "check": "pending"}, status_code=201)

    def post_source(conn, request, body):  # noqa: ANN001, ANN202
        sb = SourceBody.model_validate(body)
        try:
            lstore.change_source(
                conn, _id(request), sb.kind, sb.source, eff(conn).siftar.parent_tag
            )
        except lstore.LearnedRefused as exc:
            return refused(exc)
        return JSONResponse({"id": _id(request), "check": "pending"}, status_code=202)

    def post_phrase(conn, request, body):  # noqa: ANN001, ANN202
        pb = PhraseBody.model_validate(body)
        lid = _id(request)
        try:
            changed = lstore.set_phrase(conn, lid, pb.phrase)
        except lstore.LearnedRefused as exc:
            return refused(exc)
        t = lstore.row(conn, lid)
        jid = None
        if (
            changed
            and t["check_state"] == "passed"
            and lstore._latest(conn, lid) is not None
            and embed.available(eff(conn), t["instance"])
        ):
            try:
                jid = ljob.queue(conn, lid, "train")
                answers.close_for(conn, cfg, lid)
            except lstore.LearnedRefused:
                jid = None
        return JSONResponse({"id": lid, "changed": changed, "job": jid}, status_code=200)

    def post_check(conn, request, body):  # noqa: ANN001, ANN202
        lstore.recheck(conn, _id(request))
        return JSONResponse({"id": _id(request), "check": "pending"}, status_code=202)

    def _queue(conn: Any, request: Any, step: str) -> JSONResponse:
        lid = _id(request)
        t = lstore.row(conn, lid)
        if not embed.available(eff(conn), t["instance"]):
            return JSONResponse({"error": "ml_missing"}, status_code=409)
        try:
            jid = ljob.queue(conn, lid, step)
        except lstore.LearnedRefused as exc:
            return refused(exc)
        if step == "train":
            answers.close_for(conn, cfg, lid)  # what was answered is learned from now
        return JSONResponse({"job": jid, "mode": "dry_run"}, status_code=201)

    def post_learn(conn, request, body):  # noqa: ANN001, ANN202
        return _queue(conn, request, "train")

    def post_score(conn, request, body):  # noqa: ANN001, ANN202
        return _queue(conn, request, "score")

    def post_switch(conn, request, body):  # noqa: ANN001, ANN202
        sb = SwitchBody.model_validate(body)
        lid = _id(request)
        try:
            if sb.version is not None:
                v = lstore.version_row(conn, lid, sb.version)
                if v["clip"] != embed.clip_key(eff(conn).routing.clip_model):
                    return JSONResponse({"error": "clip_changed"}, status_code=409)
            jid = lstore.switch(conn, lid, sb.version, actor="api")
        except lstore.LearnedRefused as exc:
            return refused(exc)
        return JSONResponse({"job": jid, "version": sb.version}, status_code=201)

    def post_threshold(conn, request, body):  # noqa: ANN001, ANN202
        tb = ThresholdBody.model_validate(body)
        lid = _id(request)
        try:
            was_on = lstore.row(conn, lid)["active_version"] is not None
            v = lstore.nudge(conn, lid, round(tb.at, 2), actor="api")
            jid = lstore.switch(conn, lid, v, actor="api") if was_on else None
        except lstore.LearnedRefused as exc:
            return refused(exc)
        return JSONResponse({"version": v, "job": jid}, status_code=201)

    def post_remove(conn, request, body):  # noqa: ANN001, ANN202
        try:
            lstore.remove(conn, _id(request), actor="api")
        except lstore.LearnedRefused as exc:
            return refused(exc)
        answers.sweep(conn, cfg)
        return JSONResponse({"removed": _id(request)})

    # -- yes or no ----------------------------------------------------------------

    def asking(fn: Callable[..., Any]) -> Any:
        def run(conn, request, body):  # noqa: ANN001, ANN202
            try:
                return fn(conn, request, body)
            except answers.AnswersRefused as exc:
                return JSONResponse({"error": exc.code}, status_code=409)
            except lstore.LearnedRefused as exc:
                return refused(exc)

        return endpoint(run)

    def post_ask(conn, request, body):  # noqa: ANN001, ANN202
        rid, jid = answers.start(conn, eff(conn), _id(request))
        return JSONResponse({"round": rid, "job": jid}, status_code=201)

    def post_forget(conn, request, body):  # noqa: ANN001, ANN202
        answers.forget(conn, cfg, _id(request))
        return JSONResponse({"forgotten": True})

    def get_next(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(answers.next_item(conn, cfg, _id(request)))

    def get_picture(conn, request, body):  # noqa: ANN001, ANN202
        return Response(
            answers.picture(conn, cfg, _id(request)),
            media_type="image/jpeg",
            headers={
                "cross-origin-resource-policy": "same-origin",
                "content-disposition": "inline",
            },
        )

    def post_answer(conn, request, body):  # noqa: ANN001, ANN202
        ab = AnswerBody.model_validate(body)
        rid = answers.item_row(conn, _id(request))["round_id"]
        answers.answer(conn, cfg, _id(request), ab.answer)
        return JSONResponse(answers.next_item(conn, cfg, rid))

    def post_back(conn, request, body):  # noqa: ANN001, ANN202
        answers.back(conn, cfg, _id(request))
        return JSONResponse(answers.next_item(conn, cfg, _id(request)))

    def post_pictures(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse({"job": answers.fetch_again(conn, cfg, _id(request))}, status_code=201)

    def post_end(conn, request, body):  # noqa: ANN001, ANN202
        answers.end(conn, cfg, _id(request))
        return JSONResponse({"ended": _id(request)})

    # -- piles of photos without tags -------------------------------------------------

    def post_find(conn, request, body):  # noqa: ANN001, ANN202
        fb = FindBody.model_validate(body)
        c = eff(conn)
        c.instance(fb.instance)  # KeyError -> 404
        return JSONResponse({"job": piles.start(conn, c, fb.instance, fb.most)}, status_code=201)

    def post_look(conn, request, body):  # noqa: ANN001, ANN202
        rid, jid = piles.look(conn, eff(conn), _id(request))
        return JSONResponse({"round": rid, "job": jid}, status_code=201)

    def post_name(conn, request, body):  # noqa: ANN001, ANN202
        nb = NameBody.model_validate(body)
        lid, jid = piles.name(conn, eff(conn), _id(request), nb.name, nb.phrase)
        return JSONResponse({"id": lid, "job": jid}, status_code=201)

    def post_hide(conn, request, body):  # noqa: ANN001, ANN202
        piles.hide(conn, cfg, _id(request))
        return JSONResponse({"hidden": _id(request)})

    def post_forget_piles(conn, request, body):  # noqa: ANN001, ANN202
        ib = InstanceBody.model_validate(body)
        eff(conn).instance(ib.instance)
        piles.forget(conn, cfg, ib.instance)
        return JSONResponse({"forgotten": True})

    return [
        Route("/api/learned", endpoint(get_all)),
        Route("/api/piles", asking(post_find), methods=["POST"]),
        Route("/api/piles/forget", asking(post_forget_piles), methods=["POST"]),
        Route("/api/piles/{id}/look", asking(post_look), methods=["POST"]),
        Route("/api/piles/{id}/name", asking(post_name), methods=["POST"]),
        Route("/api/piles/{id}/hide", asking(post_hide), methods=["POST"]),
        Route("/api/learned", endpoint(post_new), methods=["POST"]),
        Route("/api/learned/{id}/source", endpoint(post_source), methods=["POST"]),
        Route("/api/learned/{id}/phrase", endpoint(post_phrase), methods=["POST"]),
        Route("/api/learned/{id}/check", endpoint(post_check), methods=["POST"]),
        Route("/api/learned/{id}/learn", endpoint(post_learn), methods=["POST"]),
        Route("/api/learned/{id}/score", endpoint(post_score), methods=["POST"]),
        Route("/api/learned/{id}/switch", endpoint(post_switch), methods=["POST"]),
        Route("/api/learned/{id}/threshold", endpoint(post_threshold), methods=["POST"]),
        Route("/api/learned/{id}/remove", endpoint(post_remove), methods=["POST"]),
        Route("/api/learned/{id}/ask", asking(post_ask), methods=["POST"]),
        Route("/api/learned/{id}/forget", asking(post_forget), methods=["POST"]),
        Route("/api/teach/rounds/{id}/next", asking(get_next)),
        Route("/api/teach/rounds/{id}/back", asking(post_back), methods=["POST"]),
        Route("/api/teach/rounds/{id}/pictures", asking(post_pictures), methods=["POST"]),
        Route("/api/teach/rounds/{id}/end", asking(post_end), methods=["POST"]),
        Route("/api/teach/items/{id}/picture", asking(get_picture)),
        Route("/api/teach/items/{id}/answer", asking(post_answer), methods=["POST"]),
    ]
