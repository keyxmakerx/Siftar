"""The pictures of the open Photos page.

The web service writes down which ones the page wants. The worker fetches them
into the RAM disk the accuracy check uses, as small copies without metadata
under random names, and the web service serves them from there. The database
holds ids and those names only.

``gate.clear`` runs when a picture is asked for, right before it is fetched
(with a fresh look at the item in Immich), and each time it is served.

They go soon: ``KEEP`` after the page last asked, sooner if there are more than
``MAX_COUNT`` or ``MAX_BYTES``, and all of them when the worker starts.
"""

from __future__ import annotations

import datetime as _dt
import enum
import secrets
import sqlite3
from collections.abc import Collection, Iterable

from ..check import gate, pictures
from ..config import Config
from ..db import tx
from ..failures import AssetFault
from ..immich.client import ImmichClient
from ..inventory import seen_since
from ..leave import guard as leave_guard
from . import index

KEEP = _dt.timedelta(minutes=10)
WAIT = _dt.timedelta(minutes=1)  # nobody waits for one asked for longer ago
AGAIN = _dt.timedelta(minutes=2)  # before one that couldn't be had is tried again
MAX_COUNT = 300
MAX_BYTES = 20 * 1024 * 1024
MAX_ASK = 60


class Size(enum.StrEnum):
    TILE = "tile"
    LARGE = "large"


SIDE = {Size.TILE: 360, Size.LARGE: pictures.MAX_SIDE}


def _at(ago: _dt.timedelta = _dt.timedelta()) -> str:
    return (_dt.datetime.now(_dt.UTC) - ago).isoformat(timespec="milliseconds")


# -- the page --------------------------------------------------------------------------


def trouble(conn: sqlite3.Connection, cfg: Config, instance: str) -> str | None:
    """Why no picture can be shown now, as a code for the page."""
    why = pictures.problem(cfg.check.pictures_dir)
    if why is not None:
        return why
    if index.current(conn, cfg, instance) is not None:
        return None
    doc = index.basis(conn, instance)
    return "no_safety_model" if doc is not None and doc["need"] is None else "sorting"


def ask(
    conn: sqlite3.Connection, cfg: Config, instance: str, asset_ids: Iterable[str], size: Size
) -> dict[str, int]:
    """Item -> the number its picture will have. Items that may not be shown are
    left out."""
    need = index.current(conn, cfg, instance)
    if need is None or pictures.problem(cfg.check.pictures_dir) is not None:
        return {}
    since = seen_since(conn, instance)
    may = [
        a
        for a in dict.fromkeys(asset_ids)
        if _here(conn, instance, a, since) and gate.clear(conn, instance, a, need)
    ]
    out: dict[str, int] = {}
    now, stale = _at(), _at(AGAIN)
    with tx(conn):
        for a in may:
            had = conn.execute(
                "SELECT * FROM photo_pictures WHERE instance = ? AND asset_id = ? AND size = ?",
                (instance, a, size.value),
            ).fetchone()
            if had is None:
                cur = conn.execute(
                    "INSERT INTO photo_pictures(instance, asset_id, size, state, asked_at)"
                    " VALUES (?, ?, ?, 'wait', ?)",
                    (instance, a, size.value, now),
                )
                out[a] = int(cur.lastrowid or 0)
                continue
            out[a] = int(had["id"])
            if had["state"] == "none" and had["asked_at"] > stale:
                continue
            gone = had["state"] == "none" or (
                had["state"] == "ready"
                and not pictures.has(cfg.check.pictures_dir, had["token"] or "x")
            )
            conn.execute(
                "UPDATE photo_pictures SET asked_at = ?, state = ? WHERE id = ?",
                (now, "wait" if gone else had["state"], had["id"]),
            )
    return out


def _here(conn: sqlite3.Connection, instance: str, asset_id: str, since: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assets WHERE instance = ? AND asset_id = ? AND seen_at >= ?",
        (instance, asset_id, since),
    ).fetchone()
    return row is not None


def states(conn: sqlite3.Connection, ids: Iterable[int]) -> dict[int, str]:
    """How far each picture is. One that is gone from the list reads "none"."""
    out = {}
    for i in ids:
        r = conn.execute("SELECT state FROM photo_pictures WHERE id = ?", (i,)).fetchone()
        out[i] = r["state"] if r is not None else "none"
    return out


def picture(conn: sqlite3.Connection, cfg: Config, pic_id: int) -> bytes:
    """One picture, if every check still passes. Anything else is "not there"
    (KeyError), without saying why."""
    r = conn.execute("SELECT * FROM photo_pictures WHERE id = ?", (pic_id,)).fetchone()
    if r is None or r["state"] != "ready" or r["token"] is None or r["asked_at"] < _at(KEEP):
        raise KeyError("picture")
    need = index.current(conn, cfg, r["instance"])
    since = seen_since(conn, r["instance"])
    if (
        need is None
        or not _here(conn, r["instance"], r["asset_id"], since)
        or not gate.clear(conn, r["instance"], r["asset_id"], need)
    ):
        raise KeyError("picture")
    data = pictures.get(cfg.check.pictures_dir, r["token"])
    if data is None:
        raise KeyError("picture")
    return data


# -- the worker --------------------------------------------------------------------------


def tokens(conn: sqlite3.Connection) -> set[str]:
    """The files the page may still ask for (check/store.py asks)."""
    return {
        r["token"]
        for r in conn.execute(
            "SELECT token FROM photo_pictures WHERE token IS NOT NULL AND asked_at >= ?",
            (_at(KEEP),),
        )
    }


def waiting(
    conn: sqlite3.Connection, limit: int = 8, *, skip: Collection[str] = ()
) -> list[sqlite3.Row]:
    """The next pictures to fetch: a large one first, then the page opened last.
    ``skip``: servers to leave out."""
    return conn.execute(
        "SELECT * FROM photo_pictures WHERE state = 'wait' AND asked_at >= ?"  # noqa: S608
        f" AND instance NOT IN ({','.join('?' * len(skip))}) ORDER BY size, asked_at DESC, id"
        " LIMIT ?",
        (_at(WAIT), *skip, limit),
    ).fetchall()


def fetch(conn: sqlite3.Connection, cfg: Config, client: ImmichClient, row: sqlite3.Row) -> bool:
    """Get one picture, if it may be shown. ``client`` has the leave-alone guard."""
    instance, asset_id, size = row["instance"], row["asset_id"], Size(row["size"])
    folder = cfg.check.pictures_dir
    need = index.current(conn, cfg, instance)
    if need is None or not gate.clear(conn, instance, asset_id, need):
        _set(conn, row["id"], "none", None)
        return False
    try:
        # A fresh look: added to a listed album since, or a corrected birthday.
        leave_guard.look(client, asset_id)
        if not gate.clear(conn, instance, asset_id, need):
            _set(conn, row["id"], "none", None)
            return False
        data = pictures.shrink(client.preview(asset_id, small=size is Size.TILE), SIDE[size])
    except AssetFault:
        _set(conn, row["id"], "none", None)
        return False
    make_room(conn, cfg, len(data))
    token = secrets.token_urlsafe(24)
    _set(conn, row["id"], "wait", token, len(data))  # saved first: a sweep deletes unknown files
    try:
        pictures.put(folder, token, data)
    except OSError:
        _set(conn, row["id"], "none", None)
        raise
    _set(conn, row["id"], "ready", token, len(data))
    return True


def _set(
    conn: sqlite3.Connection, pic_id: int, state: str, token: str | None, size: int = 0
) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE photo_pictures SET state = ?, token = ?, bytes = ? WHERE id = ?",
            (state, token, size, pic_id),
        )


def make_room(conn: sqlite3.Connection, cfg: Config, more: int = 0) -> int:
    """Delete pictures nobody looks at any more, and the oldest past the limits."""
    rows = conn.execute("SELECT * FROM photo_pictures ORDER BY asked_at DESC, id DESC").fetchall()
    keep, wait = _at(KEEP), _at(WAIT)
    count, size, gone = 1 if more else 0, more, []
    for r in rows:
        if r["state"] == "ready":
            count, size = count + 1, size + r["bytes"]
        late = r["asked_at"] < (wait if r["state"] == "wait" else keep)
        if late or (r["state"] == "ready" and (count > MAX_COUNT or size > MAX_BYTES)):
            gone.append(r)
    _drop(conn, cfg, gone)
    return len(gone)


def forget_all(conn: sqlite3.Connection, cfg: Config) -> None:
    """When the worker starts: nothing from before is left."""
    _drop(conn, cfg, conn.execute("SELECT * FROM photo_pictures").fetchall())


def _drop(conn: sqlite3.Connection, cfg: Config, rows: list[sqlite3.Row]) -> None:
    if not rows:
        return
    for r in rows:
        if r["token"] is not None:
            pictures.drop(cfg.check.pictures_dir, r["token"])
    with tx(conn):
        conn.executemany("DELETE FROM photo_pictures WHERE id = ?", [(r["id"],) for r in rows])
