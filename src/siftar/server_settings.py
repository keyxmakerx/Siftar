"""Immich servers set up on the web page: add, edit, test, remove and undo.

Servers can come from two places. Servers in ``siftar.toml`` (with a key file
in the secrets folder) keep working as before. Servers added on the web page
live in the ``servers`` table; their API key is sealed to the worker's keyring
(see keyring.py), so the web page can store it but never read it back. A web
server with the same name as a file one takes it over.

Every write follows the same rails as the rest of Siftar:

* **Dry run first.** Nothing is saved without a passed connection test from
  the last 15 minutes, made by the worker with exactly the URL and key saved.
* **Ledger.** Every add, edit and remove is a ``server_changes`` row with the
  before and after snapshots, plus an audit row (action name only).
* **Safety rails.** URL policy as in the config file. A key for a different
  Immich account than the pinned one needs the server's name typed. A server
  that jobs still use can't be removed.
* **Immich updates.** A new version of the same server is taken over by the
  worker (a newer patch, if that is switched on) or accepted by the operator; both are changes here.
* **Undo.** A change can be undone while the server is still as it left it;
  undo is a change of its own. An Immich update can't be undone from here.

The address for opening a server in a browser (``open_url``) is separate: Siftar
never calls it, so it needs no test, and its changes are undone on their own.
"""

from __future__ import annotations

import datetime as _dt
import enum
import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from . import safelog
from .config import Config, InstanceConfig, Role, browser_origin, check_instance_url
from .db import kv_get, tx, utcnow
from .failures import SiftarError
from .health import BreakerConfig, CircuitBreaker
from .immich.client import Identity, ImmichClient
from .instances import (
    ensure_row,
    forget_seen,
    log_accepted,
    move_pin,
    note_seen,
    pinned,
    read_key,
    seen,
    set_takes_patches,
    takes_patches,
    tested,
)
from .jobs import JobKind, JobState, job_row, set_state
from .keyring import CHANGED_KV, Keyring, binding, seal, sealed_key_id
from .keyring import key_id as keyring_id
from .keyring import public_key as keyring_public
from .rails import PauseReason
from .safelog import Event, Level, Ref

# "Leave as it is" for optional fields of save().
KEEP: Any = object()

CHECK_MAX_AGE_S = 15 * 60
CHECK_KEEP_S = 24 * 3600
CHECK_TIMEOUT_S = 15.0

SERVER_CHECKED = Event("server.checked")
SERVER_CHECK_FAILED = Event("server.check_failed", Level.WARNING)
SERVER_CHANGED = Event("server.changed")


class Kind(enum.StrEnum):
    ADD = "add"
    EDIT = "edit"
    REMOVE = "remove"
    UNDO = "undo"
    VERSION = "version"  # an Immich update, accepted by the operator
    PATCH = "patch"  # a small one, taken over by the worker
    LINK = "link"  # the address for opening it in a browser


class CheckCode(enum.StrEnum):
    NOT_FOUND = "not_found"
    URL_POLICY = "url_policy"


class Refused(Exception):
    """A change the rails refused. ``code`` is a fixed word the page translates."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


# -- reading -------------------------------------------------------------------


def _saved(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM servers WHERE removed_at IS NULL ORDER BY rowid").fetchall()


def _from_row(r: sqlite3.Row) -> InstanceConfig:
    return InstanceConfig.model_validate(
        {
            "name": r["id"],
            "url": r["url"],
            "ml_url": r["ml_url"],
            "roles": json.loads(r["roles"]),
            "key_sealed": r["key_sealed"],
        }
    )


def effective(cfg: Config, conn: sqlite3.Connection) -> Config:
    """``cfg`` with the servers saved on the web page merged in (web wins by name)."""
    try:
        rows = _saved(conn)
    except sqlite3.OperationalError:
        return cfg  # an old database, before this table existed
    if not rows:
        return cfg
    web = {r["id"]: _from_row(r) for r in rows}
    merged = [web.pop(i.name, i) for i in cfg.instances] + list(web.values())
    return cfg.model_copy(update={"instances": merged})


def open_urls(conn: sqlite3.Connection) -> dict[str, str]:
    """Browser addresses by server, for those that have one of their own."""
    return {
        r["id"]: r["open_url"]
        for r in conn.execute("SELECT id, open_url FROM instances WHERE open_url IS NOT NULL")
    }


def keyring_ready(conn: sqlite3.Connection) -> bool:
    return keyring_public(conn) is not None


def listing(cfg: Config, conn: sqlite3.Connection) -> dict[str, Any]:
    """What the Settings page shows. Never a key, sealed or not."""
    pub = keyring_public(conn)
    kid = keyring_id(pub) if pub else None
    eff = effective(cfg, conn)
    hl = health(conn, cfg)
    opens = open_urls(conn)
    pins = {r["id"]: r for r in conn.execute("SELECT id, server_version, key_owner FROM instances")}
    out = []
    for i in eff.instances:
        if i.key_sealed is not None:
            key = "saved" if sealed_key_id(i.key_sealed) == kid else "needs_new"
        else:
            key = "file"
        pin = pins.get(i.name)
        out.append(
            {
                "id": i.name,
                "url": i.url,
                "ml_url": i.ml_url,
                "open_url": opens.get(i.name),
                "roles": [r.value for r in i.roles],
                "source": "web" if i.from_web else "file",
                "key": key,
                "pinned": bool(pin and pin["key_owner"]),
                "server_version": pin["server_version"] if pin else None,
                "in_use": in_use(conn, i.name),
                "health": hl.get(i.name, {"state": "unknown", "code": None}),
            }
        )
    changes = [
        {
            "id": r["id"],
            "at": r["at"],
            "instance": r["instance"],
            "kind": r["kind"],
            "link": _is_link(r),
            "undone": r["undone_by"] is not None,
            "can_undo": _undo_refusal(conn, r) is None,
            "versions": _versions(r),
        }
        for r in conn.execute("SELECT * FROM server_changes ORDER BY id DESC LIMIT 20")
    ]
    return {
        "servers": out,
        "keyring": "ready" if pub else "missing",
        "keyring_changed_at": kv_get(conn, CHANGED_KV),
        "changes": changes,
        "take_patches": takes_patches(conn),
    }


def _versions(r: sqlite3.Row) -> list[str] | None:
    """The old and the new Immich version, for a change that is an update."""
    if r["kind"] not in (Kind.VERSION, Kind.PATCH):
        return None
    return [json.loads(r[k])["pin"][0] for k in ("before", "after")]


def in_use(conn: sqlite3.Connection, name: str) -> int:
    """Jobs that still need this server: queued, running or paused, as target or source."""
    n = 0
    for r in conn.execute(
        "SELECT instance, params FROM jobs WHERE state IN ('pending', 'running', 'paused')"
    ):
        if r["instance"] == name or json.loads(r["params"] or "{}").get("source") == name:
            n += 1
    return n


# -- connection tests (queued here, run by the worker) ------------------------


def queue_check(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    name: str,
    adding: bool,
    url: str | None,
    api_key: str | None,
) -> int:
    """Queue a test of a server for the worker. Returns the check id.

    For a known server, ``url`` and ``api_key`` may be left out to test what is
    saved. A new key is sealed here, straight away, tied to this name and URL;
    the plain key goes no further. Changing a server's URL needs its key typed.
    """
    known = next((i for i in effective(cfg, conn).instances if i.name == name), None)
    if adding and known is not None:
        raise Refused("name_taken")
    if not adding and known is None:
        raise KeyError(name)
    if url is None:
        if known is None:
            raise Refused("url_required")
        url = known.url
    try:
        check_instance_url(url)
    except ValueError:
        raise Refused("url_policy") from None
    url = url.rstrip("/")
    sealed = None
    if api_key is not None:
        pub = keyring_public(conn)
        if pub is None:
            raise Refused("keyring_missing")
        sealed = seal(pub, api_key, bind=binding(name, url))
    elif known is None or url != known.url:
        raise Refused("key_required")
    with tx(conn):
        conn.execute("DELETE FROM server_checks WHERE at < ?", (_ago(CHECK_KEEP_S),))
        cur = conn.execute(
            "INSERT INTO server_checks(at, instance, adding, url, key_sealed, state)"
            " VALUES (?, ?, ?, ?, ?, 'pending')",
            (utcnow(), name, int(adding), url, sealed),
        )
        _audit(conn, "server.check")
    return int(cur.lastrowid or 0)


def check_view(conn: sqlite3.Connection, check_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM server_checks WHERE id = ?", (check_id,)).fetchone()
    if r is None:
        raise KeyError("check")
    same = pinned_version = None
    if r["state"] == "ok" and not r["adding"]:
        pin = conn.execute(
            "SELECT server_version, key_owner FROM instances WHERE id = ?", (r["instance"],)
        ).fetchone()
        if pin is not None and pin["key_owner"] is not None:
            pinned_version = pin["server_version"]
            same = {
                "account": pin["key_owner"] == r["key_owner"],
                "version": pin["server_version"] == r["server_version"],
            }
    return {
        "id": r["id"],
        "state": r["state"],
        "code": r["code"],
        "server_version": r["server_version"] if r["state"] == "ok" else None,
        "same": same,
        "pinned_version": pinned_version,
        "tested": tested(r["server_version"]) if r["state"] == "ok" else None,
        # jobs that accepting this version would let go on
        "jobs": waiting_on(conn, r["instance"]) if same and same["account"] else [],
    }


def run_checks(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    keyring: Keyring | None = None,
    transport: Any = None,
    limit: int = 5,
) -> int:
    """Worker side: run queued connection tests. Returns how many ran."""
    kr = keyring or Keyring.for_config(cfg)
    ran = 0
    for row in conn.execute(
        "SELECT * FROM server_checks WHERE state = 'pending' ORDER BY id LIMIT ?", (limit,)
    ).fetchall():
        cur = conn.execute(
            "UPDATE server_checks SET state = 'running' WHERE id = ? AND state = 'pending'",
            (row["id"],),
        )
        if cur.rowcount != 1:
            continue
        ran += 1
        _run_check(conn, cfg, kr, row, transport)
    return ran


def _run_check(
    conn: sqlite3.Connection, cfg: Config, kr: Keyring, row: sqlite3.Row, transport: Any
) -> None:
    ref = Ref(f"check-{row['id']}")
    try:
        check_instance_url(row["url"])
        if row["key_sealed"] is not None:
            key = kr.open(row["key_sealed"], bind=binding(row["instance"], row["url"]))
        else:
            key = read_key(cfg, effective(cfg, conn).instance(row["instance"]), keyring=kr)
        breaker = CircuitBreaker(f"check-{row['id']}", BreakerConfig(consecutive_failures=99))
        timeout = min(cfg.timeouts.http_s, CHECK_TIMEOUT_S)
        with ImmichClient(
            row["url"], key, breaker, timeout_s=timeout, transport=transport
        ) as client:
            ident = client.identity()
    except SiftarError as exc:
        _finish(conn, row["id"], "failed", code=exc.code.value)
        record_health(conn, row["instance"], exc.code.value, adding=bool(row["adding"]))
        safelog.emit(SERVER_CHECK_FAILED, check=ref, code=exc.code)
        return
    except KeyError:
        _finish(conn, row["id"], "failed", code=CheckCode.NOT_FOUND)
        safelog.emit(SERVER_CHECK_FAILED, check=ref, code=CheckCode.NOT_FOUND)
        return
    except ValueError:
        _finish(conn, row["id"], "failed", code=CheckCode.URL_POLICY)
        safelog.emit(SERVER_CHECK_FAILED, check=ref, code=CheckCode.URL_POLICY)
        return
    if not row["adding"] and row["key_sealed"] is None:
        # A test of the server as it is saved. Noted before the test counts as done,
        # because its answer names the jobs that wait (see check_view).
        note_seen(conn, row["instance"], ident)
    _finish(conn, row["id"], "ok", server_version=ident.server_version, key_owner=ident.key_owner)
    safelog.emit(SERVER_CHECKED, check=ref)


def _finish(conn: sqlite3.Connection, check_id: int, state: str, **cols: str) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE server_checks SET state = ?, code = ?, server_version = ?, key_owner = ?,"
            " finished_at = ? WHERE id = ?",
            (
                state,
                cols.get("code"),
                cols.get("server_version"),
                cols.get("key_owner"),
                utcnow(),
                check_id,
            ),
        )


# -- health -------------------------------------------------------------------


def record_health(
    conn: sqlite3.Connection, name: str, code: str | None, *, adding: bool = False
) -> None:
    """Note the result of a call to a server (worker side)."""
    if adding:
        return  # not a server yet
    now = utcnow()
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO server_health(instance) VALUES (?)", (name,))
        # down_since: when the current run of failures began (for notifications).
        if code is None:
            conn.execute(
                "UPDATE server_health SET ok_at = ?, down_since = NULL WHERE instance = ?",
                (now, name),
            )
        else:
            conn.execute(
                "UPDATE server_health SET fail_at = ?, code = ?,"
                " down_since = COALESCE(down_since, ?) WHERE instance = ?",
                (now, code, now, name),
            )


def health(conn: sqlite3.Connection, cfg: Config) -> dict[str, dict[str, Any]]:
    """Per server: ok, failing or unknown, from calls inside the health window only."""
    since = _ago(cfg.breaker.health_window_s)
    out: dict[str, dict[str, Any]] = {}
    try:
        rows = conn.execute("SELECT * FROM server_health").fetchall()
    except sqlite3.OperationalError:
        return out
    for r in rows:
        ok = r["ok_at"] if r["ok_at"] and r["ok_at"] >= since else None
        fail = r["fail_at"] if r["fail_at"] and r["fail_at"] >= since else None
        if fail and (not ok or fail >= ok):
            out[r["instance"]] = {"state": "failing", "code": r["code"]}
        elif ok:
            out[r["instance"]] = {"state": "ok", "code": None}
    return out


def ping_all(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    keyring: Keyring | None = None,
    transport: Any = None,
) -> int:
    """Worker side: a cheap reachability check of every server. Returns how many."""
    eff = effective(cfg, conn)
    for inst in eff.instances:
        try:
            key = read_key(cfg, inst, keyring=keyring)  # no key: not healthy
            breaker = CircuitBreaker(inst.name, BreakerConfig(consecutive_failures=99))
            timeout = min(cfg.timeouts.http_s, CHECK_TIMEOUT_S)
            with ImmichClient(inst.url, key, breaker, timeout_s=timeout, transport=transport) as c:
                c.ping()
        except SiftarError as exc:
            record_health(conn, inst.name, exc.code.value)
            continue
        record_health(conn, inst.name, None)
    return len(eff.instances)


# -- saving --------------------------------------------------------------------


def _snapshot(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    """The server's row and pin. ``absent`` when the web page has no row for it."""
    pin = conn.execute(
        "SELECT server_version, key_owner FROM instances WHERE id = ?", (name,)
    ).fetchone()
    pin_now = [pin["server_version"], pin["key_owner"]] if pin else [None, None]
    r = conn.execute("SELECT * FROM servers WHERE id = ?", (name,)).fetchone()
    if r is None:
        return {"absent": True, "pin": pin_now}
    return {
        "url": r["url"],
        "ml_url": r["ml_url"],
        "roles": json.loads(r["roles"]),
        "key_sealed": r["key_sealed"],
        "removed": r["removed_at"] is not None,
        "pin": pin_now,
    }


def _gone(snap: dict[str, Any]) -> bool:
    return bool(snap.get("absent") or snap.get("removed"))


def _apply(conn: sqlite3.Connection, name: str, snap: dict[str, Any]) -> None:
    """Make the server row and its pin match ``snap``."""
    ensure_row(conn, name)
    forget_seen(conn, name)
    now = utcnow()
    version, owner = snap["pin"]
    conn.execute(
        "UPDATE instances SET server_version = ?, key_owner = ?, pinned_at = ? WHERE id = ?",
        (version, owner, now if owner else None, name),
    )
    if snap.get("absent"):
        conn.execute("DELETE FROM servers WHERE id = ?", (name,))
        return
    conn.execute(
        "INSERT INTO servers(id, url, ml_url, roles, key_sealed, removed_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET url = excluded.url,"
        " ml_url = excluded.ml_url, roles = excluded.roles, key_sealed = excluded.key_sealed,"
        " removed_at = excluded.removed_at, updated_at = excluded.updated_at",
        (
            name,
            snap["url"],
            snap["ml_url"],
            json.dumps(snap["roles"]),
            snap["key_sealed"],
            now if snap["removed"] else None,
            now,
        ),
    )


def _record(
    conn: sqlite3.Connection,
    name: str,
    kind: Kind,
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    actor: str = "api",
) -> int:
    cur = conn.execute(
        "INSERT INTO server_changes(at, instance, kind, before, after) VALUES (?, ?, ?, ?, ?)",
        (utcnow(), name, kind, _dump(before), _dump(after)),
    )
    _audit(conn, f"server.{kind.value}", actor)
    return int(cur.lastrowid or 0)


def _servers_of(conn: sqlite3.Connection, r: sqlite3.Row) -> list[str]:
    """The servers a job works with. A copy and its undo have two."""
    params = json.loads(r["params"] or "{}")
    if r["kind"] == JobKind.UNDO.value:
        params = json.loads(job_row(conn, params["target"])["params"] or "{}")
    return [n for n in (params.get("source"), r["instance"]) if isinstance(n, str)]


def changed_server(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any] | None:
    """For a job paused by identity_changed: which of its servers differs from
    its pin, and how (see instances.seen). Once none does: the server whose
    version or account was taken over, by anyone, after the job paused."""
    if r["state"] != "paused" or r["pause_reason"] != PauseReason.IDENTITY_CHANGED.value:
        return None
    names = _servers_of(conn, r)
    for name in names:
        found = seen(conn, name)
        if found is not None:
            return {**found, "accepted": False}
    for name in names:
        pin = conn.execute(
            "SELECT server_version, pinned_at FROM instances WHERE id = ?", (name,)
        ).fetchone()
        if pin is not None and (pin["pinned_at"] or "") >= r["updated_at"]:
            return {"instance": name, "new": pin["server_version"], "accepted": True}
    return None


def waiting_on(conn: sqlite3.Connection, name: str) -> list[int]:
    """Jobs paused only because ``name`` has a new Immich version, oldest first.
    Not a copy whose other server changed too: it would pause again."""
    rows = conn.execute(
        "SELECT * FROM jobs WHERE state = 'paused' AND pause_reason = ? ORDER BY id",
        (PauseReason.IDENTITY_CHANGED.value,),
    ).fetchall()
    out = []
    for r in rows:
        differ = [x for x in (seen(conn, n) for n in _servers_of(conn, r)) if x is not None]
        if len(differ) == 1 and differ[0]["instance"] == name and differ[0]["account"]:
            out.append(int(r["id"]))
    return out


def _is_link(r: sqlite3.Row) -> bool:
    """Whether a change, or the undo of one, was about the browser address."""
    return "open_url" in json.loads(r["after"])


def _link(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    r = conn.execute("SELECT open_url FROM instances WHERE id = ?", (name,)).fetchone()
    return {"open_url": r["open_url"] if r else None}


def _apply_link(conn: sqlite3.Connection, name: str, snap: dict[str, Any]) -> None:
    ensure_row(conn, name)
    conn.execute("UPDATE instances SET open_url = ? WHERE id = ?", (snap["open_url"], name))


def _read_link(url: str) -> dict[str, Any]:
    """What was typed, as a snapshot. Empty: none. Any page of Immich will do:
    only the part up to its path is kept."""
    try:
        return {"open_url": browser_origin(url) if url.strip() else None}
    except ValueError:
        raise Refused("open_url_policy") from None


def _change_link(conn: sqlite3.Connection, name: str, after: dict[str, Any]) -> int | None:
    """Call inside a transaction. None if it is so already."""
    before = _link(conn, name)
    if before == after:
        return None
    _apply_link(conn, name, after)
    return _record(conn, name, Kind.LINK, before, after)


def set_open_url(cfg: Config, conn: sqlite3.Connection, name: str, url: str) -> int | None:
    """Set where links to this server open; empty goes back to its own address.
    Returns the change id, or None if nothing changed."""
    effective(cfg, conn).instance(name)  # KeyError -> not found
    after = _read_link(url)
    with tx(conn):
        change = _change_link(conn, name, after)
    if change is not None:
        safelog.emit(SERVER_CHANGED, instance=Ref(name), kind=Kind.LINK)
    return change


def _passed_check(conn: sqlite3.Connection, check_id: int, name: str) -> sqlite3.Row:
    """A test of ``name`` that passed lately and wasn't used yet, or Refused."""
    chk = conn.execute("SELECT * FROM server_checks WHERE id = ?", (check_id,)).fetchone()
    if chk is None:
        raise KeyError("check")
    if chk["instance"] != name:
        raise Refused("check_other_server")
    if chk["state"] != "ok":
        raise Refused("check_not_passed")
    if chk["used_by"] is not None:
        raise Refused("check_used")
    if chk["finished_at"] < _ago(CHECK_MAX_AGE_S):
        raise Refused("check_too_old")
    return chk


def save(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    name: str,
    check_id: int,
    roles: list[Role],
    confirm_name: str | None = None,
    ml_url: str | None = KEEP,
    open_url: str = KEEP,
) -> int:
    """Add or edit a server from a passed connection test. Returns the change id.

    ``ml_url`` is the address of the server's machine-learning service, used
    to sort items by style (see routing/). Left out: keep what is saved; empty:
    remove it. It follows the same address rules as the server's own address.
    ``open_url`` is as in ``set_open_url``; left out, it stays as it is.
    """
    if not roles:
        raise Refused("roles_required")
    if ml_url is not KEEP and ml_url:
        try:
            check_instance_url(ml_url)
        except ValueError:
            raise Refused("ml_url_policy") from None
        ml_url = ml_url.rstrip("/")
    elif ml_url is not KEEP:
        ml_url = None
    link = _read_link(open_url) if open_url is not KEEP else None
    eff = effective(cfg, conn)
    known = next((i for i in eff.instances if i.name == name), None)
    with tx(conn):
        chk = _passed_check(conn, check_id, name)
        if chk["adding"] and known is not None:
            raise Refused("name_taken")  # someone else took the name meanwhile
        if not chk["adding"] and known is None:
            raise KeyError(name)
        sealed = chk["key_sealed"]
        if sealed is None:
            if known is None or known.key_sealed is None:
                raise Refused("key_required")
            sealed = known.key_sealed
        pin = conn.execute(
            "SELECT server_version, key_owner FROM instances WHERE id = ?", (name,)
        ).fetchone()
        if (
            pin is not None
            and pin["key_owner"] is not None
            and pin["key_owner"] != chk["key_owner"]
            and confirm_name != name
        ):
            raise Refused("new_account")
        before = _snapshot(conn, name)
        if ml_url is KEEP:
            ml_url = before.get("ml_url") or (known.ml_url if known else None)
        after = {
            "url": chk["url"],
            "ml_url": ml_url,
            "roles": sorted({r.value for r in roles}),
            "key_sealed": sealed,
            "removed": False,
            "pin": [chk["server_version"], chk["key_owner"]],
        }
        kind = Kind.ADD if known is None else Kind.EDIT
        _apply(conn, name, after)
        change = _record(conn, name, kind, before, after)
        if link is not None:
            _change_link(conn, name, link)
        conn.execute("UPDATE server_checks SET used_by = ? WHERE id = ?", (change, check_id))
    safelog.emit(SERVER_CHANGED, instance=Ref(name), kind=kind)
    return change


def _move_version(
    conn: sqlite3.Connection, name: str, want: Identity, version: str, kind: Kind, actor: str
) -> int | None:
    """Pin the new version and record it, or None if the pin isn't ``want`` any
    more. Call inside a transaction."""
    before = _snapshot(conn, name)
    if not move_pin(conn, name, want, version):
        return None
    return _record(conn, name, kind, before, _snapshot(conn, name), actor=actor)


def take_patch(conn: sqlite3.Connection, name: str, want: Identity, version: str) -> bool:
    """Worker side: take over a small update of the same server."""
    with tx(conn):
        change = _move_version(conn, name, want, version, Kind.PATCH, "worker")
    if change is None:
        return False
    log_accepted(name, want.server_version, version, by_itself=True)
    return True


def set_patches(conn: sqlite3.Connection, on: bool) -> None:
    """Switch taking over small Immich updates on or off."""
    with tx(conn):
        set_takes_patches(conn, on)
        _audit(conn, f"server.patches_{'on' if on else 'off'}")


def accept_version(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    name: str,
    check_id: int,
    old: str,
    new: str,
    jobs: Iterable[int] = (),
) -> tuple[int, list[int]]:
    """Pin the Immich version a passed test just found, and continue ``jobs``.

    ``old``, ``new`` and ``jobs`` are what the operator saw on the button. Only
    the version may differ; an account is only ever changed with ``save``. Of the
    jobs, only those go on that wait for this version and for nothing else.
    Returns the change id and the jobs that go on.
    """
    inst = effective(cfg, conn).instance(name)  # KeyError -> not found
    with tx(conn):
        chk = _passed_check(conn, check_id, name)
        if chk["adding"] or chk["key_sealed"] is not None or chk["url"] != inst.url.rstrip("/"):
            raise Refused("check_other_server")  # not a test of what is saved
        want = pinned(conn, name)
        if want is None or want.key_owner != chk["key_owner"]:
            raise Refused("new_account_here")
        if want.server_version != old or chk["server_version"] != new or old == new:
            raise Refused("version_moved")
        if not tested(new):
            raise Refused("version_untested")
        go_on = sorted(set(waiting_on(conn, name)) & set(jobs))
        change = _move_version(conn, name, want, new, Kind.VERSION, "api")
        if change is None:
            raise Refused("version_moved")
        conn.execute("UPDATE server_checks SET used_by = ? WHERE id = ?", (change, check_id))
        for jid in go_on:
            set_state(conn, jid, JobState.PENDING)
            _audit(conn, "continue", job_id=jid)
    log_accepted(name, old, new, by_itself=False)
    return change, go_on


def remove(cfg: Config, conn: sqlite3.Connection, name: str, *, confirm_name: str | None) -> int:
    eff = effective(cfg, conn)
    inst = eff.instance(name)  # KeyError -> not found
    if not inst.from_web:
        raise Refused("set_in_file")
    if confirm_name != name:
        raise Refused("confirm_name")
    with tx(conn):
        if in_use(conn, name):
            raise Refused("in_use")
        before = _snapshot(conn, name)
        if _gone(before):
            raise KeyError(name)
        after = {**before, "removed": True}
        _apply(conn, name, after)
        change = _record(conn, name, Kind.REMOVE, before, after)
    safelog.emit(SERVER_CHANGED, instance=Ref(name), kind=Kind.REMOVE)
    return change


def _undo_refusal(conn: sqlite3.Connection, r: sqlite3.Row) -> str | None:
    if r["undone_by"] is not None:
        return "server_undone"
    if r["kind"] == Kind.UNDO:
        return "server_undo_of_undo"
    if r["kind"] in (Kind.VERSION, Kind.PATCH):
        return "server_version"  # Immich itself has moved on
    link = _is_link(r)
    later = [
        x
        for x in conn.execute(
            "SELECT kind, after FROM server_changes WHERE instance = ? AND id > ?",
            (r["instance"], r["id"]),
        )
        if _is_link(x) == link
    ]
    if any(x["kind"] in (Kind.VERSION, Kind.PATCH) for x in later):
        return "server_updated_since"  # and that one can't be undone first
    if later:
        return "server_changed_since"
    now = _link(conn, r["instance"]) if link else _snapshot(conn, r["instance"])
    if now != json.loads(r["after"]):
        return "server_changed_since"
    if link:
        return None
    if _gone(json.loads(r["before"])) and in_use(conn, r["instance"]):
        return "in_use"
    return None


def undo(conn: sqlite3.Connection, change_id: int) -> int:
    """Put a server back as it was before ``change_id``. Returns the undo's change id."""
    with tx(conn):
        r = conn.execute("SELECT * FROM server_changes WHERE id = ?", (change_id,)).fetchone()
        if r is None:
            raise KeyError("change")
        why = _undo_refusal(conn, r)
        if why is not None:
            raise Refused(why)
        name = r["instance"]
        before, after = json.loads(r["before"]), json.loads(r["after"])
        (_apply_link if _is_link(r) else _apply)(conn, name, before)
        new = _record(conn, name, Kind.UNDO, after, before)
        conn.execute("UPDATE server_changes SET undone_by = ? WHERE id = ?", (new, change_id))
    safelog.emit(SERVER_CHANGED, instance=Ref(name), kind=Kind.UNDO)
    return new


# -- helpers -------------------------------------------------------------------


def _dump(snap: dict[str, Any]) -> str:
    return json.dumps(snap, sort_keys=True)


def _audit(
    conn: sqlite3.Connection, action: str, actor: str = "api", job_id: int | None = None
) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, ?, ?, ?)",
        (utcnow(), actor, action, job_id),
    )


def _ago(seconds: float) -> str:
    t = _dt.datetime.now(_dt.UTC) - _dt.timedelta(seconds=seconds)
    return t.isoformat(timespec="seconds")
