"""API routes for Settings > AI access (see ai/).

All need the page's own full session; an AI app's key never works here. What
gives an app more asks for the password again. A new key is in the answer of
``POST /api/ai/connections`` once and never again. Names of connections and
hidden tags, and the reasons AI apps give, are returned to the page and never
logged or audited.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..ai import changes, names, oauth, store
from ..ai.hidden import TAG_MAX, Scope
from ..ai.permissions import Permission, Setting, read
from ..ai.store import MAX_HIDDEN, AiRefused, Answer
from ..auth.store import AuthRefused, require_password
from ..config import Config
from . import auth_routes


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    password: str | None = Field(None, max_length=1024)


class SwitchBody(_Body):
    on: bool


class ConnectBody(_Body):
    name: str = Field(min_length=1, max_length=200)
    instance: str = Field(min_length=1, max_length=64)
    permissions: dict[Permission, Setting]
    signs_in: bool = False


class LinkBody(_Body):
    """What the app asked for at /oauth/authorize, as the page passes it on.
    Checked again from scratch here."""

    client_id: str = Field("", max_length=200)
    redirect_uri: str = Field("", max_length=2000)
    response_type: str = Field("", max_length=100)
    code_challenge: str = Field("", max_length=200)
    code_challenge_method: str = Field("", max_length=20)
    resource: str = Field("", max_length=2000)
    state: str = Field("", max_length=4096)

    def link(self) -> oauth.Link:
        return oauth.Link(**self.model_dump(exclude={"password"}))


class PermissionsBody(_Body):
    permissions: dict[Permission, Setting] = Field(min_length=1)


class AnswerBody(_Body):
    answer: Answer


class ChangeBody(_Body):
    yes: bool


_Ids = Annotated[list[int], Field(min_length=1, max_length=MAX_HIDDEN)]
_Tag = Annotated[str, Field(min_length=1, max_length=TAG_MAX)]


class AnswersBody(AnswerBody):
    """One answer to several requests: the ones the page showed."""

    ids: _Ids


class ChangesBody(ChangeBody):
    ids: _Ids


class ShowBody(_Body):
    ids: _Ids


class HideBody(_Body):
    tag: _Tag | None = None
    tags: list[_Tag] = Field(default_factory=list, max_length=MAX_HIDDEN)
    scope: Scope = Scope.ITEMS

    @model_validator(mode="after")
    def _one_way(self) -> HideBody:
        if (self.tag is None) == (not self.tags):
            raise ValueError("give either tag or tags")
        return self


def routes(
    cfg: Config,
    endpoint: Callable[[Callable[..., Any]], Any],
    *,
    servers: Callable[[Any], Config],
) -> list[Route]:
    def guarded(fn: Callable[..., JSONResponse]) -> Callable[[Request], Any]:
        def run(conn, request, body):  # noqa: ANN001, ANN202
            try:
                return fn(conn, request, body)
            except AiRefused as exc:
                status = 401 if exc.code == "password_needed" else 409
                return JSONResponse({"error": exc.code}, status_code=status)
            except AuthRefused as exc:
                status = auth_routes.STATUS.get(exc.code, 400)
                return JSONResponse({"error": exc.code}, status_code=status)

        return endpoint(run)

    def _id(request: Request) -> int:
        try:
            return int(request.path_params["id"])
        except ValueError:
            raise KeyError("id") from None

    def shown(conn: sqlite3.Connection, status: int = 200) -> JSONResponse:
        return JSONResponse(view(conn), status_code=status)

    def view(conn: sqlite3.Connection) -> dict[str, Any]:
        eff = servers(conn)
        return {
            **store.view(conn),
            "changes": changes.view(conn, cfg),
            "servers": [i.name for i in eff.instances],
            "public_url": cfg.api.public_url,
            "can_sign_in": oauth.issuer(cfg) is not None,
        }

    def get_view(conn, request, body):  # noqa: ANN001, ANN202
        return shown(conn)

    def get_preview(conn, request, body):  # noqa: ANN001, ANN202
        """Exactly the names an app with every permission would get."""
        inst = request.query_params.get("instance", "")
        servers(conn).instance(inst)  # KeyError -> 404
        return JSONResponse(
            {
                "tags": [names.clean(t) for t in names.tags(conn, cfg, inst)],
                "albums": [names.clean(t) for t in names.albums(conn, cfg, inst)],
            }
        )

    def post_switch(conn, request, body):  # noqa: ANN001, ANN202
        b = SwitchBody.model_validate(body)
        if b.on:
            require_password(conn, b.password)
        store.set_enabled(conn, b.on)
        return shown(conn)

    def post_connect(conn, request, body):  # noqa: ANN001, ANN202
        b = ConnectBody.model_validate(body)
        servers(conn).instance(b.instance)  # KeyError -> 404
        if b.signs_in and oauth.issuer(cfg) is None:
            raise AiRefused("ai_needs_https")
        require_password(conn, b.password)
        cid, key = store.create(conn, b.name, b.instance, b.permissions, signs_in=b.signs_in)
        out = {**view(conn), "connection": cid}
        return JSONResponse(out if b.signs_in else {**out, "key": key}, status_code=201)

    def post_link_open(conn, request, body):  # noqa: ANN001, ANN202
        b = _Body.model_validate(body)
        if oauth.issuer(cfg) is None:
            raise AiRefused("ai_needs_https")
        require_password(conn, b.password)
        oauth.open_window(conn, _id(request))
        return shown(conn)

    def linking(fn):  # noqa: ANN001, ANN202
        """An app's request to be linked. What it got wrong goes back to it."""

        def run(conn, request, body):  # noqa: ANN001, ANN202
            b = LinkBody.model_validate(body)
            try:
                return JSONResponse(fn(conn, b, oauth.check(conn, cfg, b.link())))
            except oauth.LinkRefused as exc:
                return JSONResponse({"go": oauth.back(cfg, b.link(), error=exc.code)})

        return run

    def link_look(conn, b, r):  # noqa: ANN001, ANN202
        """What the page asks the operator, from Siftar's own records."""
        return {
            "name": r["name"],
            "instance": r["instance"],
            "permissions": {p.value: s.value for p, s in read(r["permissions"]).items()},
            "to": urlsplit(oauth.REDIRECT).hostname,
        }

    def link_allow(conn, b, r):  # noqa: ANN001, ANN202
        require_password(conn, b.password)
        return {"go": oauth.allow(conn, cfg, b.link())}

    def link_deny(conn, b, r):  # noqa: ANN001, ANN202
        return {"go": oauth.back(cfg, b.link(), error="access_denied")}

    def post_permissions(conn, request, body):  # noqa: ANN001, ANN202
        b = PermissionsBody.model_validate(body)
        wider = store.is_wider(conn, _id(request), b.permissions)
        if wider:
            require_password(conn, b.password)
        store.set_permissions(conn, _id(request), b.permissions, may_widen=wider)
        return shown(conn)

    def post_revoke(conn, request, body):  # noqa: ANN001, ANN202
        _Body.model_validate(body)
        store.revoke(conn, _id(request))
        return shown(conn)

    def post_answer(conn, request, body):  # noqa: ANN001, ANN202
        b = AnswerBody.model_validate(body)
        store.request(conn, _id(request))  # KeyError -> 404
        if b.answer is Answer.ALWAYS:
            require_password(conn, b.password)
        store.answer(conn, _id(request), b.answer)
        return shown(conn)

    def each(conn, ids, fn) -> JSONResponse:  # noqa: ANN001
        """Do it for every id. One that is gone or refused doesn't stop the rest."""
        done = 0
        for i in dict.fromkeys(ids):
            try:
                fn(i)
            except (KeyError, AiRefused):
                continue
            done += 1
        return JSONResponse({**view(conn), "done": done, "left": len(set(ids)) - done})

    def post_answers(conn, request, body):  # noqa: ANN001, ANN202
        b = AnswersBody.model_validate(body)
        if b.answer is Answer.ALWAYS:
            require_password(conn, b.password)

        def one(i: int) -> None:
            r = store.request(conn, i)
            if b.answer is not Answer.DENY and r["permission"] == Permission.OWN_NAMES.value:
                raise AiRefused("ai_not_allowed")  # always answered by itself
            store.answer(conn, i, b.answer)

        return each(conn, b.ids, one)

    def post_changes(conn, request, body):  # noqa: ANN001, ANN202
        b = ChangesBody.model_validate(body)
        return each(conn, b.ids, lambda i: changes.answer(conn, cfg, i, b.yes))

    def post_change(conn, request, body):  # noqa: ANN001, ANN202
        """The answer to one change, for exactly what the page showed."""
        b = ChangeBody.model_validate(body)
        changes.answer(conn, cfg, _id(request), b.yes)
        return shown(conn)

    def post_change_undo(conn, request, body):  # noqa: ANN001, ANN202
        _Body.model_validate(body)
        changes.undo_merge(conn, _id(request))
        return shown(conn)

    def post_hide(conn, request, body):  # noqa: ANN001, ANN202
        b = HideBody.model_validate(body)
        if b.password is not None:
            require_password(conn, b.password)
        store.hide(conn, b.tags or [b.tag or ""], b.scope, may_show=b.password is not None)
        return shown(conn)

    def post_show(conn, request, body):  # noqa: ANN001, ANN202
        b = _Body.model_validate(body)
        require_password(conn, b.password)
        store.show(conn, [_id(request)])
        return shown(conn)

    def post_show_many(conn, request, body):  # noqa: ANN001, ANN202
        b = ShowBody.model_validate(body)
        require_password(conn, b.password)
        store.show(conn, dict.fromkeys(b.ids))
        return shown(conn)

    return [
        Route("/api/ai", guarded(get_view)),
        Route("/api/ai", guarded(post_switch), methods=["POST"]),
        Route("/api/ai/preview", guarded(get_preview)),
        Route("/api/ai/connections", guarded(post_connect), methods=["POST"]),
        Route("/api/ai/connections/{id}/permissions", guarded(post_permissions), methods=["POST"]),
        Route("/api/ai/connections/{id}/disconnect", guarded(post_revoke), methods=["POST"]),
        Route("/api/ai/connections/{id}/link", guarded(post_link_open), methods=["POST"]),
        Route("/api/ai/oauth/look", guarded(linking(link_look)), methods=["POST"]),
        Route("/api/ai/oauth/allow", guarded(linking(link_allow)), methods=["POST"]),
        Route("/api/ai/oauth/deny", guarded(linking(link_deny)), methods=["POST"]),
        Route("/api/ai/requests", guarded(post_answers), methods=["POST"]),
        Route("/api/ai/changes", guarded(post_changes), methods=["POST"]),
        Route("/api/ai/hidden/show", guarded(post_show_many), methods=["POST"]),
        Route("/api/ai/requests/{id}", guarded(post_answer), methods=["POST"]),
        Route("/api/ai/changes/{id}", guarded(post_change), methods=["POST"]),
        Route("/api/ai/changes/{id}/undo", guarded(post_change_undo), methods=["POST"]),
        Route("/api/ai/hidden", guarded(post_hide), methods=["POST"]),
        Route("/api/ai/hidden/{id}/show", guarded(post_show), methods=["POST"]),
    ]
