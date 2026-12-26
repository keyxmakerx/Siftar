"""API routes for Settings > Danger zone (see clear.py).

Reading says what each clear would remove, as counts. Asking only leaves a note
for the worker, and clearing everything asks for the password again. Signed-in
page only: AI apps have no way here. Refusals are 409 with a code from
``clear.Refused``.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import clear
from ..auth.store import AuthRefused, require_password
from . import auth_routes, views


class ClearBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: clear.What
    password: str | None = Field(None, max_length=1024)


def routes(endpoint: Callable) -> list[Route]:
    def get_clear(conn, request, body):  # noqa: ANN001, ANN202
        return JSONResponse(clear.view(conn))

    def post_clear(conn, request, body):  # noqa: ANN001, ANN202
        b = ClearBody.model_validate(body)
        try:
            if b.what is clear.What.EVERYTHING:
                require_password(conn, b.password)
            clear.ask(conn, b.what, worker=views.worker(conn)["state"])
        except AuthRefused as exc:
            status = auth_routes.STATUS.get(exc.code, 400)
            return JSONResponse({"error": exc.code}, status_code=status)
        except clear.ClearRefused as exc:
            return JSONResponse({"error": exc.reason.value}, status_code=409)
        return JSONResponse(clear.view(conn), status_code=202)

    return [
        Route("/api/clear", endpoint(get_clear), methods=["GET"]),
        Route("/api/clear", endpoint(post_clear), methods=["POST"]),
    ]
