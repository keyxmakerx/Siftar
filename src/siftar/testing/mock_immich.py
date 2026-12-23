"""An in-memory Immich for tests, with fault injection and a privacy canary.

Every asset carries the canary string in its file name, path, description and
EXIF, and every injected error body carries it too. Tests then assert the
canary never reaches a log line, a metric, a report, an exception message or
the database file.

It plugs into httpx as a transport, so the real client code runs unchanged.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import HTTP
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
        "exifInfo": {
            "description": CANARY,
            "city": CANARY,
            "make": CANARY,
            "rating": None,
            "dateTimeOriginal": "2026-01-01T00:00:00.000Z",
        },
        "tags": [dict(USER_TAG)],
        "stack": None,
    }


USER_ALBUM_ID = "a1b00000-0000-4000-8000-00000000aaaa"

# A tag the user made themselves, on every asset. Siftar must never read its
# name, store it or remove it.
USER_TAG = {
    "id": "7a6a0000-0000-4000-8000-00000000aaaa",
    "name": "tag",
    "value": f"{CANARY}/tag",
    "parentId": None,
}


def _when(iso: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


@dataclass
class MockImmich:
    OWNER_ID = "0b0b0b0b-0000-4000-8000-000000000001"

    n_images: int = 10
    n_videos: int = 0
    version: tuple[int, int, int] = (2, 5, 0)
    owner_id: str = OWNER_ID
    permissions: list[str] = field(
        default_factory=lambda: ["asset.read", "tag.read", "tag.create", "tag.asset"]
    )
    api_key: str = "test-key"
    cursor_paging: bool = False

    # Fault injection
    down: bool = False
    timeout: bool = False
    asset_status: dict[str, int] = field(default_factory=dict)
    tag_write_status: dict[str, int] = field(default_factory=dict)  # asset id -> status
    previews: dict[str, bytes] = field(default_factory=dict)  # override generated previews
    videos: dict[str, bytes] = field(default_factory=dict)  # playback bytes per video asset
    next_statuses: list[int] = field(default_factory=list)
    garbage_search: bool = False
    free_bytes: int = 500 * 1024**3
    corrupt_originals: set[str] = field(default_factory=set)  # downloads that come back damaged
    upload_status: int | None = None  # fail every upload with this status
    hook: Callable[[httpx.Request], httpx.Response | None] | None = None
    people_told: bool = True  # answers name the people on an item, with birthdays
    server_ocr: bool = False  # what /server/features says about Immich's own OCR

    calls: int = 0
    writes: int = 0

    def __post_init__(self) -> None:
        self.assets: list[dict[str, Any]] = [_asset(i, "IMAGE") for i in range(self.n_images)] + [
            _asset(self.n_images + i, "VIDEO") for i in range(self.n_videos)
        ]
        self.tags: dict[str, dict[str, Any]] = {
            USER_TAG["id"]: dict(USER_TAG),
            "7a6a0000-0000-4000-8000-00000000aaab": {
                "id": "7a6a0000-0000-4000-8000-00000000aaab",
                "name": CANARY,
                "value": CANARY,
                "parentId": None,
            },
        }
        self.tags[USER_TAG["id"]]["parentId"] = "7a6a0000-0000-4000-8000-00000000aaab"
        self._by_id = {a["id"]: a for a in self.assets}
        # A user's own album, holding every asset. Siftar must never touch it.
        self.albums: dict[str, dict[str, Any]] = {
            USER_ALBUM_ID: {"id": USER_ALBUM_ID, "albumName": CANARY, "assets": set(self._by_id)}
        }
        # Stacks: id -> asset ids, the first one on top.
        self.stacks: dict[str, list[str]] = {}
        for a in self.assets:
            if a["type"] == "VIDEO":
                a["duration"] = 5000 if self.version[0] >= 3 else "0:00:05.00000"
        # Immich's own duplicate groups (lists of asset ids), set by tests.
        self.duplicate_groups: list[list[str]] = []

    def _owner(self, user_id: str, people: bool = False) -> dict[str, Any]:
        """How an album names its owner: v3 moved it into the album's users.
        ``people``: it is shared with someone."""
        other = {"user": {"id": str(uuid.uuid4()), "name": CANARY}, "role": "editor"}
        others = [other] if people else []
        if self.version[0] < 3:
            return {"ownerId": user_id, "albumUsers": others}
        return {"albumUsers": [{"user": {"id": user_id, "name": CANARY}, "role": "owner"}, *others]}

    def person(self, asset_ids: list[str], *, born: str | None = None) -> str:
        """Someone the user named in Immich, on these items."""
        pid = str(uuid.uuid4())
        for a in asset_ids:
            self._by_id[a].setdefault("_people", []).append(
                {"id": pid, "name": f"{CANARY} person", "birthDate": born, "isHidden": False}
            )
        return pid

    def shot(self, asset_id: str, *, day: str | None = None, **exif: str | None) -> None:
        """Where, when and with what an item was taken (tests)."""
        a = self._by_id[asset_id]
        a["exifInfo"].update(exif)
        if day is not None:
            a["localDateTime"] = f"{day}T23:30:00.000Z"

    def unread(self, asset_id: str, yes: bool = True) -> None:
        """Immich has stored the file but not read it yet: no details, no people."""
        ex = self._by_id[asset_id]["exifInfo"]
        for k in ("city", "make"):
            ex[k] = None if yes else CANARY
        ex["dateTimeOriginal"] = None if yes else "2026-01-01T00:00:00.000Z"

    def user_album(self, asset_ids: list[str], *, owner: str | None = None) -> str:
        """An album the user made (tests), named with the canary."""
        aid = str(uuid.uuid4())
        self.albums[aid] = {
            "id": aid,
            "albumName": CANARY,
            "assets": set(asset_ids),
            "ownerId": owner or self.owner_id,
        }
        return aid

    def stack(self, asset_ids: list[str]) -> str:
        """Make a stack, as Immich does (also used by tests for a user's own stack)."""
        sid = str(uuid.uuid4())
        self.stacks[sid] = list(asset_ids)
        for aid in asset_ids:
            self._by_id[aid]["stack"] = {
                "id": sid,
                "primaryAssetId": asset_ids[0],
                "assetCount": len(asset_ids),
            }
        return sid

    def unstack(self, stack_id: str) -> None:
        for aid in self.stacks.pop(stack_id):
            self._by_id[aid]["stack"] = None

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def add_uploads(self, n: int, *, kind: str = "IMAGE", updated_at: str) -> list[str]:
        """New items, as if just uploaded (test helper). Their previews are generated."""
        out = []
        for _ in range(n):
            a = _asset(len(self.assets), kind)
            a["updatedAt"] = updated_at
            a["tags"] = []
            self.assets.append(a)
            self._by_id[a["id"]] = a
            out.append(a["id"])
        return out

    def touch(self, asset_id: str, updated_at: str, *, new_file: bool = False) -> None:
        """Change an item's updatedAt; with new_file, also its file (and checksum)."""
        a = self._by_id[asset_id]
        a["updatedAt"] = updated_at
        if new_file:
            self._fill(a)
            a["checksum"] = base64.b64encode(hashlib.sha1(updated_at.encode()).digest()).decode()  # noqa: S324

    def description(self, asset_id: str) -> str:
        return str(self._by_id[asset_id]["exifInfo"].get("description") or "")

    def set_description(self, asset_id: str, text: str) -> None:
        self._by_id[asset_id]["exifInfo"]["description"] = text

    def asset_ids(self) -> list[str]:
        return [a["id"] for a in self.assets]

    def preview_bytes(self, asset_id: str) -> bytes:
        """A generated picture (flat colour blocks), with the canary in its metadata."""
        if asset_id in self.previews:
            return self.previews[asset_id]
        import io

        from PIL import Image

        i = self.asset_ids().index(asset_id)
        img = Image.new("RGB", (320, 240), ((i * 40) % 256, (i * 90) % 256, (i * 150) % 256))
        img.paste((255 - (i * 40) % 256, 128, 64), (0, 0, 160, 120))
        buf = io.BytesIO()
        exif = Image.Exif()
        exif[0x010E] = CANARY  # ImageDescription
        img.save(buf, "JPEG", quality=85, exif=exif, comment=CANARY.encode())
        return buf.getvalue()

    def original_bytes(self, asset_id: str) -> bytes:
        a = self._by_id[asset_id]
        if "_data" in a:
            return a["_data"]
        if a["type"] == "VIDEO":
            return self.videos.get(asset_id, b"video-" + asset_id.encode())
        return self.preview_bytes(asset_id)

    def _fill(self, a: dict[str, Any], *, people: bool = False) -> dict[str, Any]:
        """Real checksum and size, worked out when first asked for."""
        if a.get("checksum") == "AAAA":
            data = self.original_bytes(a["id"])
            a["checksum"] = base64.b64encode(hashlib.sha1(data).digest()).decode()  # noqa: S324
            a["exifInfo"]["fileSizeInByte"] = len(data)
        out = {k: v for k, v in a.items() if not k.startswith("_")}
        if people and self.people_told:
            out["people"] = a.get("_people", [])
        return out

    def by_checksum(self, checksum: str) -> dict[str, Any] | None:
        for a in self.assets:
            if self._fill(a)["checksum"] == checksum:
                return a
        return None

    def _upload(self, request: httpx.Request) -> httpx.Response:
        if self.upload_status is not None:
            return self._err(self.upload_status)
        head = f"content-type: {request.headers['content-type']}\r\n\r\n".encode()
        msg = BytesParser(policy=HTTP).parsebytes(head + request.content)
        fields: dict[str, Any] = {}
        data = b""
        name = ""
        for part in msg.iter_parts():
            key = part.get_param("name", header="content-disposition")
            if key == "assetData":
                data = part.get_payload(decode=True) or b""
                name = part.get_filename() or ""
            else:
                fields[key] = part.get_content().strip()
        for k in ("deviceAssetId", "deviceId", "fileCreatedAt", "fileModifiedAt"):
            if not fields.get(k):
                return self._err(400)
        checksum = base64.b64encode(hashlib.sha1(data).digest()).decode()  # noqa: S324
        dup = self.by_checksum(checksum)
        if dup is not None:
            return httpx.Response(200, json={"id": dup["id"], "status": "duplicate"})
        i = len(self.assets)
        new = _asset(1000 + i, "VIDEO" if name.lower().endswith((".mp4", ".mov")) else "IMAGE")
        new["id"] = str(uuid.uuid4())
        new["originalFileName"] = name
        new["fileCreatedAt"] = fields["fileCreatedAt"]
        new["fileModifiedAt"] = fields["fileModifiedAt"]
        new["isFavorite"] = fields.get("isFavorite") == "true"
        new["tags"] = []
        new["_data"] = data
        new["checksum"] = checksum
        new["exifInfo"]["fileSizeInByte"] = len(data)
        self.assets.append(new)
        self._by_id[new["id"]] = new
        self.writes += 1
        return httpx.Response(201, json={"id": new["id"], "status": "created"})

    def tag_values(self, asset_id: str) -> set[str]:
        """Full tag paths on an asset (test helper; tests never log these)."""
        return {self.tags[t["id"]]["value"] for t in self._by_id[asset_id]["tags"]}

    def tag_id(self, value: str) -> str | None:
        for t in self.tags.values():
            if t["value"] == value:
                return t["id"]
        return None

    # -- tags -------------------------------------------------------------

    def _upsert(self, paths: list[str]) -> list[dict[str, Any]]:
        out = []
        for path in paths:
            parent_id = None
            parts = path.split("/")
            for i in range(len(parts)):
                value = "/".join(parts[: i + 1])
                tid = self.tag_id(value)
                if tid is None:
                    tid = str(uuid.uuid4())
                    self.tags[tid] = {
                        "id": tid,
                        "name": parts[i],
                        "value": value,
                        "parentId": parent_id,
                        "createdAt": "2026-01-01T00:00:00.000Z",
                        "updatedAt": "2026-01-01T00:00:00.000Z",
                    }
                parent_id = tid
            out.append(self.tags[parent_id])
        return out

    def _tag_assets(self, body: dict[str, Any]) -> httpx.Response:
        count = 0
        for aid in body.get("assetIds", []):
            if aid in self.tag_write_status:
                return self._err(self.tag_write_status[aid])
            a = self._by_id.get(aid)
            if a is None:
                return self._err(400)
            for tid in body.get("tagIds", []):
                if tid not in self.tags:
                    return self._err(400)
                if all(t["id"] != tid for t in a["tags"]):
                    a["tags"].append(dict(self.tags[tid]))
                    count += 1
        self.writes += 1
        return httpx.Response(200, json={"count": count})

    def _untag(self, tid: str, body: dict[str, Any]) -> httpx.Response:
        if tid not in self.tags:
            return self._err(400)
        out = []
        for aid in body.get("ids", []):
            if aid in self.tag_write_status:
                return self._err(self.tag_write_status[aid])
            a = self._by_id.get(aid)
            if a is None:
                out.append({"id": aid, "success": False, "error": "not_found"})
                continue
            before = len(a["tags"])
            a["tags"] = [t for t in a["tags"] if t["id"] != tid]
            ok = len(a["tags"]) < before
            out.append({"id": aid, "success": ok, **({} if ok else {"error": "not_found"})})
        self.writes += 1
        return httpx.Response(200, json=out)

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
        if method == "GET" and path == "/api/server/features":
            return httpx.Response(200, json={"ocr": self.server_ocr, "smartSearch": True})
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
        if path == "/api/albums" and method == "GET":
            aid = request.url.params.get("assetId")
            out = [
                {
                    "id": a["id"],
                    "albumName": a["albumName"],
                    **self._owner(a.get("ownerId", self.owner_id)),
                    "assetCount": len(a["assets"]),
                }
                for a in self.albums.values()
                if aid is None or aid in a["assets"]
            ]
            return httpx.Response(200, json=out)
        if path == "/api/albums" and method == "POST":
            body = json.loads(request.content)
            new = str(uuid.uuid4())
            self.albums[new] = {
                "id": new,
                "albumName": body["albumName"],
                "assets": set(),
                "ownerId": self.owner_id,
            }
            self.writes += 1
            return httpx.Response(201, json={"id": new, "albumName": body["albumName"]})
        m = re.fullmatch(r"/api/albums/([0-9a-f-]{36})", path)
        if m and method in ("GET", "PATCH"):
            alb = self.albums.get(m.group(1))
            if alb is None:
                return self._err(404)
            if method == "PATCH":
                alb["albumName"] = json.loads(request.content)["albumName"]
                self.writes += 1
            return httpx.Response(
                200,
                json={
                    "id": alb["id"],
                    "albumName": alb["albumName"],
                    **self._owner(alb.get("ownerId", self.owner_id), alb.get("people", False)),
                    "shared": bool(alb.get("people") or alb.get("link")),
                    "hasSharedLink": bool(alb.get("link")),
                    **alb.get("says", {}),
                    "assetCount": len(alb["assets"]),
                },
            )
        if method == "GET" and path == "/api/duplicates":
            return httpx.Response(
                200,
                json=[
                    {
                        "duplicateId": str(uuid.uuid5(uuid.NAMESPACE_OID, ",".join(g))),
                        "assets": [self._fill(self._by_id[a]) for a in g],
                    }
                    for g in self.duplicate_groups
                ],
            )
        m = re.fullmatch(r"/api/albums/([0-9a-f-]{36})/assets", path)
        if m and method in ("PUT", "DELETE"):
            alb = self.albums.get(m.group(1))
            if alb is None:
                return self._err(400)
            out = []
            for aid in json.loads(request.content)["ids"]:
                if aid in self.tag_write_status:
                    return self._err(self.tag_write_status[aid])
                if method == "PUT":
                    ok = aid not in alb["assets"]
                    alb["assets"].add(aid)
                else:
                    ok = aid in alb["assets"]
                    alb["assets"].discard(aid)
                out.append({"id": aid, "success": ok})
            self.writes += 1
            return httpx.Response(200, json=out)
        if method == "GET" and path == "/api/server/storage":
            return httpx.Response(
                200, json={"diskAvailableRaw": self.free_bytes, "diskSizeRaw": 10**13}
            )
        if method == "POST" and path == "/api/assets/bulk-upload-check":
            out = []
            for item in json.loads(request.content)["assets"]:
                dup = self.by_checksum(item["checksum"])
                if dup is None:
                    out.append({"id": item["id"], "action": "accept"})
                else:
                    out.append(
                        {
                            "id": item["id"],
                            "action": "reject",
                            "reason": "duplicate",
                            "assetId": dup["id"],
                            "isTrashed": dup["isTrashed"],
                        }
                    )
            return httpx.Response(200, json={"results": out})
        if method == "POST" and path == "/api/assets":
            return self._upload(request)
        if method == "DELETE" and path == "/api/assets":
            body = json.loads(request.content)
            if body.get("force"):
                return self._err(400)  # Siftar never hard-deletes
            for aid in body["ids"]:
                if aid not in self._by_id:
                    return self._err(400)
                self._by_id[aid]["isTrashed"] = True
            self.writes += 1
            return httpx.Response(204)
        if method == "POST" and path == "/api/trash/restore/assets":
            ids = json.loads(request.content)["ids"]
            for aid in ids:
                if aid not in self._by_id:
                    return self._err(400)
                self._by_id[aid]["isTrashed"] = False
            self.writes += 1
            return httpx.Response(200, json={"count": len(ids)})
        m = re.fullmatch(r"/api/assets/([0-9a-f-]{36})/original", path)
        if method == "GET" and m:
            aid = m.group(1)
            if aid in self.asset_status:
                return self._err(self.asset_status[aid])
            if aid not in self._by_id:
                return self._err(404)
            data = self.original_bytes(aid)
            if aid in self.corrupt_originals:
                data = data[:-1] + bytes([data[-1] ^ 0xFF])
            return httpx.Response(
                200,
                content=data,
                headers={
                    "content-type": "application/octet-stream",
                    "content-disposition": f'attachment; filename="{CANARY}.jpg"',
                },
            )
        if method == "POST" and path == "/api/stacks":
            ids = json.loads(request.content)["assetIds"]
            if len(ids) < 2 or any(a not in self._by_id for a in ids):
                return self._err(400)
            # Immich merges existing stacks into the new one; Siftar must not rely on it.
            for aid in ids:
                old = self._by_id[aid]["stack"]
                if old is not None:
                    return self._err(400)
            sid = self.stack(ids)
            self.writes += 1
            return httpx.Response(200, json={"id": sid, "primaryAssetId": ids[0], "assets": []})
        m = re.fullmatch(r"/api/stacks/([0-9a-f-]{36})", path)
        if m and method in ("GET", "DELETE"):
            sid = m.group(1)
            if sid not in self.stacks:
                return self._err(404)
            if method == "DELETE":
                self.unstack(sid)
                self.writes += 1
                return httpx.Response(204)
            return httpx.Response(
                200,
                json={
                    "id": sid,
                    "primaryAssetId": self.stacks[sid][0],
                    "assets": [self._fill(self._by_id[a]) for a in self.stacks[sid]],
                },
            )
        if path == "/api/assets" and method == "PUT":
            body = json.loads(request.content)
            for aid in body["ids"]:
                if aid in self.tag_write_status:
                    return self._err(self.tag_write_status[aid])
                a = self._by_id[aid]
                if "isFavorite" in body:
                    a["isFavorite"] = body["isFavorite"]
                if "visibility" in body:
                    a["visibility"] = body["visibility"]
                    a["isArchived"] = body["visibility"] == "archive"
                if "rating" in body:
                    a["exifInfo"]["rating"] = body["rating"]
            self.writes += 1
            return httpx.Response(204)
        if method == "GET" and path == "/api/tags":
            return httpx.Response(200, json=list(self.tags.values()))
        if method == "PUT" and path == "/api/tags":
            return httpx.Response(200, json=self._upsert(json.loads(request.content)["tags"]))
        if method == "PUT" and path == "/api/tags/assets":
            return self._tag_assets(json.loads(request.content))
        m = re.fullmatch(r"/api/tags/([0-9a-f-]{36})/assets", path)
        if method == "DELETE" and m:
            return self._untag(m.group(1), json.loads(request.content or b"{}"))
        m = re.fullmatch(r"/api/assets/([0-9a-f-]{36})/video/playback", path)
        if method == "GET" and m:
            aid = m.group(1)
            if aid in self.asset_status:
                return self._err(self.asset_status[aid])
            if aid not in self.videos:
                return self._err(404)
            return httpx.Response(
                200, content=self.videos[aid], headers={"content-type": "video/mp4"}
            )
        m = re.fullmatch(r"/api/assets/([0-9a-f-]{36})/thumbnail", path)
        if method == "GET" and m:
            aid = m.group(1)
            if aid in self.asset_status:
                return self._err(self.asset_status[aid])
            if aid not in self._by_id:
                return self._err(404)
            return httpx.Response(
                200, content=self.preview_bytes(aid), headers={"content-type": "image/jpeg"}
            )
        m = re.fullmatch(r"/api/assets/([0-9a-f-]{36})", path)
        if method == "PUT" and m:
            aid = m.group(1)
            if aid in self.tag_write_status:
                return self._err(self.tag_write_status[aid])
            if aid not in self._by_id:
                return self._err(404)
            body = json.loads(request.content)
            a = self._by_id[aid]
            if "description" in body:
                a["exifInfo"]["description"] = str(body["description"])
            self.writes += 1
            return httpx.Response(200, json=self._fill(a))
        if method == "GET" and m:
            aid = m.group(1)
            if aid in self.asset_status:
                return self._err(self.asset_status[aid])
            for a in self.assets:
                if a["id"] == aid:
                    return httpx.Response(200, json=self._fill(a, people=True))
            return self._err(404)
        return self._err(404)

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        size = int(body.get("size", 250))
        if self.cursor_paging:
            start = int(body.get("cursor") or 0)
        else:
            start = (int(body.get("page") or 1) - 1) * size
        pool = [a for a in self.assets if body.get("withDeleted") or not a["isTrashed"]]
        if body.get("type"):
            pool = [a for a in pool if a["type"] == body["type"]]
        if body.get("updatedAfter"):
            # Immich keeps items updated at or after the given time.
            since = _when(body["updatedAfter"])
            pool = [a for a in pool if _when(a["updatedAt"]) >= since]
        for album in body.get("albumIds") or []:
            held = self.albums.get(album, {}).get("assets", set())
            pool = [a for a in pool if a["id"] in held]
        for tid in body.get("tagIds") or []:
            # As in Immich: every tag asked for, and a tag below one counts as it.
            top = self.tags.get(tid, {}).get("value", "")
            pool = [
                a
                for a in pool
                if any(
                    t["id"] == tid or (top and t.get("value", "").startswith(f"{top}/"))
                    for t in a["tags"]
                )
            ]
        for person in body.get("personIds") or []:
            pool = [a for a in pool if any(p["id"] == person for p in a.get("_people", []))]
        people = bool(body.get("withPeople"))
        items = [self._fill(a, people=people) for a in pool[start : start + size]]
        if not body.get("withExif"):
            items = [{k: v for k, v in a.items() if k != "exifInfo"} for a in items]
        more = start + size < len(pool)
        page: dict[str, Any] = {"count": len(items), "items": items, "facets": []}
        if self.cursor_paging:
            page["nextCursor"] = str(start + size) if more else None
            page["nextPage"] = None
        else:
            page["nextPage"] = str(start // size + 2) if more else None
            page["nextCursor"] = None
        return httpx.Response(200, json={"albums": {"items": []}, "assets": page})
