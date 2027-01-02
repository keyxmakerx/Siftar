"""The control API: a small Starlette app. Run it with ``siftar api``.

Auth: every ``/api`` request outside ``/api/auth`` needs a signed-in session
(the ``siftar_session`` cookie, HttpOnly and SameSite=Strict), made by
first-run setup or sign-in (see ``auth_routes``). A POST whose Origin doesn't
match the address it was sent to is refused. The one other way in is ``/mcp``,
for AI apps the operator connected, with keys or tokens that work only there
(see ``mcp`` and ``oauth``); it is off by default. The app binds to localhost by
default. No CORS headers are sent, so other sites can't read responses.

Actions never run a job here. They queue a pending job (always a dry run
first) for the worker, and every action is written to the audit table.
"""

from __future__ import annotations

import hmac
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route

from .. import carry_on, clear, effort, steps
from ..auth import store as auth_store
from ..config import Config
from ..db import connect, kv_set, migrate, tx, utcnow
from ..instances import ensure_row
from ..jobs import (
    JobKind,
    JobMode,
    JobState,
    ask_stop,
    can_dismiss,
    create_job,
    dismiss,
    job_row,
    stop_now,
)
from ..rails import PAUSE_KV
from ..rules.job import RULE_NOTES
from ..server_settings import effective
from ..tagging import runaway
from ..tagging.writer import NEW_TAGS
from . import (
    account_routes,
    ai_routes,
    auth_routes,
    autotag_routes,
    check_routes,
    clear_routes,
    dup_routes,
    judge_routes,
    learned_routes,
    leave_routes,
    mapping_routes,
    mcp,
    model_routes,
    notify_routes,
    oauth,
    photo_routes,
    server_routes,
    text_routes,
    transfer_routes,
    views,
)

WEB_DIR = Path(__file__).parent.parent / "web"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewJob(_Body):
    kind: Literal[
        "inventory",
        "tag",
        "rules",
        "score",
        "route",
        "transfer",
        "ocr",
        "caption",
        "speech",
        "judge",
        "tag_map",
    ]
    instance: str  # for a transfer, the target
    model: str | None = None
    # transfers only
    source: str | None = None
    album: str | None = None
    tags: list[str] | None = None
    match: Literal["all", "any"] | None = None
    carry: Literal["all"] | list[str] | None = None
    into: str | None = None
    mode: Literal["copy", "move"] | None = None


class StepsBody(_Body):
    instance: str


class EffortBody(_Body):
    level: effort.Effort


class ModelsAtOnceBody(_Body):
    models: int = Field(ge=1, le=effort.MAX_MODELS)


class WriteBody(_Body):
    # A move needs the target's name typed out, as a second confirmation.
    confirm_target: str | None = None


class DismissBody(_Body):
    dismissed: bool = True  # False takes it back


class TagAnswerBody(_Body):
    tag: str = Field(min_length=1, max_length=500)
    answer: runaway.Answer | None  # None takes it back


class UndoBody(_Body):
    live: bool = False


class _AlreadyWritten(Exception):  # noqa: N818 - an answer, not a fault
    pass


class _Dismissed(Exception):  # noqa: N818 - an answer, not a fault
    pass


class ContinueBody(_Body):
    confirm: bool = False
    # Going on with a stopped move, or rules that trash: the server's name, as
    # when it was written.
    confirm_target: str | None = None


CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self';"
    " connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self';"
    " frame-ancestors 'none'"
)
OPENER = b"cross-origin-opener-policy"
HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (OPENER, b"same-origin"),
]


class SecurityHeaders:
    """Adds fixed security headers to every response; API answers are never cached.

    The two addresses an AI app's sign-in window passes through go without the
    opener policy (see api/oauth.py)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        fresh = path.startswith(("/api", "/oauth/", "/.well-known/", "/mcp")) or path == oauth.PAGE
        popup = path in oauth.POPUP

        async def wrapped(message: Any) -> None:
            if message["type"] == "http.response.start":
                names = {k for k, _ in HEADERS} | {b"cache-control"}
                headers = [(k, v) for k, v in message.get("headers", []) if k not in names]
                headers += [x for x in HEADERS if not (popup and x[0] == OPENER)]
                if fresh:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, wrapped)


def _err(code: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def _origin_ok(cfg: Config, request: Request) -> bool:
    """A browser's POST must come from the page's own address. A request with
    no Origin is not a browser (curl, tests); the cookie is SameSite=Strict."""
    try:
        auth_routes.page_origin(cfg, request)
    except auth_store.AuthRefused:
        return False
    return True


def create_app(cfg: Config, *, admin_key: str | None = None) -> Starlette:
    """The web page and its API.

    ``admin_key`` is for tests and embedding only: when given, that bearer
    token is accepted besides a signed-in session. Nothing reads it from disk.
    """
    if admin_key is not None and len(admin_key) < 16:
        raise ValueError("admin key too short")
    expected = f"Bearer {admin_key}".encode() if admin_key is not None else None

    def db() -> sqlite3.Connection:
        conn = connect(cfg.db_path)
        migrate(conn)
        return conn

    def audit(conn: sqlite3.Connection, action: str, job_id: int | None = None) -> None:
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, ?)",
            (utcnow(), action, job_id),
        )

    def endpoint(
        fn: Callable[..., Any], *, signed_in: bool = True, enrol: bool = False
    ) -> Callable[[Request], Any]:
        """``enrol``: also open to an "enrol" session (password done, no
        passkey or app yet), which may only add one of those."""

        async def handler(request: Request) -> Response:
            if request.method == "POST" and not _origin_ok(cfg, request):
                return _err("bad_origin", 403)
            request.state.session_id = None
            if signed_in:
                got = request.headers.get("authorization", "").encode()
                if expected is None or not hmac.compare_digest(got, expected):
                    conn = db()
                    try:
                        s = auth_store.session(conn, request.cookies.get(auth_routes.COOKIE))
                    finally:
                        conn.close()
                    if s is not None and s.level == "enrol" and not enrol:
                        return _err("protection_needed", 401)
                    if s is None or s.level not in ("full", "enrol"):
                        return _err("unauthorised", 401)
                    request.state.session_id = s.id
            body: dict[str, Any] = {}
            if request.method == "POST":
                raw = await request.body()
                if raw:
                    try:
                        body = json.loads(raw)
                    except ValueError:
                        return _err("bad_json", 400)
                    if not isinstance(body, dict):
                        return _err("bad_json", 400)
            conn = db()
            try:
                return fn(conn, request, body)
            except KeyError:
                return _err("not_found", 404)
            except ValidationError as exc:
                fields = [".".join(str(p) for p in e["loc"]) for e in exc.errors()]
                return JSONResponse({"error": "invalid", "fields": fields}, status_code=422)
            finally:
                conn.close()

        return handler

    def public(fn: Callable[..., Any]) -> Callable[[Request], Any]:
        return endpoint(fn, signed_in=False)

    def _int(request: Request, name: str) -> int:
        try:
            return int(request.path_params[name])
        except (KeyError, ValueError):
            raise KeyError(name) from None

    def _page(request: Request) -> int:
        try:
            return max(0, int(request.query_params.get("page", "0")))
        except ValueError:
            return 0

    # -- reads -----------------------------------------------------------------

    def get_status(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(views.status(conn, effective(cfg, conn)))

    def get_jobs(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(views.jobs(conn, cfg, page=_page(request)))

    def get_job(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(views.job(conn, _int(request, "id"), cfg))

    def get_plan(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(views.plan(conn, cfg, _int(request, "id")))

    def get_history(conn, request, body):  # noqa: ANN001, ANN202
        u = request.query_params.get("undone")
        undone = None if u is None else u == "1"
        return JSONResponse(views.history(conn, page=_page(request), undone=undone))

    def get_models(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(views.models(conn, effective(cfg, conn)))

    def get_rules(conn, request, body):  # noqa: ANN001, ANN202
        try:
            return JSONResponse(views.rules(cfg, conn))
        except (OSError, ValueError):
            return _err("rules_invalid", 422)

    # -- actions ---------------------------------------------------------------

    def post_pause(conn, request, body):  # noqa: ANN001, ANN202
        # One click, no confirm: the web page's "Pause everything".
        with tx(conn):
            kv_set(conn, PAUSE_KV, "1")
            audit(conn, "pause")
        return JSONResponse({"paused": True})

    def post_resume(conn, request, body):  # noqa: ANN001, ANN202
        with tx(conn):
            kv_set(conn, PAUSE_KV, None)
            audit(conn, "resume")
        return JSONResponse({"paused": False})

    def post_effort(conn, request, body):  # noqa: ANN001, ANN202
        # Speed only: nothing is written to Immich, and the page sets it back.
        to = EffortBody.model_validate(body).level
        with tx(conn):
            effort.set_level(conn, to)
            audit(conn, f"effort.{to.value}")
        return JSONResponse({"effort": to.value})

    def post_models_at_once(conn, request, body):  # noqa: ANN001, ANN202
        # Speed and memory only, like the server load.
        n = ModelsAtOnceBody.model_validate(body).models
        with tx(conn):
            effort.set_models(conn, n)
            audit(conn, f"models_at_once.{n}")
        return JSONResponse({"models_at_once": n})

    def post_job(conn, request, body):  # noqa: ANN001, ANN202
        nj = NewJob.model_validate(body)
        eff = effective(cfg, conn)  # servers saved on the web page count too
        eff.instance(nj.instance)  # KeyError -> 404 for an unknown instance
        kind = {
            "inventory": JobKind.INVENTORY,
            "tag": JobKind.TAG,
            "rules": JobKind.REORGANIZE,
            "score": JobKind.SCORE,
            "route": JobKind.ROUTE,
            "transfer": JobKind.TRANSFER,
            "ocr": JobKind.OCR,
            "caption": JobKind.CAPTION,
            "speech": JobKind.SPEECH,
            "judge": JobKind.JUDGE,
            "tag_map": JobKind.TAG_MAP,
        }[nj.kind]
        params: dict[str, str | int] = {}
        version = None
        if kind is JobKind.TRANSFER:
            from ..transfer import RolesMismatch, TransferSpec, check_roles

            spec = TransferSpec(
                source=nj.source or "",
                target=nj.instance,
                album=nj.album,
                tags=nj.tags or [],
                match=nj.match or "all",
                carry=nj.carry or None,
                into=nj.into,
                mode=nj.mode or "copy",
            )
            eff.instance(spec.source)  # KeyError -> 404
            try:
                check_roles(eff, spec)
            except RolesMismatch:
                return _err("roles", 422)
            params = spec.params()
            version = spec.version()
            with tx(conn):
                ensure_row(conn, spec.source)
        elif nj.source or nj.album or nj.tags or nj.match or nj.carry or nj.into or nj.mode:
            return _err("invalid", 422)
        if kind is JobKind.ROUTE:
            from ..routing.job import available

            if not available(eff, nj.instance):
                return _err("ml_url_missing", 422)
        if kind is JobKind.TAG_MAP and not cfg.tagging.mapping.exists():
            return _err("mapping_missing", 422)
        if kind is JobKind.SCORE:
            if not nj.model:
                return _err("model_required", 422)
            params["model"] = nj.model
        if kind is JobKind.TAG:
            from ..tagging.job import tag_rules_version

            if not cfg.tagging.mapping.exists():
                return _err("mapping_missing", 422)
            version = tag_rules_version(conn, cfg.tagging.mapping, nj.instance)
        if kind is JobKind.OCR:
            from ..describe.blocks import Kind
            from ..describe.job import is_on
            from ..models.store import ModelError
            from ..ocr.job import settings
            from ..ocr.job import version as ocr_version

            if not is_on(conn, Kind.OCR):
                return _err("ocr_off", 409)
            try:
                version = ocr_version(conn, eff)
                params["model"] = settings(conn, eff)[0]
            except ModelError:
                return _err("ocr_model_missing", 422)
        if kind is JobKind.CAPTION:
            from ..captions.job import settings as caption_settings
            from ..captions.job import version as caption_version
            from ..describe.blocks import Kind
            from ..describe.job import is_on
            from ..models.store import ModelError

            if not is_on(conn, Kind.CAPTION):
                return _err("captions_off", 409)
            try:
                version = caption_version(conn, eff)
                params["model"] = caption_settings(conn, eff)[0]
            except ModelError:
                return _err("caption_model_missing", 422)
        if kind is JobKind.SPEECH:
            from ..describe.blocks import Kind
            from ..describe.job import is_on
            from ..models.store import ModelError
            from ..speech.job import settings as speech_settings
            from ..speech.job import version as speech_version

            if not is_on(conn, Kind.SPEECH):
                return _err("speech_off", 409)
            try:
                version = speech_version(conn, eff)
                params["model"] = speech_settings(conn, eff)[0]
            except ModelError:
                return _err("speech_model_missing", 422)
        if kind is JobKind.JUDGE:
            from ..judge.job import version as judge_version

            no = judge_routes.refusal(conn, eff, nj.model)
            if no is not None:
                return _err(*no)
            params["model"] = str(nj.model)
            version = judge_version(conn, eff, str(nj.model))
        if kind is JobKind.REORGANIZE:
            from ..rules.job import run_version

            if not cfg.rules.file.exists():
                return _err("rules_missing", 422)
            version = run_version(conn, cfg.rules.file, instance=nj.instance)
        with tx(conn):
            ensure_row(conn, nj.instance)
        jid = create_job(
            conn,
            kind,
            JobMode.DRY_RUN,
            instance=nj.instance,
            rules_version=version,
            params=params,
        )
        with tx(conn):
            audit(conn, f"create.{kind.value}", jid)
        return JSONResponse({"job": jid, "mode": "dry_run"}, status_code=201)

    # -- "Tag your library", step by step (see steps.py) -------------------------

    def get_steps(conn, request, body):  # noqa: ANN001, ANN202
        eff = effective(cfg, conn)
        name = request.query_params.get("instance", "")
        eff.instance(name)  # KeyError -> 404
        return JSONResponse(steps.view(conn, eff, name))

    def post_steps(conn, request, body):  # noqa: ANN001, ANN202
        sb = StepsBody.model_validate(body)
        eff = effective(cfg, conn)
        eff.instance(sb.instance)  # KeyError -> 404
        try:
            jid, gave_up = steps.start(conn, eff, sb.instance)
        except steps.CannotStart as exc:
            return _err(exc.code, 409 if exc.code == "steps_running" else 422)
        with tx(conn):
            for old in gave_up:
                audit(conn, "stop", old)
            audit(conn, "create.steps", jid)
        return JSONResponse({"job": jid, "mode": "dry_run"}, status_code=201)

    def post_write(conn, request, body):  # noqa: ANN001, ANN202
        wb = WriteBody.model_validate(body)
        r = job_row(conn, _int(request, "id"))
        if runaway.unanswered(conn, r) or (
            # A newer dry run of the same rules asks, also if it was dismissed.
            r["kind"] == JobKind.TAG.value
            and runaway.asks(conn, r["instance"], str(r["rules_version"]))
        ):
            return _err("tags_unanswered", 409)
        if runaway.left_out(conn, r):
            return _err("tags_left_out", 409)
        if r["dismissed_at"] is not None:
            return _err("dismissed", 409)
        p = views.plan(conn, cfg, r["id"])
        if not p["can_write"]:
            return _err("not_a_finished_dry_run", 409)

        def once() -> None:
            # Written already (or on its way): one dry run, one real run. Asked
            # as the job is made, so a real run continued just now counts too.
            done = views.written_as(conn, r["id"])
            if done and done["state"] != JobState.FAILED.value:
                raise _AlreadyWritten()
            if job_row(conn, r["id"])["dismissed_at"] is not None:
                raise _Dismissed()

        params = json.loads(r["params"] or "{}")
        for k in (carry_on.CONTINUED, NEW_TAGS, runaway.KEY, *RULE_NOTES):  # about the dry run only
            params.pop(k, None)
        # Moves and trashing rules need the server's name typed out.
        if params.get("mode") == "move" or params.get("trash"):
            if wb.confirm_target != r["instance"]:
                return _err("confirm_target", 422)
            if params.get("trash"):
                params["confirm_trash"] = 1
        try:
            jid = create_job(
                conn,
                JobKind(r["kind"]),
                JobMode.LIVE,
                instance=r["instance"],
                rules_version=r["rules_version"],
                params=params,
                from_job=int(r["id"]),
                check=once,
            )
        except _AlreadyWritten:
            return _err("already_written", 409)
        except _Dismissed:
            return _err("dismissed", 409)
        with tx(conn):
            audit(conn, f"write.{r['kind']}", jid)
        return JSONResponse({"job": jid, "mode": "live"}, status_code=201)

    def post_undo(conn, request, body):  # noqa: ANN001, ANN202
        ub = UndoBody.model_validate(body)
        r = job_row(conn, _int(request, "id"))
        if r["kind"] == JobKind.MODEL_SWITCH.value:
            # Switching back is instant and database-only; the dry run is the preview.
            return model_routes.undo(conn, cfg, int(r["id"]), live=ub.live)
        if r["kind"] == JobKind.LEARN.value and r["mode"] == JobMode.LIVE.value:
            # Switching a learned tag's version back: database only, like a model switch.
            return learned_routes.undo(conn, int(r["id"]), live=ub.live)
        from ..undo import UNDO_KINDS

        if r["kind"] not in UNDO_KINDS or (r["mode"] != JobMode.LIVE.value):
            return _err("cannot_undo", 409)
        jid = create_job(
            conn,
            JobKind.UNDO,
            JobMode.LIVE if ub.live else JobMode.DRY_RUN,
            instance=r["instance"],
            params={"target": int(r["id"])},
        )
        with tx(conn):
            audit(conn, "undo.live" if ub.live else "undo.dry_run", jid)
        return JSONResponse({"job": jid, "mode": "live" if ub.live else "dry_run"}, status_code=201)

    def post_continue(conn, request, body):  # noqa: ANN001, ANN202
        cb = ContinueBody.model_validate(body)
        r = job_row(conn, _int(request, "id"))
        if carry_on.stopped(r):
            return _go_on(conn, r["id"], cb)
        if r["state"] != JobState.PAUSED.value:
            return _err("not_paused", 409)
        params = json.loads(r["params"] or "{}")
        # A batch of new uploads can go on this once without an answer.
        if not params.get("auto") and runaway.unanswered(conn, r):
            return _err("tags_unanswered", 409)
        if cb.confirm:
            params["confirm"] = 1
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET state = 'pending', pause_reason = NULL, params = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(params, sort_keys=True), utcnow(), r["id"]),
            )
            audit(conn, "continue.confirmed" if cb.confirm else "continue", r["id"])
        return JSONResponse({"job": r["id"], "state": "pending"})

    def _go_on(conn, jid: int, cb: ContinueBody):  # noqa: ANN001, ANN202
        """A job the operator stopped: on from where it was, if that still fits."""
        with tx(conn):
            # Read and queued in one go, so of two clicks only one counts.
            r = job_row(conn, jid)
            why = carry_on.refusal(conn, effective(cfg, conn), r)
            if why is not None:
                return _err(why, 409)
            j = views.job(conn, jid)
            if r["mode"] == JobMode.LIVE.value and (j["move"] or j["trash"]):
                if cb.confirm_target != r["instance"]:
                    return _err("confirm_target", 422)
            carry_on.go_on(conn, r)
            audit(conn, "continue.stopped", jid)
        return JSONResponse({"job": jid, "state": "pending"})

    def post_tag_answer(conn, request, body):  # noqa: ANN001, ANN202
        """What the operator says about a tag on nearly everything (tagging/runaway.py)."""
        ab = TagAnswerBody.model_validate(body)
        r = job_row(conn, _int(request, "id"))
        try:
            with tx(conn):
                runaway.answer(conn, r, ab.tag, ab.answer)
                audit(conn, f"tag_answer.{ab.answer.value if ab.answer else 'back'}", r["id"])
        except runaway.AnswerRefused as exc:
            return _err(exc.code, 409)
        return JSONResponse({"runaway": runaway.view(conn, r, cfg.rails.same_tag_ratio)})

    def post_stop(conn, request, body):  # noqa: ANN001, ANN202
        r = job_row(conn, _int(request, "id"))
        if r["state"] == JobState.RUNNING.value and views.worker(conn)["state"] == "running":
            # The worker stops it after the item it is on (see JobRunner).
            with tx(conn):
                ask_stop(conn, r["id"])
                audit(conn, "stop.running", r["id"])
            return JSONResponse({"job": r["id"], "state": "stopping"})
        stoppable = (JobState.PENDING.value, JobState.PAUSED.value, JobState.RUNNING.value)
        if r["state"] not in stoppable:
            return _err("not_stoppable", 409)
        with tx(conn):
            stop_now(conn, r, keep=carry_on.keeps_place(r))
            audit(conn, "stop", r["id"])
        return JSONResponse({"job": r["id"], "state": "stopped"})

    def post_dismiss(conn, request, body):  # noqa: ANN001, ANN202
        """Put a finished dry run aside without writing it, or take it back."""
        db = DismissBody.model_validate(body)
        with tx(conn):
            # Read and marked in one go, so it can't be written in between.
            r = job_row(conn, _int(request, "id"))
            if not can_dismiss(r):
                return _err("not_dismissable", 409)
            done = views.written_as(conn, r["id"])
            if db.dismissed and done and done["state"] != JobState.FAILED.value:
                return _err("already_written", 409)
            if db.dismissed != (r["dismissed_at"] is not None):
                dismiss(conn, r["id"], db.dismissed)
                audit(conn, "dismiss" if db.dismissed else "dismiss.back", r["id"])
        return JSONResponse({"job": r["id"], "dismissed": db.dismissed})

    def post_delete(conn, request, body):  # noqa: ANN001, ANN202
        """Delete a transfer's dry run for good. Real runs are never deleted here."""
        with tx(conn):
            # Read and deleted in one go, so it can't be written in between.
            r = job_row(conn, _int(request, "id"))
            if not clear.can_delete(r):
                return _err("not_deletable", 409)
            if clear.in_use(conn, r["id"]):
                return _err("delete_in_use", 409)
            clear.delete_job(conn, r["id"])
            audit(conn, "delete.transfer", r["id"])
        return JSONResponse({"job": r["id"], "deleted": True})

    # -- rules editor (see rules/edit.py) ---------------------------------------

    def post_rules_check(conn, request, body):  # noqa: ANN001, ANN202
        from ..rules import edit

        res = edit.check(effective(cfg, conn), body)
        res.pop("_rules", None)
        return JSONResponse(res)

    def post_rules(conn, request, body):  # noqa: ANN001, ANN202
        # Save, then straight into a dry run on the chosen server.
        from ..rules import edit
        from ..rules.job import run_version

        instance = body.pop("instance", None)
        if not isinstance(instance, str):
            return _err("invalid", 422)
        effective(cfg, conn).instance(instance)  # KeyError -> 404
        try:
            save_id = edit.save(conn, effective(cfg, conn), body)
        except edit.EditRefused as exc:
            if exc.problems:
                return JSONResponse({"error": exc.code, "problems": exc.problems}, status_code=422)
            return _err(exc.code, 409)
        with tx(conn):
            ensure_row(conn, instance)
        jid = create_job(
            conn,
            JobKind.REORGANIZE,
            JobMode.DRY_RUN,
            instance=instance,
            rules_version=run_version(conn, cfg.rules.file, instance=instance),
        )
        edit.link_job(conn, save_id, jid)
        with tx(conn):
            audit(conn, "create.reorganize", jid)
        return JSONResponse({"save": save_id, "job": jid, "mode": "dry_run"}, status_code=201)

    def post_rules_undo(conn, request, body):  # noqa: ANN001, ANN202
        from ..rules import edit

        try:
            new_id = edit.undo(conn, cfg, _int(request, "id"))
        except edit.EditRefused as exc:
            return _err(exc.code, 409)
        return JSONResponse({"undone": _int(request, "id"), "save": new_id})

    routes = [
        Route("/api/status", endpoint(get_status)),
        Route("/api/jobs", endpoint(get_jobs)),
        Route("/api/jobs", endpoint(post_job), methods=["POST"]),
        Route("/api/steps", endpoint(get_steps)),
        Route("/api/steps", endpoint(post_steps), methods=["POST"]),
        Route("/api/jobs/{id}", endpoint(get_job)),
        Route("/api/jobs/{id}/plan", endpoint(get_plan)),
        Route("/api/jobs/{id}/write", endpoint(post_write), methods=["POST"]),
        Route("/api/jobs/{id}/undo", endpoint(post_undo), methods=["POST"]),
        Route("/api/jobs/{id}/tag-answer", endpoint(post_tag_answer), methods=["POST"]),
        Route("/api/jobs/{id}/continue", endpoint(post_continue), methods=["POST"]),
        Route("/api/jobs/{id}/stop", endpoint(post_stop), methods=["POST"]),
        Route("/api/jobs/{id}/dismiss", endpoint(post_dismiss), methods=["POST"]),
        Route("/api/jobs/{id}/delete", endpoint(post_delete), methods=["POST"]),
        Route("/api/history", endpoint(get_history)),
        Route("/api/models", endpoint(get_models)),
        Route("/api/rules", endpoint(get_rules)),
        Route("/api/rules", endpoint(post_rules), methods=["POST"]),
        Route("/api/rules/check", endpoint(post_rules_check), methods=["POST"]),
        Route("/api/rules/saves/{id}/undo", endpoint(post_rules_undo), methods=["POST"]),
        Route("/api/pause", endpoint(post_pause), methods=["POST"]),
        Route("/api/resume", endpoint(post_resume), methods=["POST"]),
        Route("/api/effort", endpoint(post_effort), methods=["POST"]),
        Route("/api/models-at-once", endpoint(post_models_at_once), methods=["POST"]),
        *model_routes.routes(cfg, endpoint),
        *auth_routes.routes(cfg, public, endpoint),
        *server_routes.routes(cfg, endpoint),
        *account_routes.routes(cfg, endpoint),
        *autotag_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *text_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *judge_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *notify_routes.routes(cfg, endpoint),
        *learned_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *leave_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *clear_routes.routes(endpoint),
        *transfer_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *dup_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *ai_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *mcp.routes(cfg, db),  # AI apps, with their own keys: never the page's session
        *check_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *mapping_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
        *photo_routes.routes(cfg, endpoint, servers=lambda conn: effective(cfg, conn)),
    ]
    if WEB_DIR.is_dir():
        from starlette.staticfiles import StaticFiles

        # The same page, at an address of its own for the sake of its headers.
        routes.append(Route(oauth.PAGE, lambda _: FileResponse(WEB_DIR / "index.html")))
        routes.append(Mount("/", StaticFiles(directory=WEB_DIR, html=True)))
    return Starlette(routes=routes, middleware=[Middleware(SecurityHeaders)])
