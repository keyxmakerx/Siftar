"""An in-memory Immich for tests, with fault injection and a privacy canary.

Every asset carries the canary string in its file name, path, description and
EXIF, and every injected error body carries it too. Tests then assert the
canary never reaches a log line, a metric, a report, an exception message or
the database file.

It plugs into httpx as a transport, so the real client code runs unchanged.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

CANARY = "CANARY-7f3a9e"


def _asset(i: int, kind: str) -> dict[str, Any]:
    aid = str(uuid.UUID(int=0x5F7E_0000_0000_4000_8000_0000_0000_0000 + i))
    return {
        "id": aid,
        "type": kind,
        "ownerId": MockImmich.OWNER_ID,
        "originalFileName": f"{CANARY}-{i:05d}.jpg",
        "originalPath": f"/library/{CANARY}/upload/{CANARY}-{i:05d}.jpg",
        "description": f"{CANARY} caption {i}",
        "checksum": "AAAA",
        "createdAt": "2026-01-01T00:00:00.000Z",
        "updatedAt": "2026-01-02T00:00:00.000Z",
        "fileCreatedAt": "2026-01-01T00:00:00.000Z",
        "fileModifiedAt": "2026-01-01T00:00:00.000Z",
        "localDateTime": "2026-01-01T00:00:00.000Z",
        "isFavorite": False,
        "isArchived": False,
        "isTrashed": False,
        "isOffline": False,
        "visibility": "timeline",
        "exifInfo": {"description": CANARY, "city": CANARY, "make": CANARY},
        "tags": [{"id": str(uuid.uuid4()), "name": CANARY, "value": f"{CANARY}/tag"}],
    }


@dataclass
class MockImmich:
    OWNER_ID = "0b0b0b0b-0000-4000-8000-000000000001"

    n_images: int = 10
    n_videos: int = 0
    version: tuple[int, int, int] = (2, 5, 0)
    owner_id: str = OWNER_ID
    permissions: list[str] = field(default_factory=lambda: ["asset.read", "tag.asset"])
    api_key: str = "test-key"
    cursor_paging: bool = False

    # Fault injection
    down: bool = False
    timeout: bool = False
    asset_status: dict[str, int] = field(default_factory=dict)
    next_statuses: list[int] = field(default_factory=list)
    garbage_search: bool = False
    hook: Callable[[httpx.Request], httpx.Response | None] | None = None

    calls: int = 0

    def __post_init__(self) -> None:
        self.assets: list[dict[str, Any]] = [_asset(i, "IMAGE") for i in range(self.n_images)] + [
            _asset(self.n_images + i, "VIDEO") for i in range(self.n_videos)
        ]

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def asset_ids(self) -> list[str]:
        return [a["id"] for a in self.assets]

    # -- handler ----------------------------------------------------------

    def _err(self, status: int) -> httpx.Response:
        # Error bodies echo content, as real servers sometimes do.
        body = {"message": f"error on {CANARY}.jpg at /library/{CANARY}", "statusCode": status}
        return httpx.Response(status, json=body)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.down:
            raise httpx.ConnectError(f"refused {CANARY}", request=request)
        if self.timeout:
            raise httpx.ReadTimeout(f"timeout {CANARY}", request=request)
        if self.hook is not None:
            r = self.hook(request)
            if r is not None:
                return r
        if self.next_statuses:
            return self._err(self.next_statuses.pop(0))
        if request.headers.get("x-api-key") != self.api_key:
            return self._err(401)

        path = request.url.path
        method = request.method
        if method == "GET" and path == "/api/server/ping":
            return httpx.Response(200, json={"res": "pong"})
        if method == "GET" and path == "/api/server/version":
            major, minor, patch = self.version
            return httpx.Response(
                200,
                json={
                    "major": major,
                    "minor": minor,
                    "patch": patch,
                    "prerelease": None,
                    "featureLevel": 1,
                },
            )
        if method == "GET" and path == "/api/users/me":
            return httpx.Response(
                200,
                json={"id": self.owner_id, "email": f"{CANARY}@example.invalid", "name": CANARY},
            )
        if method == "GET" and path == "/api/api-keys/me":
            return httpx.Response(
                200,
                json={"id": str(uuid.uuid4()), "name": CANARY, "permissions": self.permissions},
            )
        if method == "POST" and path == "/api/search/metadata":
            if self.garbage_search:
                return httpx.Response(200, content=f"<html>{CANARY}</html>".encode())
            return self._search(json.loads(request.content or b"{}"))
        m = re.fullmatch(r"/api/assets/([0-9a-f-]{36})", path)
        if method == "GET" and m:
            aid = m.group(1)
            if aid in self.asset_status:
                return self._err(self.asset_status[aid])
            for a in self.assets:
                if a["id"] == aid:
                    return httpx.Response(200, json=a)
            return self._err(404)
        return self._err(404)

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        size = int(body.get("size", 250))
        if self.cursor_paging:
            start = int(body.get("cursor") or 0)
        else:
            start = (int(body.get("page") or 1) - 1) * size
        items = self.assets[start : start + size]
        more = start + size < len(self.assets)
        page: dict[str, Any] = {"count": len(items), "items": items, "facets": []}
        if self.cursor_paging:
            page["nextCursor"] = str(start + size) if more else None
            page["nextPage"] = None
        else:
            page["nextPage"] = str(start // size + 2) if more else None
            page["nextCursor"] = None
        return httpx.Response(200, json={"albums": {"items": []}, "assets": page})
