"""Instances: building clients from config and pinning their identity.

Each instance's server version and key owner are pinned. Every batch checks
them again, so a swapped URL or key stops the job instead of sending data to
the wrong place. After an Immich upgrade, the operator re-pins on purpose.
"""

from __future__ import annotations

import sqlite3

import httpx

from . import safelog
from .config import Config, InstanceConfig
from .db import tx, utcnow
from .failures import ErrorCode, FaultClass, SiftarError
from .health import BreakerConfig, CircuitBreaker
from .immich.client import Identity, ImmichClient
from .keyring import Keyring, KeyringError, binding
from .rails import PauseReason, RailTripped
from .safelog import Event, Level, Ref
from .secrets import SecretMissing, SecretStore

INSTANCE_PINNED = Event("instance.pinned")
IDENTITY_CHANGED = Event("instance.identity_changed", Level.ERROR)


class IdentityChanged(SiftarError):
    fault = FaultClass.SERVICE
    code = ErrorCode.IDENTITY_CHANGED


def make_client(
    cfg: Config,
    inst: InstanceConfig,
    *,
    breaker: CircuitBreaker | None = None,
    transport: httpx.BaseTransport | None = None,
    secrets: SecretStore | None = None,
    keyring: Keyring | None = None,
) -> ImmichClient:
    key = read_key(cfg, inst, secrets=secrets, keyring=keyring)
    br = breaker or CircuitBreaker(
        inst.name,
        BreakerConfig(
            consecutive_failures=cfg.breaker.consecutive_failures,
            cooldown_s=cfg.breaker.cooldown_s,
            health_window_s=cfg.breaker.health_window_s,
        ),
    )
    return ImmichClient(inst.url, key, br, timeout_s=cfg.timeouts.http_s, transport=transport)


def read_key(
    cfg: Config,
    inst: InstanceConfig,
    *,
    secrets: SecretStore | None = None,
    keyring: Keyring | None = None,
) -> str:
    """The instance's API key: from its key file, or opened from the keyring.

    Raises SecretMissing either way, so a missing key pauses rather than crashes.
    """
    if inst.key_sealed is not None:
        try:
            return (keyring or Keyring(cfg.keyring_path)).open(
                inst.key_sealed, bind=binding(inst.name, inst.url)
            )
        except KeyringError:
            raise SecretMissing() from None
    store = secrets or SecretStore(cfg.siftar.secrets_dir)
    return store.read(inst.key_file or "")


def ensure_row(conn: sqlite3.Connection, name: str) -> None:
    conn.execute("INSERT OR IGNORE INTO instances(id) VALUES (?)", (name,))


def pin(conn: sqlite3.Connection, name: str, ident: Identity) -> None:
    with tx(conn):
        ensure_row(conn, name)
        conn.execute(
            "UPDATE instances SET server_version = ?, key_owner = ?, pinned_at = ? WHERE id = ?",
            (ident.server_version, ident.key_owner, utcnow(), name),
        )
    safelog.emit(INSTANCE_PINNED, instance=Ref(name))


def pinned(conn: sqlite3.Connection, name: str) -> Identity | None:
    row = conn.execute(
        "SELECT server_version, key_owner FROM instances WHERE id = ?", (name,)
    ).fetchone()
    if row is None or row["key_owner"] is None:
        return None
    return Identity(server_version=row["server_version"], key_owner=row["key_owner"])


def verify(conn: sqlite3.Connection, name: str, client: ImmichClient) -> None:
    """Raise RailTripped(IDENTITY_CHANGED) if the instance is not what was pinned.

    An unpinned instance is pinned on first use.
    """
    want = pinned(conn, name)
    got = client.identity()
    if want is None:
        pin(conn, name, got)
        return
    if got != want:
        safelog.emit(
            IDENTITY_CHANGED,
            instance=Ref(name),
            owner_changed=got.key_owner != want.key_owner,
            version_changed=got.server_version != want.server_version,
        )
        raise RailTripped(PauseReason.IDENTITY_CHANGED)
