"""Instances: building clients from config and pinning their identity.

Each instance's server version and key owner are pinned. Every batch checks
them again, so a swapped URL or key stops the job instead of sending data to
the wrong place.

The key's owner decides whether it is the right place, and only the operator can
change that pin. After an Immich update the owner is the same and the version
isn't: it waits until the operator accepts it. If they switched that on, a newer
patch (4.0.0 to 4.0.1) is taken over and recorded instead.
"""

from __future__ import annotations

import json
import re
import sqlite3

import httpx

from . import safelog
from .config import Config, InstanceConfig
from .db import kv_get, kv_set, tx, utcnow
from .failures import ErrorCode, FaultClass, SiftarError
from .health import BreakerConfig, CircuitBreaker
from .immich.client import Identity, ImmichClient
from .keyring import Keyring, KeyringError, binding
from .rails import PauseReason, RailTripped
from .safelog import Event, Level, Ref
from .secrets import SecretMissing, SecretStore

INSTANCE_PINNED = Event("instance.pinned")
IDENTITY_CHANGED = Event("instance.identity_changed", Level.ERROR)
VERSION_ACCEPTED = Event("instance.version_accepted")

# Immich's major versions that Siftar's live tests run against. A version from
# another one is never accepted by itself or with the Accept button.
TESTED_MAJORS = (3, 4)
# Set while small updates are taken over without asking. Off unless switched on.
PATCHES_KV = "identity.take_patches"
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})", re.ASCII)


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
            return (keyring or Keyring.for_config(cfg)).open(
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
        forget_seen(conn, name)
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


def parse_version(text: str | None) -> tuple[int, int, int] | None:
    m = _VERSION.fullmatch(text or "")
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def tested(version: str | None) -> bool:
    """Whether Siftar is tested with this Immich version."""
    v = parse_version(version)
    return v is not None and v[0] in TESTED_MAJORS


def takes_patches(conn: sqlite3.Connection) -> bool:
    return kv_get(conn, PATCHES_KV) == "1"


def set_takes_patches(conn: sqlite3.Connection, on: bool) -> None:
    """Call inside a transaction."""
    kv_set(conn, PATCHES_KV, "1" if on else None)


def is_patch(want: Identity, got: Identity) -> bool:
    """Whether ``got`` is the pinned server after a small Immich update: the same
    account, and only a newer patch of a version Siftar is tested with."""
    old, new = parse_version(want.server_version), parse_version(got.server_version)
    return (
        got.key_owner == want.key_owner
        and old is not None
        and new is not None
        and tested(got.server_version)
        and new[:2] == old[:2]
        and new[2] > old[2]
    )


def move_pin(conn: sqlite3.Connection, name: str, want: Identity, version: str) -> bool:
    """Pin ``version`` if the pin still is ``want``. Call inside a transaction."""
    cur = conn.execute(
        "UPDATE instances SET server_version = ?, pinned_at = ?"
        " WHERE id = ? AND server_version = ? AND key_owner = ?",
        (version, utcnow(), name, want.server_version, want.key_owner),
    )
    if cur.rowcount != 1:
        return False
    forget_seen(conn, name)
    return True


def log_accepted(name: str, old: str, new: str, *, by_itself: bool) -> None:
    a, b = parse_version(old) or (None,) * 3, parse_version(new) or (None,) * 3
    safelog.emit(
        VERSION_ACCEPTED,
        instance=Ref(name),
        by_itself=by_itself,
        old_major=a[0],
        old_minor=a[1],
        old_patch=a[2],
        new_major=b[0],
        new_minor=b[1],
        new_patch=b[2],
    )


def matches(conn: sqlite3.Connection, name: str, got: Identity) -> bool:
    """Whether ``got`` is the pinned server. A small update is taken over here, if
    the operator switched that on."""
    from .server_settings import take_patch

    for _ in range(2):  # again if someone saved the server just now
        want = pinned(conn, name)
        if got == want:
            note_seen(conn, name, got)
            return True
        if want is None or not takes_patches(conn) or not is_patch(want, got):
            break
        if take_patch(conn, name, want, got.server_version):
            return True
    note_seen(conn, name, got)
    return False


# -- what a changed server looked like, for the page ----------------------------


def _seen_key(name: str) -> str:
    return f"identity.seen.{name}"


def forget_seen(conn: sqlite3.Connection, name: str) -> None:
    """The server was pinned anew, so what it looked like before doesn't count."""
    kv_set(conn, _seen_key(name), None)


def note_seen(conn: sqlite3.Connection, name: str, got: Identity) -> None:
    """Keep what the server said it is, while that differs from the pin."""
    want = pinned(conn, name)
    value = None
    if want is not None and got != want:
        value = json.dumps(
            {
                "old": want.server_version,
                "new": got.server_version,
                "account": got.key_owner == want.key_owner,
            },
            sort_keys=True,
        )
    if kv_get(conn, _seen_key(name)) != value:
        kv_set(conn, _seen_key(name), value)


def seen(conn: sqlite3.Connection, name: str) -> dict[str, object] | None:
    """How the server differed from its pin when it was last asked, or None."""
    raw, want = kv_get(conn, _seen_key(name)), pinned(conn, name)
    if raw is None or want is None:
        return None
    out = json.loads(raw)
    if out["old"] != want.server_version:
        return None  # pinned anew since
    return {"instance": name, **out, "tested": tested(out["new"])}


def verify(conn: sqlite3.Connection, name: str, client: ImmichClient) -> None:
    """Raise RailTripped(IDENTITY_CHANGED) if the instance is not what was pinned.

    An unpinned instance is pinned on first use. A small update of the same
    server is taken over if that is switched on (see ``matches``).
    """
    want = pinned(conn, name)
    got = client.identity()
    if want is None:
        pin(conn, name, got)
        return
    if matches(conn, name, got):
        return
    safelog.emit(
        IDENTITY_CHANGED,
        instance=Ref(name),
        owner_changed=got.key_owner != want.key_owner,
        version_changed=got.server_version != want.server_version,
    )
    raise RailTripped(PauseReason.IDENTITY_CHANGED)
