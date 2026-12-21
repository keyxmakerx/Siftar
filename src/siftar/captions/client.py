"""Talk to the captioning model over the shared unix socket.

One picture at a time. The prompt is fixed here in the code; the answer goes
straight back to the job and is never logged.
"""

from __future__ import annotations

import base64
from pathlib import Path

import httpx

from ..failures import AssetFault, ErrorCode
from ..rails import PauseReason, RailTripped
from .lease import SOCK

PROMPT = (
    "Describe this picture in one or two short, plain sentences."
    " Say only what can be seen. Do not guess names."
)


class CaptionError(AssetFault):
    """An answer that can't be used. The picture is tried again later."""

    code = ErrorCode.MODEL_OUTPUT


class CaptionClient:
    def __init__(
        self,
        run_dir: Path,
        *,
        timeout_s: float = 180.0,
        max_tokens: int = 120,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.max_tokens = max_tokens
        self._http = httpx.Client(
            transport=transport or httpx.HTTPTransport(uds=str(run_dir / SOCK)),
            base_url="http://captioner",
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            trust_env=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> CaptionClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def healthy(self) -> bool:
        try:
            return self._http.get("/health").status_code == 200
        except httpx.HTTPError:
            return False

    def caption(self, jpeg: bytes) -> str:
        url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": url}},
                        {"type": "text", "text": PROMPT},
                    ],
                }
            ],
            "max_tokens": self.max_tokens,
            "temperature": 0,
            "stream": False,
        }
        try:
            r = self._http.post("/v1/chat/completions", json=body)
        except httpx.HTTPError:
            # The captioner went away (crashed, or its lease ended): the job
            # waits for it instead of marking pictures as failed.
            raise RailTripped(PauseReason.CAPTIONER_NOT_READY) from None
        if r.status_code >= 500 or r.status_code == 503:
            raise RailTripped(PauseReason.CAPTIONER_NOT_READY)
        if r.status_code != 200:
            raise CaptionError()
        try:
            text = r.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise CaptionError() from None
        if not isinstance(text, str):
            raise CaptionError()
        return text
