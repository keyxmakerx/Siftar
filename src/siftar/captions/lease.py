"""The files the worker and the captioner service share in their RAM disk.

``want.json`` (written by the worker): which model to run and until when.
``status.json`` (written by the captioner): what it is doing, with counts and
codes only. ``llama.sock``: the model server's socket.

Neither side trusts what the other wrote: every field is checked, and the
captioner looks the model up by name and version in its read-only model store,
never by a path from the file.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

WANT = "want.json"
STATUS = "status.json"
SOCK = "llama.sock"
MAX_BYTES = 2048

BACKENDS = ("cpu", "vulkan", "rocm")
STATES = ("starting", "ready", "failed", "stopped")
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,63}$")
_CODE = re.compile(r"^[a-z_]{1,40}$")


@dataclass(frozen=True)
class Lease:
    model: str
    version: str
    backend: str
    until: float  # unix time

    @property
    def key(self) -> str:
        return f"{self.model}@{self.version}"


@dataclass(frozen=True)
class Status:
    state: str
    model: str = ""  # name@version, when one is loaded
    backend: str = ""
    code: str = ""  # why it failed
    restarts: int = 0
    exit_code: int | None = None
    at: float = 0.0


def _write(path: Path, body: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(body, sort_keys=True))
    os.replace(tmp, path)


def _read(path: Path) -> dict | None:
    try:
        if path.is_symlink() or path.stat().st_size > MAX_BYTES:
            return None
        body = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def write_lease(run_dir: Path, lease: Lease) -> None:
    _write(run_dir / WANT, asdict(lease))


def drop_lease(run_dir: Path) -> None:
    (run_dir / WANT).unlink(missing_ok=True)


def read_lease(run_dir: Path) -> Lease | None:
    b = _read(run_dir / WANT)
    if b is None or set(b) != {"model", "version", "backend", "until"}:
        return None
    model, version, backend, until = b["model"], b["version"], b["backend"], b["until"]
    if not (isinstance(model, str) and _NAME.match(model)):
        return None
    if not (isinstance(version, str) and _VERSION.match(version)):
        return None
    if backend not in BACKENDS:
        return None
    if isinstance(until, bool) or not isinstance(until, int | float):
        return None
    return Lease(model, version, backend, float(until))


def write_status(run_dir: Path, status: Status) -> None:
    _write(run_dir / STATUS, asdict(status))


def read_status(run_dir: Path) -> Status | None:
    b = _read(run_dir / STATUS)
    if b is None or b.get("state") not in STATES:
        return None
    model = b.get("model", "")
    if not isinstance(model, str) or (model and not re.match(r"^[a-z0-9@.+-]{1,100}$", model)):
        model = ""
    backend = b.get("backend", "")
    code = b.get("code", "")
    restarts = b.get("restarts", 0)
    exit_code = b.get("exit_code")
    at = b.get("at", 0.0)
    return Status(
        state=b["state"],
        model=model,
        backend=backend if backend in BACKENDS else "",
        code=code if isinstance(code, str) and _CODE.match(code) else "",
        restarts=restarts if isinstance(restarts, int) and not isinstance(restarts, bool) else 0,
        exit_code=exit_code
        if isinstance(exit_code, int) and not isinstance(exit_code, bool)
        else None,
        at=float(at) if isinstance(at, int | float) and not isinstance(at, bool) else 0.0,
    )
