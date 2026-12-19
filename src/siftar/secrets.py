"""Secrets: Immich API keys read from one known folder.

A missing or unreadable key never crashes Siftar. It means the job is paused,
waiting for a key (a v1 lesson). Keys are re-read before each batch, so
rotation is swapping the file. Key values are never logged or stored.
"""

from __future__ import annotations

import stat
from pathlib import Path

from .failures import ErrorCode, FaultClass, SiftarError


class SecretMissing(SiftarError):
    fault = FaultClass.AUTH
    code = ErrorCode.SECRET_MISSING


class SecretStore:
    def __init__(self, folder: Path, *, require_private: bool = True) -> None:
        self.folder = folder
        self.require_private = require_private

    def read(self, name: str) -> str:
        """Return the secret, or raise SecretMissing."""
        if "/" in name or name.startswith("."):
            raise SecretMissing()
        path = self.folder / name
        try:
            st = path.lstat()
        except OSError:
            raise SecretMissing() from None
        # A bind mount of a missing file turns into a directory. Treat as missing.
        if not stat.S_ISREG(st.st_mode):
            raise SecretMissing()
        if self.require_private and st.st_mode & 0o077:
            # Group- or world-readable keys are refused, not used.
            raise SecretMissing()
        try:
            value = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            raise SecretMissing() from None
        if not value or "\n" in value:
            raise SecretMissing()
        return value
