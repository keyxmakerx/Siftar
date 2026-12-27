"""A small client for the Immich public API.

Only the fields Siftar needs are parsed, into models that ignore everything
else. File names, paths, descriptions and EXIF are dropped at the parse step,
so they never exist in Siftar's objects, logs or database.

Every call goes through the instance's circuit breaker. Errors are raised as
Siftar faults with a class and a code, never with a response body.

Two narrow exceptions. Siftar's text blocks (see ``siftar.describe``) need
the asset's description: ``description`` and ``set_description`` read and
write it, and their callers keep it in memory only, never logged or stored.
And a transfer needs a file name: a transfer must give the copy the same
name, or Immich can't tell its type. ``SourceFile.name`` carries it from the
source's answer straight into the upload. It is hidden from ``repr``, never
written to the database and never logged.
"""

from __future__ import annotations

import base64
import enum
import hashlib
import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from ..failures import (
    AssetFault,
    AuthFault,
    ErrorCode,
    FaultClass,
    InvariantBroken,
    ServiceFault,
    SiftarError,
    classify,
)
from ..health import CircuitBreaker
from .birthdays import under_18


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


class _StackRef(_Lenient):
    id: str


class _StackAssets(_Lenient):
    id: str
    assets: list[_StackRef] = []


class AssetRef(_Lenient):
    """An asset, reduced to what Siftar is allowed to keep."""

    id: str
    type: str
    updatedAt: str | None = None  # noqa: N815 - Immich's field name
    isTrashed: bool = False  # noqa: N815
    isFavorite: bool = False  # noqa: N815
    fileCreatedAt: str | None = None  # noqa: N815 - when it was taken (for stacks)
    stack: _StackRef | None = None  # the Immich stack it is in, if any
    checksum: str | None = None  # base64 SHA-1 of the original file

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


class _Person(_Lenient):
    id: str
    birthDate: str | None = None  # noqa: N815 - only for the yes or no in Seen


class _AssetPeople(_AssetWithTags):
    people: list[_Person] | None = None
    localDateTime: str | None = None  # noqa: N815


@dataclass(frozen=True)
class Seen:
    """What decides whether an item is left alone. Birthdays and names of
    people stay in the parse step."""

    id: str
    people: frozenset[str]
    tags: frozenset[str]
    under_18: bool | None  # someone was, when it was taken (None: not told)


def _seen(a: _AssetPeople) -> Seen:
    minor = None
    if a.people is not None:
        minor = under_18([p.birthDate for p in a.people], [a.fileCreatedAt, a.localDateTime])
    return Seen(
        id=a.id,
        people=frozenset(p.id for p in a.people or ()),
        tags=frozenset(t.id for t in a.tags),
        under_18=minor,
    )


class _ExifMore(_Lenient):
    city: str | None = None
    state: str | None = None
    country: str | None = None
    make: str | None = None
    model: str | None = None
    # Immich fills this in for every item it has read, from the file's own date
    # if there is no other. Empty: it hasn't read the item yet.
    dateTimeOriginal: str | None = None  # noqa: N815


class _AssetMore(_Lenient):
    id: str
    people: list[_StackRef] | None = None  # only the ids are read
    localDateTime: str | None = None  # noqa: N815
    exifInfo: _ExifMore | None = None  # noqa: N815


def fold(text: str) -> str:
    """A place or camera name, the way two of them are compared."""
    words = " ".join(unicodedata.normalize("NFC", text).split())
    return re.sub(r"\s*,\s*", ", ", words).casefold()


@dataclass(frozen=True, repr=False)
class Details:
    """What a rule can ask about one item beyond its tags. Lives only until the
    rules have been held against it (see rules/facts.py): never stored, logged
    or shown. None: Immich didn't tell, or hasn't read the item yet."""

    id: str
    people: frozenset[str] | None  # ids
    places: frozenset[str] | None  # city, state, country and "city, country" forms
    cameras: frozenset[str] | None  # make, model and both
    day: str | None  # the day it was taken, where it was taken


def _details(a: _AssetMore) -> Details:
    ex = a.exifInfo
    if ex is None or not ex.dateTimeOriginal:
        return Details(a.id, None, None, None, None)
    parts = [p for p in (ex.city, ex.state, ex.country) if p]
    places = {
        fold(", ".join(p for k, p in enumerate(parts) if pick >> k & 1))
        for pick in range(1, 1 << len(parts))
    }
    cameras = {fold(c) for c in (ex.make, ex.model) if c}
    if ex.make and ex.model:
        cameras.add(fold(f"{ex.make} {ex.model}"))
    return Details(
        id=a.id,
        people=None if a.people is None else frozenset(p.id for p in a.people),
        places=frozenset(places),
        cameras=frozenset(cameras),
        day=a.localDateTime[:10] if a.localDateTime else None,
    )


class WriteCheck(Protocol):
    """Asked before each write to an item (see siftar.leave.guard)."""

    def may_change(self, asset_ids: list[str], *, taking_off: bool = False) -> None: ...

    def may_use(self, *, album: str | None = None, tags: list[str] | tuple[()] = ()) -> None: ...


class _ExifDescription(_Lenient):
    description: str | None = None


class _AssetDescription(_Lenient):
    id: str
    exifInfo: _ExifDescription | None = None  # noqa: N815


class _Features(_Lenient):
    ocr: bool = False  # Immich's own text recognition (newer servers)


class _ExifSize(_Exif):
    fileSizeInByte: int | None = None  # noqa: N815


class _SourceAsset(AssetRef):
    checksum: str
    fileCreatedAt: str  # noqa: N815
    fileModifiedAt: str  # noqa: N815
    originalFileName: str = ""  # noqa: N815 - read for the upload only, see SourceFile
    isFavorite: bool = False  # noqa: N815
    visibility: str = "timeline"
    livePhotoVideoId: str | None = None  # noqa: N815
    exifInfo: _ExifSize | None = None  # noqa: N815


class _ExifVideo(_Lenient):
    fileSizeInByte: int | None = None  # noqa: N815
    exifImageWidth: int | None = None  # noqa: N815
    exifImageHeight: int | None = None  # noqa: N815


class _VideoAsset(AssetRef):
    visibility: str = "timeline"
    duration: str | float | None = None
    exifInfo: _ExifVideo | None = None  # noqa: N815


@dataclass(frozen=True)
class VideoFacts:
    """What the search for duplicate videos asks about one video. None: Immich
    didn't tell."""

    id: str
    file: str | None  # Immich's checksum of the original
    length: float | None  # seconds
    size: int | None  # bytes
    width: int | None
    height: int | None
    favorite: bool
    trashed: bool
    shown: bool  # in the timeline or the archive: not locked, nor part of a live photo
    stack: str | None


def _seconds(value: str | float | None) -> float | None:
    """A length: milliseconds since Immich v3, "0:01:02.5" before."""
    if value is None:
        return None
    if not isinstance(value, str):
        return value / 1000 if value > 0 else None
    out = 0.0
    try:
        for part in value.split(":"):
            out = out * 60 + float(part)
    except ValueError:
        return None
    return out if 0 < out < float("inf") else None


def _video_facts(a: _VideoAsset) -> VideoFacts:
    ex = a.exifInfo or _ExifVideo()
    return VideoFacts(
        id=a.id,
        file=a.checksum,
        length=_seconds(a.duration),
        size=ex.fileSizeInByte or None,
        width=ex.exifImageWidth or None,
        height=ex.exifImageHeight or None,
        favorite=a.isFavorite,
        trashed=a.isTrashed,
        shown=a.visibility in ("timeline", "archive"),
        stack=a.stack.id if a.stack is not None else None,
    )


_BAD_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")


@dataclass(frozen=True)
class SourceFile:
    """What a transfer needs to copy one asset. ``name`` is never stored or logged."""

    id: str
    type: str
    checksum: str
    created: str
    modified: str
    favorite: bool
    visibility: str
    rating: int | None
    size: int | None
    has_motion_part: bool
    name: str = field(repr=False)


@dataclass(frozen=True)
class UploadCheck:
    accept: bool
    existing: str | None  # the target's asset id, for a duplicate
    trashed: bool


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


class _AlbumUser(_Lenient):
    user: _AlbumId  # only the id is read
    role: str


class _AlbumOwner(_Lenient):
    id: str
    # Before Immich v3 the owner is ``ownerId``; since, a member with that role.
    ownerId: str | None = None  # noqa: N815 - Immich's field name
    albumUsers: list[_AlbumUser] = []  # noqa: N815


def _owner(a: _AlbumOwner) -> str | None:
    return a.ownerId or next((u.user.id for u in a.albumUsers if u.role == "owner"), None)


class _AlbumSharing(_AlbumOwner):
    shared: bool | None = None
    hasSharedLink: bool | None = None  # noqa: N815


class Sharing(enum.IntFlag):
    """Who else can see an album. What can't be read counts as both."""

    NOBODY = 0
    PEOPLE = 1
    LINK = 2


class _DupGroup(_Lenient):
    duplicateId: str  # noqa: N815
    assets: list[_AlbumId]  # only the ids are read


class _DupList(_Lenient):
    items: list[_DupGroup]


class _NamedAlbum(_Lenient):
    id: str
    albumName: str = ""  # noqa: N815


class _NamedAlbumList(_Lenient):
    items: list[_NamedAlbum]


class _UserAlbum(_AlbumOwner):
    id: str
    albumName: str = ""  # noqa: N815


class _UserAlbumList(_Lenient):
    items: list[_UserAlbum]


class _PickAlbum(_UserAlbum):
    assetCount: int | None = None  # noqa: N815


class _PickAlbumList(_Lenient):
    items: list[_PickAlbum]


@dataclass(frozen=True)
class AlbumChoice:
    """One of the operator's albums, for them to pick from (transfer/albums.py)."""

    id: str
    items: int | None
    name: str = field(repr=False)


class TagRef(_Lenient):
    """A tag: its id and full path. Only tags under Siftar's parent are kept."""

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


class _PeoplePage(_SearchPage):
    items: list[_AssetPeople]  # type: ignore[assignment]


class _PeopleResponse(_Lenient):
    assets: _PeoplePage


class _MorePage(_SearchPage):
    items: list[_AssetMore]  # type: ignore[assignment]


class _MoreResponse(_Lenient):
    assets: _MorePage


class _VideoPage(_SearchPage):
    items: list[_VideoAsset]  # type: ignore[assignment]


class _VideoResponse(_Lenient):
    assets: _VideoPage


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
        # Set by a job that writes. Without one, no item can be changed.
        self.guard: WriteCheck | None = None

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ImmichClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def set_key(self, api_key: str) -> None:
        """Swap the key in place (rotation)."""
        self._http.headers["x-api-key"] = api_key

    def may_change(self, *asset_ids: str, taking_off: bool = False) -> WriteCheck:
        """Raise LeftAlone if one of these items is left alone. Every method
        below that changes an item asks this first; so does a job before it
        makes something on the way there (an album, say)."""
        if self.guard is None:
            raise InvariantBroken()
        self.guard.may_change(list(asset_ids), taking_off=taking_off)
        return self.guard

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
        files: Any = None,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> Any:
        if not self.breaker.allow():
            raise BusyError()
        try:
            extra: dict[str, Any] = {}
            if files is not None:
                extra["files"] = files
                extra["data"] = data
            if timeout is not None:
                extra["timeout"] = timeout
            resp = self._http.request(
                method, path, json=json, params=params, headers=headers, **extra
            )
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

    def video_facts(self, asset_id: str) -> VideoFacts:
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        return _video_facts(self._parse(_VideoAsset, body, asset_scoped=True))

    def videos(
        self, *, page_size: int = 250, start: str | None = None
    ) -> tuple[list[VideoFacts], str | None]:
        """One page of the library's videos, and where the next one starts."""
        which = {"type": "VIDEO", "withExif": True}
        page, token = self._search(page_size, start, which, _VideoResponse)
        return [_video_facts(a) for a in page if a.asset_type is AssetType.VIDEO], token

    def preview(
        self, asset_id: str, *, max_bytes: int = 32 * 1024 * 1024, small: bool = False
    ) -> bytes:
        """The asset's preview image as bytes. Kept in memory only, never logged.
        ``small``: Immich's own small thumbnail instead."""
        data = self._request(
            "GET",
            f"/assets/{_uuid(asset_id)}/thumbnail",
            asset_scoped=True,
            params={"size": "thumbnail" if small else "preview"},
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
        return self._stream_to(f"/assets/{_uuid(asset_id)}/video/playback", dest, max_bytes)[0]

    def video_chunks(self, asset_id: str, *, max_bytes: int, sink: Callable[[bytes], None]) -> int:
        """Stream the asset's playback video into ``sink``, chunk by chunk, never
        to disk. Returns the byte count; stops with AssetFault(TOO_LARGE) past
        ``max_bytes``. A sink may raise BrokenPipeError to stop early (the reader
        has had enough); that is not an error."""
        if not self.breaker.allow():
            raise BusyError()
        written = 0
        try:
            with self._http.stream("GET", f"/assets/{_uuid(asset_id)}/video/playback") as resp:
                resp.raise_for_status()
                for chunk in resp.iter_bytes(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        self.breaker.success()
                        raise AssetFault(ErrorCode.TOO_LARGE)
                    try:
                        sink(chunk)
                    except BrokenPipeError:
                        break
        except Exception as exc:  # noqa: BLE001 - every error is classified below
            if isinstance(exc, SiftarError):
                raise
            fault, code = classify(exc, asset_scoped=True)
            if fault is FaultClass.SERVICE:
                self.breaker.failure()
            elif fault is not FaultClass.AUTH:
                self.breaker.success()
            raise _fault(fault, code) from None
        self.breaker.success()
        if written == 0:
            raise AssetFault(ErrorCode.BAD_RESPONSE)
        return written

    def original_to(self, asset_id: str, dest: Path, *, max_bytes: int) -> tuple[int, str]:
        """Stream the original file into ``dest``. Returns (bytes, base64 SHA-1)."""
        return self._stream_to(f"/assets/{_uuid(asset_id)}/original", dest, max_bytes)

    def _stream_to(self, path: str, dest: Path, max_bytes: int) -> tuple[int, str]:
        if not self.breaker.allow():
            raise BusyError()
        written = 0
        too_big = False
        sha1 = hashlib.sha1()  # noqa: S324 - Immich's own checksum, not for security
        try:
            with (
                self._http.stream("GET", path) as resp,
                dest.open("wb") as fh,
            ):
                resp.raise_for_status()
                for chunk in resp.iter_bytes(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        too_big = True
                        break
                    sha1.update(chunk)
                    fh.write(chunk)
        except Exception as exc:  # noqa: BLE001 - every error is classified below
            if isinstance(exc, SiftarError):
                raise
            fault, code = classify(exc, asset_scoped=True)
            if fault is FaultClass.SERVICE:
                self.breaker.failure()
            elif fault is not FaultClass.AUTH:
                self.breaker.success()
            raise _fault(fault, code) from None
        self.breaker.success()
        if too_big:
            raise AssetFault(ErrorCode.TOO_LARGE)
        if written == 0:
            raise AssetFault(ErrorCode.BAD_RESPONSE)
        return written, base64.b64encode(sha1.digest()).decode()

    def asset_state(self, asset_id: str) -> AssetState:
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        a = self._parse(_AssetState, body, asset_scoped=True)
        rating = a.exifInfo.rating if a.exifInfo is not None else None
        return AssetState(favorite=a.isFavorite, visibility=a.visibility, rating=rating)

    def update_asset(self, asset_id: str, *, taking_off: bool = False, **fields: Any) -> None:
        """Set isFavorite, visibility or rating on one asset. ``taking_off``:
        it gets back the value it had before Siftar."""
        allowed = {"isFavorite", "visibility", "rating"}
        if not fields or set(fields) - allowed:
            raise ValueError("unsupported field")
        self.may_change(asset_id, taking_off=taking_off)
        body = {"ids": [_uuid(asset_id)], **fields}
        self._request("PUT", "/assets", asset_scoped=True, json=body)

    def description(self, asset_id: str) -> str:
        """The asset's description. Library content: keep it in memory only."""
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        a = self._parse(_AssetDescription, body, asset_scoped=True)
        if a.id != asset_id:
            raise AssetFault(ErrorCode.BAD_RESPONSE)
        d = a.exifInfo.description if a.exifInfo is not None else None
        return d or ""

    def set_description(self, asset_id: str, text: str, *, taking_off: bool = False) -> None:
        """Replace the asset's description (see siftar.describe for the rules).
        ``taking_off``: a Siftar block comes out and none goes in."""
        if not isinstance(text, str) or len(text) > 64_000:
            raise ValueError("bad description")
        self.may_change(asset_id, taking_off=taking_off)
        self._request(
            "PUT", f"/assets/{_uuid(asset_id)}", asset_scoped=True, json={"description": text}
        )

    def server_ocr(self) -> bool:
        """True if the server says its own text recognition is on."""
        body = self._request("GET", "/server/features", asset_scoped=False)
        return bool(self._parse(_Features, body, asset_scoped=False).ocr)

    def album_ids(self, asset_id: str | None = None) -> set[str]:
        """Ids of all albums (or of those holding ``asset_id``). Names are never read."""
        params = {"assetId": _uuid(asset_id)} if asset_id else None
        raw = self._request("GET", "/albums", asset_scoped=asset_id is not None, params=params)
        items = self._parse(_AlbumList, {"items": raw}, asset_scoped=False).items
        return {a.id for a in items}

    def create_album(self, title: str) -> str:
        raw = self._request("POST", "/albums", asset_scoped=False, json={"albumName": title})
        return self._parse(_AlbumId, raw, asset_scoped=False).id

    def rename_album(self, album_id: str, title: str) -> None:
        """Give an album a new name. The old name is never read."""
        if self.guard is None:
            raise InvariantBroken()
        self.guard.may_use(album=album_id)
        self._request(
            "PATCH", f"/albums/{_uuid(album_id)}", asset_scoped=False, json={"albumName": title}
        )

    def album_owner(self, album_id: str) -> str | None:
        """The id of the user who owns an album, or None if there is no such album.

        Only the ids are read from the answer, never the album's name.
        """
        try:
            raw = self._request(
                "GET",
                f"/albums/{_uuid(album_id)}",
                asset_scoped=True,
                params={"withoutAssets": "true"},
            )
        except AssetFault as exc:
            if exc.code in (ErrorCode.HTTP_404, ErrorCode.HTTP_4XX):
                return None
            raise
        a = self._parse(_AlbumOwner, raw, asset_scoped=False)
        owner = a.ownerId or next((u.user.id for u in a.albumUsers if u.role == "owner"), None)
        if owner is None:
            raise ServiceFault(ErrorCode.BAD_RESPONSE)
        return owner

    def album_sharing(self, album_id: str) -> Sharing:
        """Whether other people can see an album, or anyone with a link.
        Nothing but that is kept: not who, and not the link."""
        both = Sharing.PEOPLE | Sharing.LINK
        try:
            raw = self._request(
                "GET",
                f"/albums/{_uuid(album_id)}",
                asset_scoped=True,
                params={"withoutAssets": "true"},
            )
            a = self._parse(_AlbumSharing, raw, asset_scoped=True)
        except AssetFault:
            return both
        if a.shared is None or a.hasSharedLink is None:
            return both
        # "shared" is true for a link as well. Since v3 the owner is one of the users.
        others = len(a.albumUsers) > (0 if a.ownerId else 1)
        out = Sharing.LINK if a.hasSharedLink else Sharing.NOBODY
        if others or (a.shared and not a.hasSharedLink):
            out |= Sharing.PEOPLE
        return out

    def album_members(self, album_id: str, *, page_size: int = 250) -> list[str]:
        """Ids of the items in one album."""
        out: list[str] = []
        for page, _ in self.iter_assets(page_size=page_size, album_id=album_id):
            out.extend(a.id for a in page)
        return out

    def duplicates(self) -> list[list[str]]:
        """Immich's own duplicate groups, as lists of asset ids (nothing else)."""
        raw = self._request("GET", "/duplicates", asset_scoped=False)
        groups = self._parse(_DupList, {"items": raw or []}, asset_scoped=False).items
        return [[a.id for a in g.assets] for g in groups]

    def add_to_album(self, album_id: str, asset_id: str) -> None:
        self.may_change(asset_id).may_use(album=album_id)
        self._request(
            "PUT",
            f"/albums/{_uuid(album_id)}/assets",
            asset_scoped=True,
            json={"ids": [_uuid(asset_id)]},
        )

    def remove_from_album(self, album_id: str, asset_id: str) -> None:
        self.may_change(asset_id, taking_off=True)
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

    def who_and_what(self, asset_id: str) -> Seen:
        """The people and tags on one item, and whether someone on it was under 18."""
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        return _seen(self._parse(_AssetPeople, body, asset_scoped=True))

    def iter_people(self, *, page_size: int = 250) -> Iterator[list[Seen]]:
        """The same for the whole library, a page at a time."""
        token = None
        more = {"withPeople": True}
        while True:
            page, token = self._search(page_size, token, more, _PeopleResponse)
            yield [_seen(a) for a in page]
            if token is None:
                return

    def details(self, asset_id: str) -> Details:
        """People, place, camera and day of one item, for rules that ask."""
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        return _details(self._parse(_AssetMore, body, asset_scoped=True))

    def iter_details(self, *, people: bool, page_size: int = 250) -> Iterator[list[Details]]:
        """The same for the whole library, a page at a time."""
        token = None
        more = {"withExif": True, "withPeople": people}
        while True:
            page, token = self._search(page_size, token, more, _MoreResponse)
            yield [_details(a) for a in page]
            if token is None:
                return

    def tags_under(self, parent: str) -> dict[str, str]:
        """Every tag at or below ``parent``: full path -> id. Other tags are dropped unread."""
        raw = self._request("GET", "/tags", asset_scoped=False)
        items = self._parse(_TagList, {"items": raw}, asset_scoped=False).items
        return {
            t.value: t.id for t in items if t.value == parent or t.value.startswith(parent + "/")
        }

    def tag_ids_named(self, value: str) -> list[str]:
        """Ids of the tags whose full path is exactly ``value`` (a learned tag's
        examples). Other tags' names are compared and dropped, never kept."""
        raw = self._request("GET", "/tags", asset_scoped=False)
        items = self._parse(_TagList, {"items": raw}, asset_scoped=False).items
        return sorted(t.id for t in items if t.value == value)

    def tags_matching(self, pick: Callable[[str], bool]) -> dict[str, str]:
        """Tags whose full path ``pick`` accepts: path -> id. The rest are
        compared and dropped, never kept."""
        raw = self._request("GET", "/tags", asset_scoped=False)
        items = self._parse(_TagList, {"items": raw}, asset_scoped=False).items
        return {t.value: t.id for t in items if pick(t.value)}

    def album_ids_named(self, name: str) -> list[str]:
        """Ids of the albums called exactly ``name``. Other names are dropped unread."""
        raw = self._request("GET", "/albums", asset_scoped=False)
        items = self._parse(_NamedAlbumList, {"items": raw}, asset_scoped=False).items
        return sorted(a.id for a in items if a.albumName == name)

    def albums_of_user(self, user_id: str) -> dict[str, str]:
        """Id -> name of the albums this user owns. Only for an AI app the
        operator opened their own albums to; those of others are dropped."""
        raw = self._request("GET", "/albums", asset_scoped=False)
        items = self._parse(_UserAlbumList, {"items": raw}, asset_scoped=False).items
        return {a.id: a.albumName for a in items if _owner(a) == user_id}

    def album_choices(self, user_id: str) -> list[AlbumChoice]:
        """The same with item counts, for the operator to pick one to transfer."""
        raw = self._request("GET", "/albums", asset_scoped=False)
        items = self._parse(_PickAlbumList, {"items": raw}, asset_scoped=False).items
        return [
            AlbumChoice(id=a.id, items=a.assetCount, name=a.albumName)
            for a in items
            if _owner(a) == user_id
        ]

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
        self.may_change(asset_id).may_use(tags=tag_ids)
        body = {"tagIds": [_uuid(t) for t in sorted(tag_ids)], "assetIds": [_uuid(asset_id)]}
        raw = self._request("PUT", "/tags/assets", asset_scoped=True, json=body)
        self._parse(_Count, raw or {}, asset_scoped=True)

    def remove_tag(self, asset_id: str, tag_id: str) -> None:
        self.may_change(asset_id, taking_off=True)
        self._request(
            "DELETE",
            f"/tags/{_uuid(tag_id)}/assets",
            asset_scoped=True,
            json={"ids": [_uuid(asset_id)]},
        )

    # -- transfers ----------------------------------------------------------

    def source_file(self, asset_id: str) -> SourceFile:
        """What a copy of this item needs. Asked first, because an item that is
        left alone isn't copied either."""
        self.may_change(asset_id)
        body = self._request("GET", f"/assets/{_uuid(asset_id)}", asset_scoped=True)
        a = self._parse(_SourceAsset, body, asset_scoped=True)
        ex = a.exifInfo
        return SourceFile(
            id=a.id,
            type=a.type,
            checksum=a.checksum,
            created=a.fileCreatedAt,
            modified=a.fileModifiedAt,
            favorite=a.isFavorite,
            visibility=a.visibility,
            rating=ex.rating if ex else None,
            size=ex.fileSizeInByte if ex else None,
            has_motion_part=a.livePhotoVideoId is not None,
            name=_upload_name(a.originalFileName, a.id),
        )

    def upload_check(self, items: list[tuple[str, str]]) -> dict[str, UploadCheck]:
        """Ask the target which (local id, checksum) pairs it already holds."""
        if not items:
            return {}
        body = {"assets": [{"id": i, "checksum": c} for i, c in items]}
        raw = self._request("POST", "/assets/bulk-upload-check", asset_scoped=False, json=body)
        res = self._parse(_BulkCheck, raw, asset_scoped=False).results
        return {r.id: UploadCheck(r.action == "accept", r.assetId, bool(r.isTrashed)) for r in res}

    def upload(self, src: SourceFile, path: Path, *, device_id: str = "siftar") -> tuple[str, bool]:
        """Upload ``path`` as a copy of ``src``. Returns (new id, True if it was a duplicate).

        A video's length isn't sent: Immich reads it from the file, and its
        format differs between versions (text before v3, milliseconds since).
        """
        data = {
            "deviceAssetId": f"siftar-{src.id}",
            "deviceId": device_id,
            "fileCreatedAt": src.created,
            "fileModifiedAt": src.modified,
            "isFavorite": "true" if src.favorite else "false",
        }
        with path.open("rb") as fh:
            raw = self._request(
                "POST",
                "/assets",
                asset_scoped=True,
                files={"assetData": (src.name, fh, "application/octet-stream")},
                data=data,
                headers={"x-immich-checksum": src.checksum},
                timeout=httpx.Timeout(30.0, read=900.0, write=900.0),
            )
        r = self._parse(_Uploaded, raw, asset_scoped=True)
        return r.id, r.status == "duplicate"

    def trash(self, asset_ids: list[str]) -> None:
        """Move assets to Immich's trash (recoverable there), never a hard delete."""
        self.may_change(*asset_ids)
        body = {"ids": [_uuid(a) for a in asset_ids], "force": False}
        self._request("DELETE", "/assets", asset_scoped=True, json=body)

    def restore(self, asset_ids: list[str]) -> None:
        """Bring assets back out of Immich's trash."""
        self.may_change(*asset_ids)
        body = {"ids": [_uuid(a) for a in asset_ids]}
        self._request("POST", "/trash/restore/assets", asset_scoped=True, json=body)

    # -- stacks -----------------------------------------------------------------

    def create_stack(self, asset_ids: list[str]) -> str:
        """Stack these assets; the first one is shown on top."""
        self.may_change(*asset_ids)
        body = {"assetIds": [_uuid(a) for a in asset_ids]}
        raw = self._request("POST", "/stacks", asset_scoped=True, json=body)
        return self._parse(_StackRef, raw, asset_scoped=True).id

    def stack_assets(self, stack_id: str) -> set[str] | None:
        """The asset ids in a stack, or None if the stack is gone."""
        try:
            raw = self._request("GET", f"/stacks/{_uuid(stack_id)}", asset_scoped=True)
        except AssetFault as exc:
            if exc.code is ErrorCode.HTTP_404:
                return None
            raise
        return {a.id for a in self._parse(_StackAssets, raw, asset_scoped=True).assets}

    def delete_stack(self, stack_id: str) -> None:
        """Take a stack apart. The assets themselves stay."""
        self.may_change(*sorted(self.stack_assets(stack_id) or ()), taking_off=True)
        self._request("DELETE", f"/stacks/{_uuid(stack_id)}", asset_scoped=True)

    def free_bytes(self) -> int:
        raw = self._request("GET", "/server/storage", asset_scoped=False)
        return int(self._parse(_Storage, raw, asset_scoped=False).diskAvailableRaw)

    # -- listing ------------------------------------------------------------

    def iter_assets(
        self,
        *,
        page_size: int = 250,
        updated_after: str | None = None,
        start: str | None = None,
        album_id: str | None = None,
        tag_ids: list[str] | None = None,
        person_id: str | None = None,
    ) -> Iterator[tuple[list[AssetRef], str | None]]:
        """Yield (page of assets, resume token). Supports page and cursor paging.

        ``album_id`` limits it to one album, ``tag_ids`` to assets that
        have all of the tags (a tag below one of them counts as it),
        ``person_id`` to assets that show a person.
        """
        which: dict[str, Any] = {}
        if updated_after:
            which["updatedAfter"] = updated_after
        if album_id:
            which["albumIds"] = [_uuid(album_id)]
        if tag_ids:
            which["tagIds"] = [_uuid(t) for t in tag_ids]
        if person_id:
            which["personIds"] = [_uuid(person_id)]
        token = start
        while True:
            page, token = self._search(page_size, token, which, _SearchResponse)
            yield page, token
            if token is None:
                return

    def _search(
        self, size: int, token: str | None, which: dict[str, Any], model: type[_Lenient]
    ) -> tuple[list[Any], str | None]:
        """One page of a metadata search, and where the next one starts."""
        body: dict[str, Any] = {"size": size, "withDeleted": False, **which}
        if token is not None:
            if token.startswith("c:"):
                body["cursor"] = token[2:]
            else:
                body["page"] = int(token)
        raw = self._request("POST", "/search/metadata", asset_scoped=False, json=body)
        page = self._parse(model, raw, asset_scoped=False).assets
        nxt = "c:" + page.nextCursor if page.nextCursor else page.nextPage or None
        return list(page.items), nxt


class _CheckResult(_Lenient):
    id: str
    action: str
    assetId: str | None = None  # noqa: N815
    isTrashed: bool | None = None  # noqa: N815


class _BulkCheck(_Lenient):
    results: list[_CheckResult]


class _Uploaded(_Lenient):
    id: str
    status: str = "created"


class _Storage(_Lenient):
    diskAvailableRaw: int  # noqa: N815


def _upload_name(name: str, asset_id: str) -> str:
    """The original's base name, cleaned for a form field. Never logged."""
    base = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    base = _BAD_NAME.sub("", base)[:255]
    if not base or base in (".", ".."):
        return f"{asset_id}.bin"
    return base


def _fault(fault: FaultClass, code: ErrorCode) -> SiftarError:
    cls: type[SiftarError] = {
        FaultClass.ASSET: AssetFault,
        FaultClass.SERVICE: ServiceFault,
        FaultClass.AUTH: AuthFault,
    }.get(fault, SiftarError)
    return cls(code)


def _uuid(value: str) -> str:
    import uuid

    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise AssetFault(ErrorCode.HTTP_4XX) from None
