"""Write one asset's planned tags to Immich, recording every change.

The plan is diffed against what Siftar itself wrote (the ledger), never
against the asset's other tags:

* a planned tag Siftar has not written is added (unless the asset already
  has it, in which case it is left alone and not claimed),
* a tag Siftar wrote that is no longer planned is removed,
* tags the user added, or that other tools added, are never touched,
* a tag an AI app put on stays, and one it took off stays off (ai/marks.py),
  and so do the operator's own corrections (photos/marks.py), which also follow
  a merge of tags: one put on moves to the merged tag, and one taken off keeps
  the merged tag off,
* except on an item the child-safety check stops: Siftar takes off both, and
  takes the item out of the albums an AI app put it in.

Each call to Immich runs in its own transaction with the ledger rows that
describe it, so a failure halfway leaves the ledger matching the server.
In a dry run nothing is sent; the same counts are produced.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from typing import Any

from ..ai import marks
from ..db import tx
from ..immich.client import ImmichClient
from ..ledger import Action, Change, current_targets, record
from ..photos import marks as yours
from ..rails import WriteBudget
from ..safelog import Report
from . import registry

# In a dry run's params: tags it would create.
NEW_TAGS = "new_tags"


class TagWriter:
    def __init__(
        self,
        conn: sqlite3.Connection,
        client: ImmichClient | None,
        instance: str,
        *,
        job_id: int,
        live: bool,
        budget: WriteBudget,
        report: Report,
        group: Callable[[str], str | None] | None = None,
        merged: Callable[[str], str] | None = None,
    ) -> None:
        """``group`` names the count for a tag's group, by the tag's path.
        ``merged`` says which path a tag is written as now, after merges."""
        if live and client is None:
            raise ValueError("a live writer needs a client")
        self.conn = conn
        self.client = client
        self.instance = instance
        self.job_id = job_id
        self.live = live
        self.budget = budget
        self.report = report
        self.group = group
        self.merged = merged
        self._new_paths: set[str] | None = None  # read when first needed

    def written(self, asset_id: str) -> set[str]:
        """Tag ids Siftar has on this asset, by the ledger."""
        return current_targets(
            self.conn, self.instance, asset_id, Action.TAG_ADD, Action.TAG_REMOVE
        )

    def touched(self, asset_id: str) -> bool:
        """Whether a safety stop has anything to take back here: a tag from
        Siftar, or a tag or album place from an AI app."""
        return (
            bool(self.written(asset_id))
            or bool(marks.of(self.conn, self.instance, asset_id)[0])
            or bool(yours.of(self.conn, self.instance, asset_id)[0])
            or bool(marks.albums_of(self.conn, self.instance, asset_id))
            or any(self._own(asset_id, k) for k in ("tag", "album"))
        )

    def _own(self, asset_id: str, kind: str) -> set[str]:
        return marks.own_added(self.conn, self.instance, asset_id, kind)

    def _follow(
        self, on: set[str], off: set[str], have: set[str], wanted: dict[str, str], batch: int
    ) -> tuple[dict[str, str], set[str]]:
        """What merges do to corrections: each tag they put on that is written as
        another tag now, with that tag, and the tags that stay off because a part
        of them was taken off. Such a tag doesn't stay off if the item has it, or
        has another part of it that nobody took off. ``have``: what a tag run or an
        AI app put on. ``wanted``: the ids of the tags planned now."""
        if self.merged is None or not on | off:
            return {}, set()
        names = registry.reverse(self.conn, self.instance)
        into = {
            t: self.merged(names[t])
            for t in on | off
            if t in names and self.merged(names[t]) != names[t]
        }
        ids = self._ids({p for t, p in into.items() if t in on}, batch)
        right = {self.merged(names[t]) for t in (have | on) - off if t in names}
        # A tag that isn't in Immich yet is no item's, so it needn't be kept off.
        known = {**registry.cached(self.conn, self.instance), **wanted, **ids}
        return (
            {t: ids[p] for t, p in into.items() if t in on},
            {known[p] for t, p in into.items() if t in off and p not in right and p in known},
        )

    def _ids(self, paths: Iterable[str], batch: int) -> dict[str, str]:
        """The tag id for each path. A dry run makes up one for a new tag."""
        paths = set(paths)
        if not paths:
            return {}
        if self.live:
            assert self.client is not None
            ids, made = registry.ensure(
                self.conn, self.client, self.instance, paths, job_id=self.job_id, batch=batch
            )
            self.report.add("tags_created", made)
            return {p: ids[p] for p in paths}
        have = registry.cached(self.conn, self.instance)
        new = self._new()
        out: dict[str, str] = {}
        for p in paths:
            if p in have:
                out[p] = have[p]
            else:
                if p not in new:
                    new.add(p)
                    self._note_new(new)
                    self.report.add("tags_created")
                out[p] = "new:" + p
        return out

    def _new(self) -> set[str]:
        """The new tags a dry run came across. They are the operator's names, so
        they stay in the job's own settings, for a run that goes on later."""
        if self._new_paths is None:
            self._new_paths = set(self._params().get(NEW_TAGS) or ())
            # One noted after the counts were last saved is counted here.
            self.report.add(
                "tags_created", max(0, len(self._new_paths) - self.report["tags_created"])
            )
        return self._new_paths

    def _params(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT params FROM jobs WHERE id = ?", (self.job_id,)).fetchone()
        return json.loads(row["params"] or "{}") if row is not None else {}

    def _note_new(self, new: set[str]) -> None:
        with tx(self.conn):
            self.conn.execute(
                "UPDATE jobs SET params = ? WHERE id = ?",
                (
                    json.dumps({**self._params(), NEW_TAGS: sorted(new)}, sort_keys=True),
                    self.job_id,
                ),
            )

    def _count_groups(self, ids: dict[str, str], added: Iterable[str]) -> None:
        added = set(added)
        for path, tag in ids.items():
            key = self.group(path) if self.group and tag in added else None
            if key:
                self.report.add(key)

    def apply(
        self, asset_id: str, want: Iterable[str], batch: int, *, safety_skip: bool = False
    ) -> None:
        """Bring Siftar's tags on ``asset_id`` to ``want`` (full tag paths).
        ``safety_skip``: the child-safety check stopped this item."""
        ids = self._ids(want, batch)
        want_ids = set(ids.values())
        have = self.written(asset_id)
        add = want_ids - have
        remove = have - want_ids
        ai_on, ai_off = marks.of(self.conn, self.instance, asset_id)
        self.report.add("tags_left_off_by_ai", len(add & ai_off))
        add -= ai_off
        remove -= ai_on
        you_on, you_off = yours.of(self.conn, self.instance, asset_id)
        moves, more_off = (
            ({}, set()) if safety_skip else self._follow(you_on, you_off, have | ai_on, ids, batch)
        )
        self.report.add("tags_left_off_by_you", len(add & (you_off | more_off)))
        add -= you_off | more_off
        remove -= you_on - set(moves)
        # A correction on a merged tag moves to the tag it is written as.
        you_new = set(moves.values()) - you_on - you_off
        you_strip = you_on if safety_skip else set(moves)
        ai_strip = ai_on if safety_skip else set()
        ai_albums = marks.albums_of(self.conn, self.instance, asset_id) if safety_skip else set()
        own_tags = self._own(asset_id, "tag") if safety_skip else set()
        own_albums = self._own(asset_id, "album") if safety_skip else set()
        if safety_skip:
            remove |= have & (ai_on | you_on)
        self.report.add("tags_kept", len(have & want_ids))
        strip = ai_strip | own_tags | you_strip
        if not (add or remove or strip or you_new or ai_albums or own_albums):
            self.report.add("assets_unchanged")
            return
        self.report.add("assets_changed")
        if not self.live:
            self.report.add("tags_added", len(add | you_new))
            self._count_groups(ids, add)
            self.report.add("tags_removed", len((remove | strip) - you_off))
            self.report.add("album_removes", len(ai_albums | own_albums))
            return

        assert self.client is not None
        self.budget.acquire()
        _, present = self.client.asset_tags(asset_id)
        put = sorted(add - present)
        self.report.add("tags_already_present", len(add & present))
        if put:
            with tx(self.conn):
                self.client.add_tags(asset_id, put)
                for t in put:
                    record(self.conn, self.job_id, batch, self._change(asset_id, True, t))
            self.report.add("tags_added", len(put))
            self._count_groups(ids, put)
        # On the item because they put it there, and now the plan's too: noted,
        # so that it stays when the correction is undone.
        claim = sorted(add & present & you_on)
        if claim:
            with tx(self.conn):
                for t in claim:
                    record(
                        self.conn,
                        self.job_id,
                        batch,
                        Change(self.instance, asset_id, Action.TAG_ADD, t, before=True, after=True),
                    )
        for t in sorted(you_new):
            on = t in present or t in put
            with tx(self.conn):
                if not on:
                    self.client.add_tags(asset_id, [t])
                record(
                    self.conn,
                    self.job_id,
                    batch,
                    Change(self.instance, asset_id, Action.YOU_TAG_ADD, t, before=on, after=True),
                )
            self.report.add("tags_already_present" if on else "tags_added")
        for t in sorted(remove | strip):
            # One they took off and that is there again is their own: not Siftar's
            # to take off.
            on = t in present and t not in you_off
            actions = [Action.TAG_REMOVE] if t in remove else []
            if t in ai_strip:
                actions.append(Action.AI_TAG_REMOVE)
            if t in you_strip:
                actions.append(Action.YOU_TAG_REMOVE)
            if t in own_tags:
                actions.append(Action.AI_OWN_TAG_REMOVE)
            with tx(self.conn):
                if on:
                    self.client.remove_tag(asset_id, t)
                # Recorded either way, so the ledger stops counting it as Siftar's.
                for action in actions:
                    record(
                        self.conn,
                        self.job_id,
                        batch,
                        Change(self.instance, asset_id, action, t, before=on, after=False),
                    )
            self.report.add("tags_removed" if on else "tags_gone_already")
        if ai_albums or own_albums:
            self._leave_albums(asset_id, ai_albums, own_albums, batch)

    def _leave_albums(self, asset_id: str, ai: set[str], own: set[str], batch: int) -> None:
        """Out of the albums an AI app put it in."""
        assert self.client is not None
        inside = self.client.album_ids(asset_id)
        by_rule = current_targets(
            self.conn, self.instance, asset_id, Action.ALBUM_ADD, Action.ALBUM_REMOVE
        )
        for aid in sorted(ai | own):
            on = aid in inside
            actions = [Action.AI_ALBUM_REMOVE] if aid in ai else []
            if aid in own:
                actions.append(Action.AI_OWN_ALBUM_REMOVE)
            if aid in by_rule:  # so the rules don't take it for still being there
                actions.append(Action.ALBUM_REMOVE)
            with tx(self.conn):
                if on:
                    self.client.remove_from_album(aid, asset_id)
                for action in actions:
                    record(
                        self.conn,
                        self.job_id,
                        batch,
                        Change(self.instance, asset_id, action, aid, before=on, after=False),
                    )
            self.report.add("album_removes" if on else "album_gone_already")

    def _change(self, asset_id: str, add: bool, tag_id: str) -> Change:
        return Change(
            self.instance,
            asset_id,
            Action.TAG_ADD if add else Action.TAG_REMOVE,
            tag_id,
            before=not add,
            after=add,
        )
