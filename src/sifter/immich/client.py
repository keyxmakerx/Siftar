"""A small client for the Immich public API.

Only the fields Sifter needs are parsed, into models that ignore everything
else. File names, paths, descriptions and EXIF are dropped at the parse step,
so they never exist in Sifter's objects, logs or database.

Every call goes through the instance's circuit breaker. Errors are raised as
Sifter faults with a class and a code, never with a response body.
"""

from __future__ import annotations

import enum
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from ..failures import (
    AssetFault,
    AuthFault,
    ErrorCode,
    FaultClass,
    ServiceFault,
    SifterError,
    classify,
)
from ..health import CircuitBreaker


class AssetType(enum.StrEnum):
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    OTHER = "other"

    @classmethod
    def parse(cls, raw: str) -> AssetType:
        try:
            return cls(raw.lower())
        except ValueError:
            return cls.OTHER


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class AssetRef(_Lenient):
    """An asset, reduced to what Sifter is allowed to keep."""

    id: str
    type: str
    updatedAt: str | None = None  # noqa: N815 - Immich's field name
    isTrashed: bool = False  # noqa: N815

    @property
    def asset_type(self) -> AssetType:
        return AssetType.parse(self.type)


class _TagId(_Lenient):
    id: str


class _AssetWithTags(AssetRef):
    tags: list[_TagId] = []


class _Exif(_Lenient):
    rating: int | None = None


class _AssetState(AssetRef):
    isFavorite: bool = False  # noqa: N815
    visibility: str = "timeline"
    exifInfo: _Exif | None = None  # noqa: N815 - only the rating is read


@dataclass(frozen=True)
class AssetState:
    """The few fields rules may change. Read fresh before every write."""

    favorite: bool
    visibility: str
    rating: int | None


class _AlbumId(_Lenient):
    id: str


class _AlbumList(_Lenient):
    items: list[_AlbumId]


class TagRef(_Lenient):
    """A tag: its id and full path. Only tags under Sifter's parent are kept."""

    id: str
    value: str


class _TagList(_Lenient):
    items: list[TagRef]


class _Count(_Lenient):
    count: int = 0


class _SearchPage(_Lenient):
    items: list[AssetRef]
    nextPage: str | None = None  # noqa: N815
    nextCursor: str | None = None  # noqa: N815


class _SearchResponse(_Lenient):
    assets: _SearchPage


class _Version(_Lenient):
    major: int
    minor: int
    patch: int


class _User(_Lenient):
    id: str


class _ApiKey(_Lenient):
    permissions: list[str]


@dataclass(frozen=True)
class Identity:
    """What a key is and where it points. Pinned per instance."""

    server_version: str
    key_owner: str


class BusyError(ServiceFault):
    """The breaker is open; the call was not made."""

    code = ErrorCode.CONNECT


class ImmichClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        breaker: CircuitBreaker,
        *,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/api",
            headers={"x-api-key": api_key, "accept": "application/json"},
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            follow_redirects=False,
        )
        self.breaker = breaker

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ImmichClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def set_key(self, api_key: str) -> None:
        """Swap the key in place (rotation)."""
        self._http.headers["x-api-key"] = api_key

    # -- core request path ------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        asset_scoped: bool,
        json: Any = None,
        params: dict[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        if not self.breaker.allow():
            raise BusyError()
        try:
            resp = self._http.request(method, path, json=json, params=params)
            resp.raise_for_status()
            if raw:
                body = resp.content
            else:
                body = resp.json() if resp.content else None
        except Exception as exc:  # noqa: BLE001 - every error is classified below
            fault, code = classify(exc, asset_scoped=asset_scoped)
            if fault is FaultClass.SERVICE:
                self.breaker.failure()
            elif fault is not FaultClass.AUTH:
                # The server answered; this is not an outage.
                self.breaker.success()
            raise _fault(fault, code) from None
        self.breaker.success()
        return body

    @staticmethod
    def _parse(model: type[_Lenient], body: Any, *, asset_scoped: bool) -> Any:
        try:
            return model.model_validate(body)
        except ValidationError:
            if asset_scoped:
                raise AssetFault(ErrorCode.BAD_RESPONSE) from None
            raise ServiceFault(ErrorCode.BAD_RESPONSE) from None

    # -- endpoints --------------------------------------------------------

    def identity(self) -> Identity:
        v = self._parse(
            _Version,
            self._request("GET", "/server/version", asset_scoped=False),
            asset_scoped=False,
        )
        u = self._parse(
            _User, self._request("GET", "/users/me", asset_scoped=False), asset_scoped=False
        )
        return Identity(server_version=f"{v.major}.{v.minor}.{v.patch}", key_owner=u.id)

    def ping(self) -> None:
        """Cheap liveness check, used to tell a bad asset from an outage."""
        self._request("GET", "/server/ping", asset_scoped=False)

    def key_permissions(self) -> list[str]:
        k = self._parse(
            _ApiKey,
            self._request("GET", "/api-keys/me", asset_scoped=False),
            asset_scoped=False,
        )
        return sorted(k.permissions)

    def asset(self, asset_id: str) -> AssetRef:
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        return self._parse(AssetRef, body, asset_scoped=True)

    def preview(self, asset_id: str, *, max_bytes: int = 32 * 1024 * 1024) -> bytes:
        """The asset's preview image as bytes. Kept in memory only, never logged."""
        data = self._request(
            "GET",
            f"/assets/{_uuid(asset_id)}/thumbnail",
            asset_scoped=True,
            params={"size": "preview"},
            raw=True,
        )
        if not isinstance(data, bytes) or not data or len(data) > max_bytes:
            raise AssetFault(ErrorCode.BAD_RESPONSE)
        return data

    def video_to(self, asset_id: str, dest: Path, *, max_bytes: int) -> int:
        """Stream the asset's playback video into ``dest``. Returns the byte count.

        Raises AssetFault(BAD_RESPONSE) past ``max_bytes``; the partial file is
        the caller's to delete.
        """
        if not self.breaker.allow():
            raise BusyError()
        written = 0
        too_big = False
        try:
            with (
                self._http.stream("GET", f"/assets/{_uuid(asset_id)}/video/playback") as resp,
                dest.open("wb") as fh,
            ):
                resp.raise_for_status()
                for chunk in resp.iter_bytes(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        too_big = True
                        break
                    fh.write(chunk)
        except Exception as exc:  # noqa: BLE001 - every error is classified below
            if isinstance(exc, SifterError):
                raise
            fault, code = classify(exc, asset_scoped=True)
            if fault is FaultClass.SERVICE:
                self.breaker.failure()
            elif fault is not FaultClass.AUTH:
                self.breaker.success()
            raise _fault(fault, code) from None
        self.breaker.success()
        if too_big or written == 0:
            raise AssetFault(ErrorCode.BAD_RESPONSE)
        return written

    def asset_state(self, asset_id: str) -> AssetState:
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        a = self._parse(_AssetState, body, asset_scoped=True)
        rating = a.exifInfo.rating if a.exifInfo is not None else None
        return AssetState(favorite=a.isFavorite, visibility=a.visibility, rating=rating)

    def update_asset(self, asset_id: str, **fields: Any) -> None:
        """Set isFavorite, visibility or rating on one asset."""
        allowed = {"isFavorite", "visibility", "rating"}
        if not fields or set(fields) - allowed:
            raise ValueError("unsupported field")
        body = {"ids": [_uuid(asset_id)], **fields}
        self._request("PUT", "/assets", asset_scoped=True, json=body)

    def album_ids(self, asset_id: str | None = None) -> set[str]:
        """Ids of all albums (or of those holding ``asset_id``). Names are never read."""
        params = {"assetId": _uuid(asset_id)} if asset_id else None
        raw = self._request("GET", "/albums", asset_scoped=asset_id is not None, params=params)
        items = self._parse(_AlbumList, {"items": raw}, asset_scoped=False).items
        return {a.id for a in items}

    def create_album(self, title: str) -> str:
        raw = self._request("POST", "/albums", asset_scoped=False, json={"albumName": title})
        return self._parse(_AlbumId, raw, asset_scoped=False).id

    def add_to_album(self, album_id: str, asset_id: str) -> None:
        self._request(
            "PUT",
            f"/albums/{_uuid(album_id)}/assets",
            asset_scoped=True,
            json={"ids": [_uuid(asset_id)]},
        )

    def remove_from_album(self, album_id: str, asset_id: str) -> None:
        self._request(
            "DELETE",
            f"/albums/{_uuid(album_id)}/assets",
            asset_scoped=True,
            json={"ids": [_uuid(asset_id)]},
        )

    def asset_tags(self, asset_id: str) -> tuple[AssetRef, set[str]]:
        """The asset and the ids of the tags on it now (ids only, never names)."""
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        a = self._parse(_AssetWithTags, body, asset_scoped=True)
        return a, {t.id for t in a.tags}

    def tags_under(self, parent: str) -> dict[str, str]:
        """Every tag at or below ``parent``: full path -> id. Other tags are dropped unread."""
        raw = self._request("GET", "/tags", asset_scoped=False)
        items = self._parse(_TagList, {"items": raw}, asset_scoped=False).items
        return {
            t.value: t.id for t in items if t.value == parent or t.value.startswith(parent + "/")
        }

    def upsert_tags(self, paths: list[str]) -> dict[str, str]:
        """Create tags by full path (parents too). Returns path -> id for the paths asked."""
        raw = self._request("PUT", "/tags", asset_scoped=False, json={"tags": sorted(paths)})
        items = self._parse(_TagList, {"items": raw}, asset_scoped=False).items
        want = set(paths)
        got = {t.value: t.id for t in items if t.value in want}
        if set(got) != want:
            raise ServiceFault(ErrorCode.BAD_RESPONSE)
        return got

    def add_tags(self, asset_id: str, tag_ids: list[str]) -> None:
        body = {"tagIds": [_uuid(t) for t in sorted(tag_ids)], "assetIds": [_uuid(asset_id)]}
        raw = self._request("PUT", "/tags/assets", asset_scoped=True, json=body)
        self._parse(_Count, raw or {}, asset_scoped=True)

    def remove_tag(self, asset_id: str, tag_id: str) -> None:
        self._request(
            "DELETE",
            f"/tags/{_uuid(tag_id)}/assets",
            asset_scoped=True,
            json={"ids": [_uuid(asset_id)]},
        )

    def iter_assets(
        self,
        *,
        page_size: int = 250,
        updated_after: str | None = None,
        start: str | None = None,
    ) -> Iterator[tuple[list[AssetRef], str | None]]:
        """Yield (page of assets, resume token). Supports page and cursor paging."""
        token = start
        while True:
            body: dict[str, Any] = {"size": page_size, "withDeleted": False}
            if updated_after:
                body["updatedAfter"] = updated_after
            if token is not None:
                if token.startswith("c:"):
                    body["cursor"] = token[2:]
                else:
                    body["page"] = int(token)
            raw = self._request("POST", "/search/metadata", asset_scoped=False, json=body)
            page = self._parse(_SearchResponse, raw, asset_scoped=False).assets
            if page.nextCursor:
                token = "c:" + page.nextCursor
            elif page.nextPage:
                token = page.nextPage
            else:
                token = None
            yield list(page.items), token
            if token is None:
                return


def _fault(fault: FaultClass, code: ErrorCode) -> SifterError:
    cls: type[SifterError] = {
        FaultClass.ASSET: AssetFault,
        FaultClass.SERVICE: ServiceFault,
        FaultClass.AUTH: AuthFault,
    }.get(fault, SifterError)
    return cls(code)


def _uuid(value: str) -> str:
    import uuid

    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise AssetFault(ErrorCode.HTTP_4XX) from None
