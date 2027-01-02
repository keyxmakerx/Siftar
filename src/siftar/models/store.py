"""The model store on disk, and model status in the database.

Layout under the models folder::

    manifests/<name>@<version>.toml   manifests the operator added
    staging/<name>/<version>/...      the fetcher's downloads, not yet verified
    store/<name>/<version>/...        verified files; workers mount this read-only
    receipts/<name>@<version>.json    what the fetcher did, as counts

The fetcher writes only to staging and receipts. It never opens the database,
so the one component with internet access has no access to library data.
The controller reads receipts, re-verifies files and records status.

A model version moves through: staged → verified → tested → active, or held.
Activating a version retires the previous one, which stays on disk for an
instant rollback.
"""

from __future__ import annotations

import enum
import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .. import safelog
from ..db import tx, utcnow
from ..failures import ErrorCode, FaultClass, SiftarError
from ..safelog import Event, Level, Ref
from .manifest import FileRole, Format, Manifest, ManifestError, load_manifest

MODEL_VERIFIED = Event("model.verified")
MODEL_REJECTED = Event("model.rejected", Level.WARNING)
MODEL_ACTIVATED = Event("model.activated")

CHUNK = 1024 * 1024
KEPT = "kept_by_operator"  # in test_result: you pressed "Keep current"


class ModelStatus(enum.StrEnum):
    STAGED = "staged"
    VERIFIED = "verified"
    TESTED = "tested"
    ACTIVE = "active"
    HELD = "held"
    RETIRED = "retired"
    DELETING = "deleting"  # the fetcher is removing its files (delete.py)


class ModelError(SiftarError):
    fault = FaultClass.SIFTAR


class Mismatch(enum.StrEnum):
    MISSING = "missing"
    SIZE = "size"
    HASH = "hash"
    FORMAT = "format"
    UNLOCKED = "unlocked"


@dataclass
class VerifyResult:
    files: int = 0
    bytes: int = 0
    problems: dict[str, Mismatch] = field(default_factory=dict)  # file path -> problem

    @property
    def ok(self) -> bool:
        return not self.problems and self.files > 0


def sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


GGML_MAGIC = b"lmgg"


def sniff_ok(path: Path, role: FileRole, fmt: Format) -> bool:
    """Cheap content checks that back up the extension rules."""
    with path.open("rb") as fh:
        head = fh.read(4096)
    if head[:1] == b"\x80" or head[:2] == b"PK":
        return False  # pickle protocol header, or a zip (torch checkpoints)
    if fmt is Format.GGML:
        # whisper.cpp ggml: the magic 0x67676d6c, stored little-endian.
        return role is FileRole.MODEL and head[:4] == GGML_MAGIC
    if role in (FileRole.MODEL, FileRole.PROJECTOR) and path.suffix.lower() == ".gguf":
        return head[:4] == b"GGUF"
    if role in (FileRole.MODEL, FileRole.DETECTOR) and fmt is Format.ONNX:
        # ONNX is protobuf; field 1 (ir_version) is a varint, so the first byte is 0x08.
        return head[:1] == b"\x08"
    if role in (FileRole.LABELS, FileRole.CONFIG):
        if b"\x00" in head:
            return False
        try:
            head.decode("utf-8")
        except UnicodeDecodeError:
            # A multi-byte character may be cut at the 4096-byte boundary.
            head[:-4].decode("utf-8", errors="strict")
        return True
    return True


def rmtree_read_only(folder: Path) -> None:
    """Remove a stored version. ``promote`` makes its folders read-only, and
    nothing can be removed from a read-only folder, not even by its owner."""
    for p in (folder, *folder.rglob("*")):
        if p.is_dir() and not p.is_symlink():
            p.chmod(0o755)
    shutil.rmtree(folder)


class ModelStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.manifests = root / "manifests"
        self.staging = root / "staging"
        self.store = root / "store"
        self.receipts = root / "receipts"
        self.sources = root / "sources"  # converter inputs (safetensors), never loaded here

    def ensure(self) -> None:
        for d in (self.manifests, self.staging, self.store, self.receipts):
            d.mkdir(parents=True, exist_ok=True, mode=0o755)

    def staged_dir(self, m: Manifest) -> Path:
        return self.staging / m.name / m.version

    def final_dir(self, m: Manifest) -> Path:
        return self.store / m.name / m.version

    def manifest_path(self, name: str, version: str) -> Path:
        return self.manifests / f"{name}@{version}.toml"

    # -- manifests ----------------------------------------------------------

    def add_manifest(self, source: Path) -> Manifest:
        """Validate a manifest and copy it into the store."""
        m = load_manifest(source)
        self.ensure()
        dest = self.manifest_path(m.name, m.version)
        if dest.exists() and dest.read_bytes() != source.read_bytes():
            # A version's manifest never changes once added. Bump the version instead.
            raise ManifestError("this model version already exists with different contents")
        shutil.copyfile(source, dest)
        from .update import forget_removed

        forget_removed(self.root, m.name, m.version)
        return m

    def list_manifests(self) -> list[Manifest]:
        if not self.manifests.exists():
            return []
        out = []
        for p in sorted(self.manifests.glob("*.toml")):
            try:
                out.append(load_manifest(p))
            except (ManifestError, ValueError, OSError):
                continue
        return out

    def get_manifest(self, name: str, version: str) -> Manifest:
        return load_manifest(self.manifest_path(name, version))

    # -- verification -------------------------------------------------------

    def verify_dir(self, m: Manifest, folder: Path) -> VerifyResult:
        res = VerifyResult()
        for f in m.files:
            p = folder / f.path
            if f.sha256 is None or f.bytes is None:
                res.problems[f.path] = Mismatch.UNLOCKED
                continue
            if not p.is_file() or p.is_symlink():
                res.problems[f.path] = Mismatch.MISSING
                continue
            digest, size = sha256_file(p)
            res.files += 1
            res.bytes += size
            if size != f.bytes:
                res.problems[f.path] = Mismatch.SIZE
            elif digest != f.sha256:
                res.problems[f.path] = Mismatch.HASH
            elif not sniff_ok(p, f.role, m.format):
                res.problems[f.path] = Mismatch.FORMAT
        return res

    def promote(self, m: Manifest) -> VerifyResult:
        """Verify staged files and move them into the read-only store."""
        staged = self.staged_dir(m)
        res = self.verify_dir(m, staged)
        if not res.ok:
            safelog.emit(
                MODEL_REJECTED,
                model=Ref(m.name),
                files=len(m.files),
                problems=len(res.problems),
            )
            return res
        final = self.final_dir(m)
        final.parent.mkdir(parents=True, exist_ok=True)
        if final.exists():
            rmtree_read_only(final)
        os.replace(staged, final)
        for p in final.rglob("*"):
            p.chmod(0o444 if p.is_file() else 0o555)
        final.chmod(0o555)
        safelog.emit(MODEL_VERIFIED, model=Ref(m.name), files=res.files, bytes=res.bytes)
        return res

    def import_converted(self, folder: Path) -> tuple[Manifest, VerifyResult]:
        """Bring a converter's output folder into the store (no network).

        The folder holds exactly one locked manifest with ``[source] kind =
        "converted"`` and the files it lists. The files are copied to staging,
        checked against their SHA-256 and format, and promoted, as the fetcher
        does with downloads. Nothing in the folder is run or loaded.
        """
        tomls = sorted(folder.glob("*.toml"))
        if len(tomls) != 1 or tomls[0].is_symlink():
            raise ModelError(ErrorCode.INVARIANT)
        m = load_manifest(tomls[0])
        if not m.source.converted or not m.locked:
            raise ModelError(ErrorCode.INVARIANT)
        self.add_manifest(tomls[0])
        staged = self.staged_dir(m)
        if staged.exists():
            shutil.rmtree(staged)
        staged.mkdir(parents=True)
        for f in m.files:
            src = folder / f.path
            if not src.is_file() or src.is_symlink():
                raise ModelError(ErrorCode.INVARIANT)
            dest = staged / f.path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        return m, self.promote(m)

    def write_receipt(self, m: Manifest, *, files: int, nbytes: int) -> None:
        """Tell the controller a model is in the store (counts only).

        The fetcher role writes these; it has no database. The worker (or
        ``siftar models sync``/``test``) re-verifies the files and records them.
        """
        self.receipts.mkdir(parents=True, exist_ok=True, mode=0o755)
        receipt = {"name": m.name, "version": m.version, "files": files, "bytes": nbytes}
        path = self.receipts / f"{m.key}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(receipt, sort_keys=True))
        os.replace(tmp, path)

    def model_path(self, m: Manifest) -> Path:
        return self.final_dir(m) / m.model_file().path


# -- status in the database ---------------------------------------------------


def record(conn: sqlite3.Connection, m: Manifest, status: ModelStatus) -> None:
    files = json.dumps([{"path": f.path, "sha256": f.sha256, "bytes": f.bytes} for f in m.files])
    source = f"{m.source.kind}:{m.source.repo}@{m.source.revision}"
    styles = ",".join(s.value for s in m.styles)
    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, styles, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(name, version) DO UPDATE SET status = excluded.status,"
            " files = excluded.files, styles = excluded.styles, updated_at = excluded.updated_at"
            " WHERE models.status != 'deleting'",
            (m.name, m.version, files, source, status.value, styles, utcnow()),
        )


def status(conn: sqlite3.Connection, name: str, version: str) -> ModelStatus | None:
    row = conn.execute(
        "SELECT status FROM models WHERE name = ? AND version = ?", (name, version)
    ).fetchone()
    return None if row is None else ModelStatus(row["status"])


def record_test(
    conn: sqlite3.Connection, name: str, version: str, *, passed: bool, counts: dict[str, int]
) -> None:
    """Store a self-test result (counts only). Called by the test runner."""
    if status(conn, name, version) not in (ModelStatus.VERIFIED, ModelStatus.TESTED):
        raise ModelError(ErrorCode.INVARIANT)
    new = ModelStatus.TESTED if passed else ModelStatus.HELD
    with tx(conn):
        conn.execute(
            "UPDATE models SET status = ?, test_result = ?, updated_at = ? WHERE name = ? AND"
            " version = ?",
            (new.value, json.dumps({"passed": passed, **counts}), utcnow(), name, version),
        )


def active_version(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute(
        "SELECT version FROM models WHERE name = ? AND status = 'active'", (name,)
    ).fetchone()
    return None if row is None else str(row["version"])


def is_text_model(conn: sqlite3.Connection, name: str, version: str) -> bool:
    """True for a model that writes text (describes pictures, hears speech)
    instead of scoring labels: its weights are GGUF or whisper's ggml."""
    row = conn.execute(
        "SELECT files FROM models WHERE name = ? AND version = ?", (name, version)
    ).fetchone()
    if row is None:
        return False
    return any(str(f.get("path", "")).endswith((".gguf", ".bin")) for f in json.loads(row["files"]))


def activate(conn: sqlite3.Connection, name: str, version: str) -> None:
    """Make a tested version active. The previous active version is retired."""
    st = status(conn, name, version)
    if st not in (ModelStatus.TESTED, ModelStatus.RETIRED):
        # Only a version that passed its self-test (or was active before) can go live.
        raise ModelError(ErrorCode.INVARIANT)
    with tx(conn):
        activate_in_tx(conn, name, version)
    safelog.emit(MODEL_ACTIVATED, model=Ref(name))


def activate_in_tx(conn: sqlite3.Connection, name: str, version: str) -> None:
    """The two updates behind activate(), for callers that hold a transaction."""
    conn.execute(
        "UPDATE models SET status = 'retired', updated_at = ? WHERE name = ? AND status = 'active'",
        (utcnow(), name),
    )
    conn.execute(
        "UPDATE models SET status = 'active', updated_at = ? WHERE name = ? AND version = ?",
        (utcnow(), name, version),
    )


def mark_deleting_in_tx(conn: sqlite3.Connection, name: str, version: str) -> None:
    """Off for good: nothing tests, switches on or records it from here on."""
    conn.execute(
        "UPDATE models SET status = 'deleting', updated_at = ? WHERE name = ? AND version = ?",
        (utcnow(), name, version),
    )


def hold(conn: sqlite3.Connection, name: str, version: str) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE models SET status = 'held', updated_at = ? WHERE name = ? AND version = ?"
            " AND status NOT IN ('active', 'deleting')",
            (utcnow(), name, version),
        )


def rollback(conn: sqlite3.Connection, name: str) -> str | None:
    """Re-activate the most recently retired version. Returns it, or None."""
    row = conn.execute(
        "SELECT version FROM models WHERE name = ? AND status = 'retired'"
        " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (name,),
    ).fetchone()
    if row is None:
        return None
    current = active_version(conn, name)
    activate(conn, name, row["version"])
    if current is not None:
        hold(conn, name, current)
    return str(row["version"])


def kept_by_operator(conn: sqlite3.Connection, name: str, version: str) -> bool:
    row = conn.execute(
        "SELECT test_result FROM models WHERE name = ? AND version = ? AND status = 'held'",
        (name, version),
    ).fetchone()
    return bool(row and row["test_result"] and json.loads(row["test_result"]).get(KEPT))


def sync_receipts(conn: sqlite3.Connection, store: ModelStore) -> dict[str, int]:
    """Import the fetcher's receipts: re-verify each model and record its status."""
    counts = {"verified": 0, "rejected": 0, "skipped": 0}
    if not store.receipts.exists():
        return counts
    for r in sorted(store.receipts.glob("*.json")):
        try:
            data = json.loads(r.read_text())
            m = store.get_manifest(str(data["name"]), str(data["version"]))
        except (OSError, ValueError, KeyError):
            counts["skipped"] += 1
            continue
        if status(conn, m.name, m.version) in (
            ModelStatus.VERIFIED,
            ModelStatus.TESTED,
            ModelStatus.ACTIVE,
            ModelStatus.RETIRED,
            ModelStatus.DELETING,
        ):
            counts["skipped"] += 1
            continue
        if kept_by_operator(conn, m.name, m.version):
            counts["skipped"] += 1  # "Keep current" stands until "Test again"
            continue
        # Never trust the receipt alone: check the files in the store again.
        res = store.verify_dir(m, store.final_dir(m))
        if res.ok:
            record(conn, m, ModelStatus.VERIFIED)
            counts["verified"] += 1
        else:
            record(conn, m, ModelStatus.HELD)
            counts["rejected"] += 1
    return counts
