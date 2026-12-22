"""Album clean-ups for the rules job: rename, merge, adopt, and duplicates.

Album-level steps (adopt, rename) happen once at the start of a live run;
merges move items one by one inside the normal per-asset loop, so a paused
or capped run picks up where it stopped and undo works item by item.

Names of albums are the operator's data. They come from the rules file only:
Siftar never reads an album's name from Immich, and none of this writes a
name to a log, a report or an answer. Reports hold counts.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from ..ai import marks
from ..db import tx, utcnow
from ..immich.client import ImmichClient
from ..leave import store as leave
from ..ledger import Action, Change, record
from ..rails import PauseReason, RailTripped
from .model import Rules


def cached(conn: sqlite3.Connection, instance: str) -> dict[str, str]:
    """Siftar's album titles (from the rules) and their Immich ids."""
    rows = conn.execute("SELECT value, album_id FROM album_ids WHERE instance = ?", (instance,))
    return {r["value"]: r["album_id"] for r in rows}


def find(amap: dict[str, str], title: str) -> str | None:
    if title in amap:
        return amap[title]
    key = title.casefold()
    for t, aid in amap.items():
        if t.casefold() == key:
            return aid
    return None


def _owned(conn: sqlite3.Connection, instance: str, album_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT adopted FROM owned WHERE instance = ? AND kind = 'album' AND object_id = ?",
        (instance, album_id),
    ).fetchone()


def planned(
    conn: sqlite3.Connection, instance: str, rules: Rules, *, renames: bool = True
) -> dict[str, str]:
    """The album map as it will be once adoptions and renames are done.

    A dry run uses this to count what the per-asset steps would do."""
    amap = cached(conn, instance)
    for a in rules.album_rules("adopt"):
        if find(amap, a.name or "") is None and a.adopt not in amap.values():
            amap[a.name or ""] = a.adopt or ""
    for a in rules.album_rules("rename") if renames else []:
        old = find(amap, a.rename or "")
        if old is not None and find(amap, a.to or "") is None:
            amap[a.to or ""] = old
    return amap


@dataclass
class Cap:
    """Merge moves and adoptions in one run, up to ``rails.album_cap``."""

    limit: int
    n: int = 0

    def take(self) -> None:
        if self.n >= self.limit:
            raise RailTripped(PauseReason.DESTRUCTIVE_CAP)
        self.n += 1


@dataclass
class AlbumSteps:
    conn: sqlite3.Connection
    instance: str
    client: ImmichClient
    rules: Rules
    live: bool
    job_id: int
    add: Callable[..., None]  # report counter
    cap: Cap
    owner: Callable[[], str]  # the key's user id
    members: dict[str, list[tuple[str, str]]] = field(default_factory=dict)

    # -- album-level, once per run --------------------------------------------

    def adopt_and_rename(self) -> None:
        conn, instance = self.conn, self.instance
        existing = None
        for a in self.rules.album_rules("adopt"):
            amap = cached(conn, instance)
            aid = a.adopt or ""
            have = find(amap, a.name or "")
            if have == aid:
                continue  # done already
            if have is not None:
                self.add("adopt_name_taken")
                continue
            if aid in amap.values() or _owned(conn, instance, aid) is not None:
                self.add("adopt_already_siftar")
                continue
            if aid in leave.ids(conn, instance, leave.Kind.ALBUM):
                self.add("adopt_left_alone")
                continue
            if existing is None:
                existing = self.client.album_ids()
            if aid not in existing:
                self.add("adopt_missing")
                continue
            if self.client.album_owner(aid) != self.owner():
                self.add("adopt_not_yours")
                continue
            if not self.live:
                self.add("albums_to_adopt")
                continue
            self.cap.take()
            now = utcnow()
            with tx(conn):
                conn.execute(
                    "INSERT INTO owned(instance, kind, object_id, adopted, job_id, created_at)"
                    " VALUES (?, 'album', ?, 1, ?, ?)",
                    (instance, aid, self.job_id, now),
                )
                conn.execute(
                    "INSERT INTO album_ids(instance, value, album_id, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (instance, a.name, aid, now),
                )
                record(conn, self.job_id, 0, Change(instance, None, Action.ALBUM_ADOPT, aid))
            self.add("albums_adopted")

        for a in self.rules.album_rules("rename"):
            amap = (
                cached(conn, instance)
                if self.live
                else planned(conn, instance, self.rules, renames=False)
            )
            old = find(amap, a.rename or "")
            new = find(amap, a.to or "")
            if old is None:
                if new is None:
                    self.add("rename_missing")
                continue  # missing, or renamed already
            if new is not None and new != old:
                self.add("rename_taken")
                continue
            own = _owned(conn, instance, old)
            if own is None or own["adopted"]:
                self.add("rename_not_siftars")  # adopted albums keep the name you gave them
                continue
            if not self.live:
                if new is None:
                    self.add("albums_to_rename")
                continue
            if new == old:
                continue
            old_title = next(
                t
                for t, i in amap.items()
                if i == old and t.casefold() == (a.rename or "").casefold()
            )
            with tx(conn):
                self.client.rename_album(old, self.rules.album_prefix + (a.to or ""))
                conn.execute(
                    "UPDATE album_ids SET value = ? WHERE instance = ? AND value = ?",
                    (a.to, instance, old_title),
                )
                record(
                    conn,
                    self.job_id,
                    0,
                    Change(instance, None, Action.ALBUM_RENAME, old, before=old_title, after=a.to),
                )
            self.add("albums_renamed")

    # -- merges: who moves where ----------------------------------------------

    def plan_merges(self, inventoried: set[str], alone: set[str]) -> None:
        """Which items sit in a merge's old albums. Ids only, listed once.
        Those in ``alone`` stay where they are."""
        conn, instance = self.conn, self.instance
        amap = cached(conn, instance) if self.live else planned(conn, instance, self.rules)
        self.members.clear()
        for a in self.rules.album_rules("merge"):
            into = self.rules.resolve(a.into or "")
            target = find(amap, into)
            for src in a.merge or []:
                sid = find(amap, src)
                if sid is None:
                    self.add("merge_source_missing")
                    continue
                if sid == target:
                    continue
                if _owned(conn, instance, sid) is None:
                    self.add("merge_not_siftars")
                    continue
                self.add("albums_left_empty")  # never deleted; a count for the plan
                for asset in self.client.album_members(sid):
                    if asset not in inventoried:
                        self.add("merge_not_inventoried")
                        continue
                    if asset in alone:
                        self.add("merge_left_alone")
                        continue
                    self.members.setdefault(asset, []).append((sid, into))

    def moves(self, asset_id: str) -> int:
        return len(self.members.get(asset_id, ()))


def move(
    steps: AlbumSteps,
    asset_id: str,
    batch: int,
    claimed: set[str],
    albums_now: set[str],
    album_id: Callable[[str, int], str],
) -> None:
    """Move one item out of a merge's old albums into the new one.

    ``claimed`` are the albums Siftar put it in (ledger); ``albums_now`` are
    the albums it is in on Immich, kept up to date here. Add first, then take
    out, so an item is never left in no album."""
    conn, instance, job_id = steps.conn, steps.instance, steps.job_id
    by_ai = marks.albums_of(conn, instance, asset_id) if asset_id in steps.members else set()
    for sid, into in steps.members.get(asset_id, ()):
        if sid not in albums_now:
            continue  # gone already (an earlier, interrupted run)
        mine = sid in claimed
        ai = not mine and sid in by_ai  # stays an AI app's in the new album
        if mine:
            put, take = Action.ALBUM_ADD, Action.ALBUM_REMOVE
        elif ai:
            put, take = Action.AI_ALBUM_ADD, Action.AI_ALBUM_REMOVE
        else:
            put, take = Action.ALBUM_MERGE_IN, Action.ALBUM_MERGE_OUT
        if not steps.live:
            steps.add("items_to_merge")
            if not mine and not ai:
                steps.add("merge_user_items")
            continue
        steps.cap.take()
        tid = album_id(into, batch)
        if tid not in albums_now:
            with tx(conn):
                steps.client.add_to_album(tid, asset_id)
                record(
                    conn,
                    job_id,
                    batch,
                    Change(
                        instance,
                        asset_id,
                        put,
                        tid,
                        before=False,
                        after=True,
                    ),
                )
            albums_now.add(tid)
            if mine:
                claimed.add(tid)
        with tx(conn):
            steps.client.remove_from_album(sid, asset_id)
            record(
                conn,
                job_id,
                batch,
                Change(
                    instance,
                    asset_id,
                    take,
                    sid,
                    before=True,
                    after=False,
                ),
            )
        albums_now.discard(sid)
        claimed.discard(sid)
        steps.add("items_merged")
        if not mine and not ai:
            steps.add("merge_user_items")


def duplicate_groups(
    client: ImmichClient, inventoried: set[str], add: Callable[..., None]
) -> list[list[str]]:
    """Immich's duplicate groups, cut to the items Siftar knows, two or more."""
    out = []
    for g in client.duplicates():
        ids = sorted({a for a in g if a in inventoried})
        if len(ids) < len(set(g)):
            add("dup_not_inventoried", len(set(g)) - len(ids))
        if len(ids) >= 2:
            out.append(ids)
    add("dup_groups", len(out))
    return out
