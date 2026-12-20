"""The worker's keyring: seals Immich API keys typed on the web page.

The worker owns an X25519 key pair. The private half stays in a folder only
the worker mounts (``Config.keyring_path``); the public half goes into the
database. The web page's service seals each API key to that public key, so it
can store keys but never read one back. Only the worker, which talks to
Immich, can open them. A copy of the database alone holds no usable key.

Sealed format: ``v1.<key id>.<base64url(ephemeral public | nonce | ciphertext)>``.
The cipher is AES-256-GCM with a key from HKDF-SHA256 over the X25519 shared
secret. The server's name and URL are the associated data, so a sealed key
copied onto another server, or a server whose URL was changed behind
Siftar's back, won't open. Key values are never logged, stored in the clear,
or sent back.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import stat
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import safelog
from .config import Config
from .db import kv_get, kv_set, tx, utcnow
from .failures import ErrorCode, FaultClass, SiftarError
from .safelog import Event, Level

PUBLIC_KV = "keyring.public"
CHANGED_KV = "keyring.changed_at"
KEY_FILE = "servers.x25519"
_INFO = b"siftar sealed immich key v1"
_RAW = serialization.Encoding.Raw

KEYRING_READY = Event("keyring.ready")
KEYRING_CREATED = Event("keyring.created")
KEYRING_CHANGED = Event("keyring.changed", Level.WARNING)
KEYRING_UNAVAILABLE = Event("keyring.unavailable", Level.WARNING)


class KeyringError(SiftarError):
    fault = FaultClass.AUTH
    code = ErrorCode.SECRET_MISSING


def key_id(public: bytes) -> str:
    return hashlib.sha256(public).hexdigest()[:12]


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _derive(shared: bytes, eph: bytes, recipient: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=eph + recipient, info=_INFO).derive(
        shared
    )


# -- the web side: public key only -------------------------------------------


def public_key(conn: sqlite3.Connection) -> bytes | None:
    v = kv_get(conn, PUBLIC_KV)
    if not v:
        return None
    try:
        raw = _unb64(v)
    except ValueError:
        return None
    return raw if len(raw) == 32 else None


def binding(name: str, url: str) -> bytes:
    """What a sealed key is tied to: one server name at one URL."""
    return _INFO + b"\n" + name.encode() + b"\n" + url.encode()


def seal(public: bytes, secret: str, *, bind: bytes) -> str:
    """Seal ``secret`` so that only the holder of the private key can open it."""
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(_RAW, serialization.PublicFormat.Raw)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(public))
    nonce = os.urandom(12)
    ct = AESGCM(_derive(shared, eph_pub, public)).encrypt(nonce, secret.encode(), bind)
    return f"v1.{key_id(public)}.{_b64(eph_pub + nonce + ct)}"


def sealed_key_id(sealed: str) -> str | None:
    parts = sealed.split(".")
    return parts[1] if len(parts) == 3 and parts[0] == "v1" else None


# -- the worker side ---------------------------------------------------------


class Keyring:
    """The worker's private key. Created on first use, 0600 in a 0700 folder.

    ``forbid`` is a folder the keyring must not sit in: Siftar's data folder,
    which the web service mounts. A keyring there is refused, never used.
    """

    def __init__(self, folder: Path, *, forbid: Path | None = None) -> None:
        self.folder = folder
        self.forbid = forbid
        self._private: X25519PrivateKey | None = None

    @classmethod
    def for_config(cls, cfg: Config) -> Keyring:
        return cls(cfg.keyring_path, forbid=cfg.siftar.data_dir)

    def _check_place(self) -> None:
        if self.forbid is None:
            return
        try:
            here = self.folder.resolve()
            data = self.forbid.resolve()
        except OSError:
            raise KeyringError() from None
        if here == data or data in here.parents:
            raise KeyringError()

    @property
    def path(self) -> Path:
        return self.folder / KEY_FILE

    def _load(self) -> X25519PrivateKey:
        if self._private is not None:
            return self._private
        self._check_place()
        p = self.path
        try:
            st = p.lstat()
        except FileNotFoundError:
            return self._create()
        except OSError:
            raise KeyringError() from None
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077:
            # A key others can read is refused, like API key files.
            raise KeyringError()
        try:
            raw = p.read_bytes()
        except OSError:
            raise KeyringError() from None
        if len(raw) != 32:
            raise KeyringError()
        self._private = X25519PrivateKey.from_private_bytes(raw)
        return self._private

    def _create(self) -> X25519PrivateKey:
        try:
            self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            key = X25519PrivateKey.generate()
            raw = key.private_bytes(
                _RAW, serialization.PrivateFormat.Raw, serialization.NoEncryption()
            )
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
        except FileExistsError:
            return self._load()
        except OSError:
            raise KeyringError() from None
        safelog.emit(KEYRING_CREATED)
        self._private = key
        return key

    def public(self) -> bytes:
        return self._load().public_key().public_bytes(_RAW, serialization.PublicFormat.Raw)

    def publish(self, conn: sqlite3.Connection) -> bool:
        """Put the public key in the database for the web page. False if unavailable."""
        try:
            pub = self.public()
        except KeyringError:
            safelog.emit(KEYRING_UNAVAILABLE)
            return False
        want = _b64(pub)
        had = kv_get(conn, PUBLIC_KV)
        if had != want:
            # A different key pair than the one keys were sealed to (the keyring
            # folder was lost or swapped). Keys sealed to the old one stay sealed:
            # their servers wait for the key to be typed again.
            with tx(conn):
                kv_set(conn, PUBLIC_KV, want)
                if had:
                    kv_set(conn, CHANGED_KV, utcnow())
            safelog.emit(KEYRING_CHANGED if had else KEYRING_READY)
        return True

    def open(self, sealed: str, *, bind: bytes) -> str:
        """Open a sealed key, or raise KeyringError (never says why)."""
        priv = self._load()
        pub = self.public()
        parts = sealed.split(".")
        if len(parts) != 3 or parts[0] != "v1" or parts[1] != key_id(pub):
            raise KeyringError()
        try:
            blob = _unb64(parts[2])
        except ValueError:
            raise KeyringError() from None
        if len(blob) < 32 + 12 + 16:
            raise KeyringError()
        eph, nonce, ct = blob[:32], blob[32:44], blob[44:]
        try:
            shared = priv.exchange(X25519PublicKey.from_public_bytes(eph))
            value = AESGCM(_derive(shared, eph, pub)).decrypt(nonce, ct, bind).decode()
        except (InvalidTag, ValueError, UnicodeDecodeError):
            raise KeyringError() from None
        if not value or "\n" in value:
            raise KeyringError()
        return value
