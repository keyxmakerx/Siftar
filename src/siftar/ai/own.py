"""The operator's own Immich tags and albums, for an app they opened them to.

Off for every app until the operator picks ``own_names`` by itself. The web
process has no Immich key, so the worker reads the names, only when an app
that may see them asked. They stay in ``ai_own`` for an hour at most: the
worker deletes them then, and at once when no app may see them any more. They
are never logged, audited or put in a report.

Only what belongs to the API key's user is read: Immich lists only their tags,
and albums of others are left out by their owner. Names shared by two albums
are left out too, since a name alone couldn't say which one is meant.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .. import safelog
from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..immich.client import ImmichClient
from ..instances import verify
from ..leave import store as leave
from ..safelog import Event, Ref
from ..tagging.safety import text_flagged
from . import names
from .hidden import fold
from .permissions import Permission, Setting, read

READ = Event("ai.own_read")
WANTED_KV = "ai.own_wanted:"
KEEP = _dt.timedelta(hours=1)


@dataclass(frozen=True)
class Own:
    """Name -> Immich id, already without everything an app may not see."""

    tags: Mapping[str, str] = field(default_factory=dict)
    albums: Mapping[str, str] = field(default_factory=dict)


def _oldest() -> str:
    return (_dt.datetime.now(_dt.UTC) - KEEP).isoformat(timespec="seconds")


def want(conn: sqlite3.Connection, instance: str) -> None:
    """Ask the worker to read the names."""
    with tx(conn):
        kv_set(conn, WANTED_KV + instance, utcnow())


def open_to_any(conn: sqlite3.Connection, instance: str) -> bool:
    """Whether AI access is on and some connected app isn't denied this."""
    if kv_get(conn, "ai.enabled") != "1":
        return False
    return any(
        read(r["permissions"])[Permission.OWN_NAMES] is not Setting.DENIED
        for r in conn.execute(
            "SELECT permissions FROM ai_connections WHERE instance = ? AND revoked_at IS NULL",
            (instance,),
        )
    )


def prune(conn: sqlite3.Connection) -> None:
    """Delete names that are too old or that no app may see. In a transaction."""
    conn.execute("DELETE FROM ai_own WHERE at <= ?", (_oldest(),))
    for r in conn.execute("SELECT DISTINCT instance FROM ai_own").fetchall():
        if not open_to_any(conn, r["instance"]):
            conn.execute("DELETE FROM ai_own WHERE instance = ?", (r["instance"],))


def stored(conn: sqlite3.Connection, cfg: Config, instance: str) -> Own | None:
    """The names, through the filters as they are now. None: not read lately."""
    rows = conn.execute(
        "SELECT kind, object_id, title FROM ai_own WHERE instance = ? AND at > ?",
        (instance, _oldest()),
    ).fetchall()
    if not rows:
        return None
    # What the operator put on the leave-alone list, no app can name.
    leave_tags = {fold(t) for t in leave.ids(conn, instance, leave.Kind.TAG)}
    leave_albums = leave.ids(conn, instance, leave.Kind.ALBUM)
    rows = [
        r
        for r in rows
        if r["object_id"] not in leave_albums
        and not (r["kind"] == "tag" and any(_under(r["title"], t) for t in leave_tags))
    ]
    told = {
        r["album_id"]
        for r in conn.execute("SELECT album_id FROM people_albums WHERE instance = ?", (instance,))
    }
    rows = [r for r in rows if r["object_id"] not in told]
    h = names.filters(conn, cfg)
    ok = names.album_filter(conn, cfg)
    tags = {r["title"]: r["object_id"] for r in rows if r["kind"] == "tag"}
    albums = {r["title"]: r["object_id"] for r in rows if r["kind"] == "album"}
    return Own(
        {t: i for t, i in sorted(tags.items()) if not h.name(t) and not text_flagged(t)},
        {t: i for t, i in sorted(albums.items()) if ok(t)},
    )


def _single(pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """One plain line per name. Two that read the same are both left out."""
    seen: dict[str, list[tuple[str, str]]] = {}
    for raw, oid in pairs:
        if 0 < len(raw) <= names.NAME_MAX and (name := names.clean(raw)):
            seen.setdefault(fold(name), []).append((name, oid))
    return {v[0][0]: v[0][1] for k, v in seen.items() if k and len(v) == 1}


def fetch(conn: sqlite3.Connection, cfg: Config, instance: str, client: ImmichClient) -> int:
    parent = cfg.siftar.parent_tag
    ours = {
        r["object_id"]
        for r in conn.execute(
            "SELECT object_id FROM owned WHERE instance = ? AND kind = 'album'"
            " UNION SELECT album_id FROM album_ids WHERE instance = ?",
            (instance, instance),
        )
    }
    tags = _single(client.tags_matching(lambda t: not _under(t, parent)).items())
    albums = _single(
        (title, aid)
        for aid, title in client.albums_of_user(client.identity().key_owner).items()
        if aid not in ours
    )
    now = utcnow()
    with tx(conn):
        conn.execute("DELETE FROM ai_own WHERE instance = ?", (instance,))
        # An empty row says "read, and there is nothing".
        rows = [("tag", i, t) for t, i in tags.items()] + [
            ("album", i, t) for t, i in albums.items()
        ]
        conn.executemany(
            "INSERT INTO ai_own(instance, kind, object_id, title, at) VALUES (?, ?, ?, ?, ?)",
            [(instance, *r, now) for r in rows or [("none", "", "")]],
        )
        prune(conn)  # access may have been taken away while Immich answered
    return len(rows)


def _under(tag: str, parent: str) -> bool:
    key, top = fold(tag), fold(parent)
    return key == top or key.startswith(top + "/")


def tend(
    conn: sqlite3.Connection, cfg: Config, client_factory: Callable[[Config, str], ImmichClient]
) -> None:
    """Worker side: delete what is too old, read what was asked for."""
    with tx(conn):
        prune(conn)
    for inst in cfg.instances:
        key = WANTED_KV + inst.name
        if kv_get(conn, key) is None:
            continue
        with tx(conn):  # taken first: one that fails is not tried for ever
            kv_set(conn, key, None)
        if not open_to_any(conn, inst.name):
            continue
        with client_factory(cfg, inst.name) as client:
            verify(conn, inst.name, client)
            n = fetch(conn, cfg, inst.name, client)
        safelog.emit(READ, instance=Ref(inst.name), items=n)


# -- in a change ---------------------------------------------------------------------


def taught(conn: sqlite3.Connection, instance: str, kind: str, name: str, oid: str) -> bool:
    """Whether a learned tag has this tag or album as its examples (or a tag
    above it, which counts for Immich): changing it would change what Siftar
    learns."""
    key = fold(name)
    for r in conn.execute(
        "SELECT source_name, source_id FROM learned_tags WHERE instance = ? AND source_kind = ?",
        (instance, kind),
    ):
        top = fold(r["source_name"])
        if oid == r["source_id"] or key == top or (kind == "tag" and key.startswith(top + "/")):
            return True
    return False


def touches(body: Mapping[str, Any]) -> bool:
    """Whether a checked change names anything of the operator's own."""
    return bool(body.get("own_tags")) or "own_album" in body


def still_there(client: ImmichClient, body: Mapping[str, Any]) -> bool:
    """Whether the own tags and album of a change are still what they were:
    same id, same name, and the album still belongs to the key's user."""
    tags = body.get("own_tags") or {}
    if tags:
        now = {i: names.clean(t) for t, i in client.tags_matching(lambda _: True).items()}
        if any(now.get(i) != t for t, i in tags.items()):
            return False
    if "own_album" in body:
        mine = client.albums_of_user(client.identity().key_owner)
        if names.clean(mine.get(body["own_album"], "")) != body["album"]:
            return False
    return True
