"""The model fetcher: the only part of Siftar that talks to the internet.

It downloads pinned model files from Hugging Face into staging, checks every
byte against the manifest's SHA-256 while streaming, and promotes the files
into the store only when all of them match. It sends no credentials and no
information about the library, which it can't see: it has no database, no
Immich key and no library access.

Every request and every redirect hop must be HTTPS to an allowed Hugging Face
host. Anything else is refused before a byte is sent.
"""

from __future__ import annotations

import enum
import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from .. import __version__, safelog
from ..failures import ErrorCode, FaultClass, SiftarError
from ..safelog import Event, Level, Ref
from .manifest import Manifest, ModelFile
from .store import CHUNK, ModelStore, VerifyResult

FETCH_START = Event("fetch.started")
FETCH_FILE = Event("fetch.file")
FETCH_DONE = Event("fetch.done")
FETCH_REFUSED = Event("fetch.refused", Level.WARNING)

HF_BASE = "https://huggingface.co"
# Hugging Face serves large files from its CDN and Xet storage after a redirect.
ALLOWED_HOST_SUFFIXES: tuple[str, ...] = ("huggingface.co", "hf.co")
MAX_REDIRECTS = 5
USER_AGENT = f"siftar-fetcher/{__version__}"
_COMMIT = re.compile(r"[0-9a-f]{40}")


class FetchError(SiftarError):
    fault = FaultClass.SERVICE


class Refusal(enum.StrEnum):
    HOST = "host"
    SCHEME = "scheme"
    TOO_MANY_REDIRECTS = "too_many_redirects"
    TOO_LARGE = "too_large"
    HASH = "hash"
    LISTING = "listing"
    UNLOCKED = "unlocked"
    CONVERTED = "converted"  # made locally by the converter; nothing to download


class Refused(SiftarError):
    """A download was refused for safety. Never retried automatically."""

    fault = FaultClass.ASSET
    code = ErrorCode.MODEL_OUTPUT

    def __init__(self, why: Refusal) -> None:
        self.why = why
        super().__init__()


def host_allowed(url: str) -> bool:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.username
        or parts.password
        or parts.port
        not in (
            None,
            443,
        )
    ):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in ALLOWED_HOST_SUFFIXES)


@dataclass
class FetchReport:
    files: int = 0
    bytes: int = 0
    refused: dict[str, Refusal] = field(default_factory=dict)
    verify: VerifyResult | None = None

    @property
    def ok(self) -> bool:
        return not self.refused and self.verify is not None and self.verify.ok


class Fetcher:
    def __init__(
        self,
        store: ModelStore,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 60.0,
        base_url: str = HF_BASE,
        on_progress: Callable[[int], None] | None = None,
    ) -> None:
        if not host_allowed(base_url):
            raise Refused(Refusal.HOST)
        self.store = store
        self.base = base_url.rstrip("/")
        self.on_progress = on_progress
        self._http = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(timeout_s, read=timeout_s * 2),
            follow_redirects=False,  # every hop is checked by hand
            headers={"user-agent": USER_AGENT},
            trust_env=True,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Fetcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- HTTP with checked redirects ---------------------------------------

    def _get(self, url: str, *, stream: bool) -> httpx.Response:
        for _ in range(MAX_REDIRECTS + 1):
            if not host_allowed(url):
                safelog.emit(FETCH_REFUSED, reason=Refusal.HOST)
                raise Refused(Refusal.HOST)
            req = self._http.build_request("GET", url)
            try:
                resp = self._http.send(req, stream=stream)
            except httpx.TimeoutException:
                raise FetchError(ErrorCode.TIMEOUT) from None
            except httpx.TransportError:
                raise FetchError(ErrorCode.CONNECT) from None
            if resp.is_redirect:
                loc = resp.headers.get("location", "")
                resp.close()
                url = urljoin(url, loc)
                continue
            if resp.status_code >= 400:
                resp.close()
                code = ErrorCode.HTTP_5XX if resp.status_code >= 500 else ErrorCode.HTTP_4XX
                raise FetchError(code)
            return resp
        safelog.emit(FETCH_REFUSED, reason=Refusal.TOO_MANY_REDIRECTS)
        raise Refused(Refusal.TOO_MANY_REDIRECTS)

    def _tree(self, m: Manifest) -> dict[str, dict[str, Any]]:
        repo = m.source.repo
        url = f"{self.base}/api/models/{repo}/tree/{m.source.revision}?recursive=true"
        resp = self._get(url, stream=False)
        try:
            items = resp.json()
        except ValueError:
            raise FetchError(ErrorCode.BAD_RESPONSE) from None
        if not isinstance(items, list):
            raise FetchError(ErrorCode.BAD_RESPONSE)
        return {
            str(i["path"]): i
            for i in items
            if isinstance(i, dict) and i.get("type") == "file" and "path" in i
        }

    # -- head: the newest commit on a followed branch ---------------------

    def head(self, m: Manifest) -> str:
        """The commit a manifest's followed branch points at now (one small request)."""
        if m.source.track is None:
            raise Refused(Refusal.LISTING)
        branch = quote(m.source.track, safe="")
        resp = self._get(f"{self.base}/api/models/{m.source.repo}/revision/{branch}", stream=False)
        try:
            sha = resp.json().get("sha")
        except (ValueError, AttributeError):
            raise FetchError(ErrorCode.BAD_RESPONSE) from None
        if not isinstance(sha, str) or not _COMMIT.fullmatch(sha):
            raise FetchError(ErrorCode.BAD_RESPONSE)
        return sha

    # -- lock: fill in hashes and sizes from the pinned commit ---------------

    def lock(self, m: Manifest) -> Manifest:
        """Return the manifest with every file's SHA-256 and size filled in.

        Large files take their SHA-256 from Hugging Face's LFS listing at the
        pinned commit. Small files are downloaded once and checked against
        their git blob id from the same listing. A hash already in the
        manifest must agree, or locking is refused.
        """
        if m.source.converted:
            raise Refused(Refusal.CONVERTED)
        tree = self._tree(m)
        files: list[ModelFile] = []
        for f in m.files:
            entry = tree.get(f.path)
            if entry is None:
                raise Refused(Refusal.LISTING)
            lfs = entry.get("lfs") if isinstance(entry.get("lfs"), dict) else None
            if lfs:
                sha, size = str(lfs.get("oid", "")), int(lfs.get("size", 0))
            else:
                data = self._small(m, f.path, int(entry.get("size", 0)))
                if _git_blob_id(data) != entry.get("oid"):
                    raise Refused(Refusal.LISTING)
                sha, size = hashlib.sha256(data).hexdigest(), len(data)
            if f.sha256 is not None and f.sha256 != sha:
                raise Refused(Refusal.HASH)
            files.append(f.model_copy(update={"sha256": sha, "bytes": size}))
        return m.model_copy(update={"files": files})

    def _small(self, m: Manifest, path: str, size: int) -> bytes:
        if size > 8 * 1024 * 1024:
            raise Refused(Refusal.TOO_LARGE)
        resp = self._get(self._file_url(m, path), stream=True)
        try:
            data = b""
            for chunk in resp.iter_bytes(CHUNK):
                data += chunk
                if len(data) > size:
                    raise Refused(Refusal.TOO_LARGE)
        finally:
            resp.close()
        return data

    def _file_url(self, m: Manifest, path: str) -> str:
        return f"{self.base}/{m.source.repo}/resolve/{m.source.revision}/{quote(path)}"

    # -- fetch: download into staging, verify, promote ----------------------

    def fetch(self, m: Manifest) -> FetchReport:
        if m.source.converted:
            raise Refused(Refusal.CONVERTED)
        if not m.locked:
            raise Refused(Refusal.UNLOCKED)
        self.store.ensure()
        rep = FetchReport()
        staged = self.store.staged_dir(m)
        staged.mkdir(parents=True, exist_ok=True)
        safelog.emit(FETCH_START, model=Ref(m.name), files=len(m.files))
        for f in m.files:
            try:
                n = self._download(m, f, staged / f.path)
            except Refused as r:
                rep.refused[f.path] = r.why
                safelog.emit(FETCH_REFUSED, model=Ref(m.name), reason=r.why)
                continue
            rep.files += 1
            rep.bytes += n
            safelog.emit(FETCH_FILE, model=Ref(m.name), bytes=n)
        if rep.refused:
            return rep
        rep.verify = self.store.promote(m)
        if rep.ok:
            self._write_receipt(m, rep)
        safelog.emit(FETCH_DONE, model=Ref(m.name), files=rep.files, bytes=rep.bytes, ok=rep.ok)
        return rep

    def _download(self, m: Manifest, f: ModelFile, dest: Path) -> int:
        assert f.sha256 is not None and f.bytes is not None
        return self._stream_to(self._file_url(m, f.path), dest, f.sha256, f.bytes)

    def _stream_to(self, url: str, dest: Path, sha256: str, size: int) -> int:
        """Stream one URL into ``dest``, refusing more than ``size`` bytes or a wrong hash."""
        if dest.exists():
            # Already downloaded by an earlier run and intact: keep it.
            h0 = hashlib.sha256()
            with dest.open("rb") as fh:
                while chunk := fh.read(CHUNK):
                    h0.update(chunk)
            if h0.hexdigest() == sha256:
                return dest.stat().st_size
            dest.unlink()
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".partial")
        h = hashlib.sha256()
        n = 0
        resp = self._get(url, stream=True)
        try:
            with part.open("wb") as out:
                for chunk in resp.iter_bytes(CHUNK):
                    n += len(chunk)
                    if n > size:
                        raise Refused(Refusal.TOO_LARGE)
                    h.update(chunk)
                    out.write(chunk)
                    if self.on_progress:
                        self.on_progress(len(chunk))
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        finally:
            resp.close()
        if h.hexdigest() != sha256 or n != size:
            part.unlink(missing_ok=True)
            raise Refused(Refusal.HASH)
        os.replace(part, dest)
        return n

    # -- fetch-source: one pinned safetensors file for the converter ----------

    def fetch_source(self, recipe: Any) -> Path | None:
        """Download a converter recipe's source file into ``<models>/sources``.

        Only a ``.safetensors`` path is accepted (the recipe schema checks it
        too); size and SHA-256 are checked while streaming, and a mismatch
        leaves nothing behind. The file is data only: nothing here opens it.
        """
        if not recipe.path.endswith(".safetensors"):
            raise Refused(Refusal.LISTING)
        dest = self.store.sources / recipe.filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"{self.base}/{recipe.repo}/resolve/{recipe.revision}/{quote(recipe.path)}"
        try:
            n = self._stream_to(url, dest, recipe.sha256, recipe.bytes)
        except Refused as r:
            safelog.emit(FETCH_REFUSED, model=Ref(recipe.name), reason=r.why)
            return None
        safelog.emit(FETCH_FILE, model=Ref(recipe.name), bytes=n)
        return dest

    def _write_receipt(self, m: Manifest, rep: FetchReport) -> None:
        receipt = {"name": m.name, "version": m.version, "files": rep.files, "bytes": rep.bytes}
        path = self.store.receipts / f"{m.key}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(receipt, sort_keys=True))
        os.replace(tmp, path)


def _git_blob_id(data: bytes) -> str:
    h = hashlib.sha1(usedforsecurity=False)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()
