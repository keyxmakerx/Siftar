"""The albums and Siftar tags to pick from in New transfer, and whether each key can do its part.

The web service has no Immich key, so the worker reads both, only when the page
asks. It does so on a thread of its own, because a long job would otherwise keep
the operator waiting. It only reads.

Album names are the operator's, shown to nobody but them. They stay in
``transfer_lists`` for five minutes, and are never logged or audited. Only
albums of the key's own user are listed. Of the tags, only Siftar's own are kept.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from .. import safelog
from ..config import Config
from ..db import connect, tx, utcnow
from ..failures import ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import ensure_row, matches, pinned
from ..leave import store as leave
from ..safelog import Event, Level, Ref
from ..tagging.vocab import TagPath
from .job import ALBUM_KEY

READ = Event("transfer.albums_read")
READ_FAILED = Event("transfer.albums_failed", Level.WARNING)

KEEP = _dt.timedelta(minutes=5)  # the page asks again each time New transfer opens
POLL_S = 1.0

# What each part needs, as in docs/install.md (test_transfer_albums.py compares).
SOURCE = ("asset.read", "asset.download", "album.read")
MOVE = ("asset.delete",)
TAGS = ("tag.read",)  # only to pick by tag, or to bring tags along
TARGET_TAGS = ("tag.read", "tag.create", "tag.asset")  # only to bring tags along
TARGET = (
    "asset.read",
    "asset.upload",
    "asset.update",
    "asset.delete",
    "album.read",
    "album.create",
    "albumAsset.create",
    "albumAsset.delete",
    "server.storage",
)
PARTS = {"source": SOURCE, "move": MOVE, "tags": TAGS, "target": TARGET, "target_tags": TARGET_TAGS}

_TAG = TypeAdapter(TagPath)

ClientFactory = Callable[[Config, str], ImmichClient]


def _oldest() -> str:
    return (_dt.datetime.now(_dt.UTC) - KEEP).isoformat(timespec="seconds")


# -- the web page's side ------------------------------------------------------------


def ask(conn: sqlite3.Connection, instance: str) -> None:
    """Ask the worker to read the albums of this server (again)."""
    with tx(conn):
        ensure_row(conn, instance)
        conn.execute(
            "INSERT INTO transfer_lists(instance, state, at) VALUES (?, 'wanted', ?)"
            " ON CONFLICT(instance) DO UPDATE SET state = excluded.state, at = excluded.at,"
            " code = NULL, missing = NULL, albums = NULL,"
            " tags = NULL",
            (instance, utcnow()),
        )


def view(conn: sqlite3.Connection, instance: str) -> dict[str, Any]:
    r = conn.execute(
        "SELECT * FROM transfer_lists WHERE instance = ? AND at > ?", (instance, _oldest())
    ).fetchone()
    if r is None:
        return {"instance": instance, "state": "none"}
    alone = leave.ids(conn, instance, leave.Kind.ALBUM)
    made = {
        x["album_id"]
        for x in conn.execute(
            "SELECT album_id, value FROM album_ids WHERE instance = ?", (instance,)
        )
        if x["value"].startswith(ALBUM_KEY)
    }
    albums = json.loads(r["albums"]) if r["albums"] else None
    return {
        "instance": instance,
        "state": r["state"],
        "code": r["code"],
        # null: Immich didn't tell what the key may do
        "missing": json.loads(r["missing"]) if r["missing"] else None,
        "tags": json.loads(r["tags"]) if r["tags"] else None,  # null: they couldn't be read
        "albums": albums
        and [{**a, "left_alone": a["id"] in alone, "copies": a["id"] in made} for a in albums],
    }


# -- the worker's side ---------------------------------------------------------------


def prune(conn: sqlite3.Connection) -> None:
    """Delete lists that are too old."""
    old = _oldest()
    if conn.execute("SELECT 1 FROM transfer_lists WHERE at <= ?", (old,)).fetchone():
        with tx(conn):
            conn.execute("DELETE FROM transfer_lists WHERE at <= ?", (old,))


def _missing(client: ImmichClient) -> dict[str, list[str]] | None:
    try:
        have = set(client.key_permissions())
    except SiftarError:
        return None
    return {k: [] if "all" in have else [p for p in v if p not in have] for k, v in PARTS.items()}


def _pickable(tag: str) -> bool:
    try:
        _TAG.validate_python(tag)
    except ValidationError:
        return False  # a family alone, for one: a transfer takes no such tag
    return True


def _tags(client: ImmichClient, parent: str) -> str | None:
    """Siftar's tags on this server as JSON, without the parent tag."""
    try:
        found = client.tags_under(parent)
    except SiftarError:
        return None  # the albums can still be picked from
    tags = (path.removeprefix(parent + "/") for path in found)
    return json.dumps(sorted((t for t in tags if _pickable(t)), key=str.casefold))


def _read(
    conn: sqlite3.Connection, name: str, client: ImmichClient, parent: str
) -> tuple[str | None, ...]:
    """(code, missing, albums, tags), the last three as JSON."""
    got = client.identity()
    if pinned(conn, name) is not None and not matches(conn, name, got):
        return ErrorCode.IDENTITY_CHANGED.value, None, None, None
    missing = _missing(client)
    told = json.dumps(missing) if missing is not None else None
    tags = _tags(client, parent)
    try:
        found = client.album_choices(got.key_owner)
    except SiftarError as exc:
        # The key may not read albums: "missing" says so.
        return exc.code.value, told, None, tags
    rows = sorted(found, key=lambda a: (a.name.casefold(), a.id))
    return (
        None,
        told,
        json.dumps([{"id": a.id, "name": a.name, "items": a.items} for a in rows]),
        tags,
    )


def tend(conn: sqlite3.Connection, cfg: Config, client_factory: ClientFactory) -> int:
    """Read the lists the page asked for. Returns how many."""
    prune(conn)
    wanted = conn.execute("SELECT instance, at FROM transfer_lists WHERE state = 'wanted'")
    rows = wanted.fetchall()
    for r in rows:
        name = r["instance"]
        missing = albums = tags = None
        try:
            with client_factory(cfg, name) as client:
                code, missing, albums, tags = _read(conn, name, client, cfg.siftar.parent_tag)
        except SiftarError as exc:
            code = exc.code.value
        except KeyError:  # removed meanwhile
            code = "not_found"
        except Exception as exc:  # noqa: BLE001 - failed once, not asked again every second
            safelog.emit(READ_FAILED, instance=Ref(name), **safelog.exc_fields(exc))
            code = ErrorCode.UNKNOWN.value
        with tx(conn):
            conn.execute(
                "UPDATE transfer_lists SET state = ?, at = ?, code = ?, missing = ?, albums = ?,"
                " tags = ?"
                " WHERE instance = ? AND state = 'wanted'",
                ("failed" if code else "ok", utcnow(), code, missing, albums, tags, name),
            )
        if code:
            safelog.emit(READ_FAILED, instance=Ref(name))
        else:
            safelog.emit(READ, instance=Ref(name))
    return len(rows)


def _keep_reading(
    path: Path, cfg: Config, client_factory: ClientFactory, stop: threading.Event
) -> None:
    from ..server_settings import effective

    with closing(connect(path)) as conn:
        while not stop.wait(POLL_S):
            try:
                tend(conn, effective(cfg, conn), client_factory)
            except Exception as exc:  # noqa: BLE001 - this thread must outlive any fault
                safelog.emit(READ_FAILED, **safelog.exc_fields(exc))


def start(cfg: Config, client_factory: ClientFactory) -> threading.Event:
    """Read lists in the background. Set the returned event to stop it."""
    stop = threading.Event()
    args = (cfg.db_path, cfg, client_factory, stop)
    threading.Thread(target=_keep_reading, args=args, name="albums", daemon=True).start()
    return stop
