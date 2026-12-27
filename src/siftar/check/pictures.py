"""The RAM disk where pictures wait to be looked at: those of a round, and the
small ones of the open Photos page.

The worker writes them, the web service reads them; it is the only thing the
two share besides the database. Files are re-encoded copies without metadata,
under random names that only the database knows. A folder that is not on
tmpfs is refused, so a picture never reaches a real disk.
"""

from __future__ import annotations

import io
import os
import re
from collections.abc import Callable
from pathlib import Path

from ..failures import AssetFault, ErrorCode
from ..scoring.imaging import decode

MAX_SIDE = 960
QUALITY = 82
RAM = frozenset({"tmpfs", "ramfs"})
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_MOUNTINFO = Path("/proc/self/mountinfo")


def _fs_type(path: Path) -> str | None:
    best, kind = -1, None
    real = str(path.resolve())
    for line in _MOUNTINFO.read_text().splitlines():
        left, _, right = line.partition(" - ")
        mount = left.split(" ")[4].replace("\\040", " ")
        inside = real == mount or real.startswith(mount.rstrip("/") + "/")
        if inside and len(mount) >= best:
            best, kind = len(mount), right.split(" ")[0]
    return kind


def problem(folder: Path) -> str | None:
    """Why pictures can't be kept here, or None if they can."""
    try:
        if not folder.is_dir():
            return "pictures_no_folder"
        if _fs_type(folder) not in RAM:
            return "pictures_not_ram"
    except (OSError, IndexError):
        return "pictures_no_folder"
    return None if os.access(folder, os.R_OK | os.W_OK | os.X_OK) else "pictures_no_folder"


def shrink(data: bytes, side: int = MAX_SIDE) -> bytes:
    """A preview as a small JPEG with no metadata."""
    img = decode(data, target=side)
    img.thumbnail((side, side))
    img.info = {}  # Pillow would write a comment found here into the new file
    buf = io.BytesIO()
    try:
        img.save(buf, format="JPEG", quality=QUALITY)
    except (OSError, ValueError):
        raise AssetFault(ErrorCode.DECODE) from None
    return buf.getvalue()


def _path(folder: Path, token: str) -> Path:
    if not _TOKEN.fullmatch(token):
        raise ValueError("token")
    return folder / f"{token}.jpg"


def put(folder: Path, token: str, data: bytes) -> None:
    if problem(folder) is not None:
        raise OSError("pictures folder")
    dest = _path(folder, token)
    tmp = dest.with_suffix(".part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    tmp.replace(dest)


def get(folder: Path, token: str) -> bytes | None:
    try:
        return _path(folder, token).read_bytes()
    except OSError:
        return None


def has(folder: Path, token: str) -> bool:
    return _path(folder, token).is_file()


def drop(folder: Path, token: str) -> None:
    _path(folder, token).unlink(missing_ok=True)


def sweep(folder: Path, keep: Callable[[], set[str]]) -> int:
    """Delete every picture whose token isn't in ``keep()``.

    The folder is listed before the database is asked: a token is always saved
    before its file is written, so a file the worker is just adding stays."""
    if not folder.is_dir():
        return 0
    files = [p for p in folder.iterdir() if p.suffix in (".jpg", ".part")]
    if not files:
        return 0
    wanted = keep()
    gone = [p for p in files if p.stem not in wanted]
    for p in gone:
        p.unlink(missing_ok=True)
    return len(gone)
