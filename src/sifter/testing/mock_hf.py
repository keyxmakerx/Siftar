"""A pretend Hugging Face for fetcher tests: tree listings, files and CDN redirects.

The files are tiny stand-ins (a few bytes shaped like ONNX, GGUF or CSV), not
real models.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

import httpx

REPO = "example-org/example-tagger"
REVISION = "0123456789abcdef0123456789abcdef01234567"

FAKE_ONNX = b"\x08\x07" + b"\x00fake-onnx-model-bytes" * 64
FAKE_LABELS = b"tag_id,name,category\n0,sky,0\n1,tree,0\n2,dog,0\n"
FAKE_GGUF = b"GGUF" + b"\x03\x00\x00\x00fake-gguf" * 32


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def git_oid(b: bytes) -> str:
    h = hashlib.sha1(usedforsecurity=False)
    h.update(b"blob %d\0" % len(b))
    h.update(b)
    return h.hexdigest()


@dataclass
class MockHF:
    files: dict[str, bytes] = field(
        default_factory=lambda: {"model.onnx": FAKE_ONNX, "selected_tags.csv": FAKE_LABELS}
    )
    lfs: set[str] = field(default_factory=lambda: {"model.onnx"})
    tamper: set[str] = field(default_factory=set)  # serve changed bytes for these paths
    redirect_to: str = "https://cdn-lfs.hf.co"
    requests: list[str] = field(default_factory=list)
    # Later commits of the same repo (commit -> files), and where each branch points.
    revisions: dict[str, dict[str, bytes]] = field(default_factory=dict)
    heads: dict[str, str] = field(default_factory=lambda: {"main": REVISION})

    def publish(self, commit: str, files: dict[str, bytes], branch: str = "main") -> None:
        """Pretend upstream pushed a new commit to ``branch``."""
        self.revisions[commit] = files
        self.heads[branch] = commit

    def files_at(self, commit: str) -> dict[str, bytes] | None:
        return self.files if commit == REVISION else self.revisions.get(commit)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        # No identifying headers may be sent.
        assert "authorization" not in request.headers
        assert request.headers["user-agent"].startswith("sifter-fetcher/")
        path = request.url.path
        m = re.fullmatch(rf"/api/models/{REPO}/revision/(.+)", path)
        if m:
            head = self.heads.get(m.group(1))
            if head is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"id": REPO, "sha": head})
        m = re.fullmatch(rf"/api/models/{REPO}/tree/([0-9a-f]{{40}})", path)
        if m:
            files = self.files_at(m.group(1))
            if files is None:
                return httpx.Response(404)
            items = []
            for p, data in files.items():
                item = {"type": "file", "path": p, "size": len(data), "oid": git_oid(data)}
                if p in self.lfs:
                    item["lfs"] = {"oid": sha256(data), "size": len(data), "pointerSize": 130}
                items.append(item)
            items.append({"type": "directory", "path": "extras", "oid": "0" * 40, "size": 0})
            return httpx.Response(200, json=items)
        m = re.fullmatch(rf"/{REPO}/resolve/([0-9a-f]{{40}})/(.+)", path)
        if m and request.url.host == "huggingface.co":
            commit, p = m.group(1), m.group(2)
            if p in self.lfs:
                return httpx.Response(
                    302, headers={"location": f"{self.redirect_to}/blob/{commit}/{p}"}
                )
            return self._file(commit, p)
        m = re.fullmatch(r"/blob/([0-9a-f]{40})/(.+)", path)
        if m:
            return self._file(m.group(1), m.group(2))
        return httpx.Response(404)

    def _file(self, commit: str, p: str) -> httpx.Response:
        data = (self.files_at(commit) or {}).get(p)
        if data is None:
            return httpx.Response(404)
        if p in self.tamper:
            data = data[:-1] + bytes([data[-1] ^ 1])
        return httpx.Response(200, content=data)
