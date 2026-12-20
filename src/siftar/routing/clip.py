"""A small client for Immich's machine-learning service: CLIP embeddings only.

Immich does not publish the embeddings it keeps, so Siftar asks the same ML
service Immich uses (``ml_url`` on the server's settings) to embed a picture
or a sentence with the same CLIP model. That needs no Immich API key and so
no new key permissions. The ML service is shared with Immich: Siftar sends
one request at a time per job.

Pictures are decoded and re-encoded here before they are sent (a v1 lesson:
one corrupt preview made the service answer 500, which looked like an
outage). A 4xx about one picture is that picture's fault; a 5xx is a service
fault, and the job runner turns a 5xx that repeats on one picture while the
service answers ``/ping`` into that picture's fault.

Embeddings are used and dropped; they are never stored or logged.
"""

from __future__ import annotations

import io
import json
from typing import Any

import httpx

from ..failures import AssetFault, ErrorCode, FaultClass, ServiceFault, SiftarError, classify
from ..health import CircuitBreaker
from ..immich.client import BusyError
from ..scoring.imaging import decode

MAX_DIM = 4096
SEND_PX = 448  # CLIP models take 224 to 384 pixels; this is plenty and keeps uploads small


def reencode(data: bytes) -> bytes:
    """Decode (with the usual guards) and write a fresh JPEG, in memory."""
    img = decode(data, target=SEND_PX)
    img.thumbnail((SEND_PX, SEND_PX))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _vector(raw: Any) -> list[float]:
    """The service answers a JSON list, or (newer versions) a list inside a string."""
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, list) or not raw or len(raw) > MAX_DIM:
        raise ValueError("embedding")
    return [float(x) for x in raw]


class MlClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        breaker: CircuitBreaker,
        *,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            follow_redirects=False,
        )
        self.model = model
        self.breaker = breaker

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> MlClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _call(self, kind: str, *, asset_scoped: bool, **send: Any) -> list[float]:
        if not self.breaker.allow():
            raise BusyError()
        entries = json.dumps({"clip": {kind: {"modelName": self.model}}})
        try:
            resp = self._http.post(
                "/predict",
                data={"entries": entries, **send.get("data", {})},
                files=send.get("files"),
            )
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:  # noqa: BLE001 - classified below
            fault, code = classify(exc, asset_scoped=asset_scoped)
            if fault is FaultClass.SERVICE:
                self.breaker.failure()
                raise ServiceFault(code) from None
            self.breaker.success()  # it answered: not an outage
            # A refused text request (say, a model name the service doesn't know) is a
            # settings problem: the job stops with the code.
            raise (AssetFault(code) if asset_scoped else SiftarError(code)) from None
        try:
            vec = _vector(body.get("clip") if isinstance(body, dict) else None)
        except (ValueError, TypeError):
            self.breaker.success()
            code = ErrorCode.BAD_RESPONSE
            raise (AssetFault(code) if asset_scoped else ServiceFault(code)) from None
        self.breaker.success()
        return vec

    def ping(self) -> None:
        try:
            resp = self._http.get("/ping")
            resp.raise_for_status()
        except httpx.HTTPError:
            raise ServiceFault(ErrorCode.CONNECT) from None

    def embed_image(self, data: bytes) -> list[float]:
        jpeg = reencode(data)
        return self._call(
            "visual", asset_scoped=True, files={"image": ("image.jpg", jpeg, "image/jpeg")}
        )

    def embed_text(self, text: str) -> list[float]:
        # Sent as a multipart form field, as Immich itself sends it.
        return self._call("textual", asset_scoped=False, files={"text": (None, text.encode())})
