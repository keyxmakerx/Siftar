"""Siftar's tags on the copies a transfer makes.

``bring`` puts the original's Siftar tags on its copy: those the transfer
carries, and never one the operator made themselves. They are created under
Siftar's parent tag on the target, recorded like any tag Siftar puts on, and so
come off again with undo.

Running a transfer again brings them up to date. A tag an earlier transfer put
on a copy comes off if the original no longer has it. That holds too for copies
this transfer doesn't pick (any more), which it looks at last: an item that lost
the very tag it was picked by would never be seen otherwise. The copy itself
always stays.

What the people on the target did wins: a tag they had there already isn't
Siftar's to take off, and one they took off isn't put on again. A copy that the
child-safety check stops, on either server, gets no tags, and loses those a
transfer gave it.
"""

from __future__ import annotations

import sqlite3

from ..ai import marks
from ..db import tx
from ..failures import AssetFault, ErrorCode
from ..immich.client import ImmichClient
from ..jobs import Fetch, JobKind, Work
from ..ledger import Action, Change, current_targets, record
from ..photos import marks as yours
from ..rails import WriteBudget
from ..safelog import Report
from ..tagging import registry, safety
from ..tagging.scores import safety_flagged
from .spec import TransferSpec, under

OLD = "~old/"  # cursors of the last part: copies made by earlier transfers


def put_on(conn: sqlite3.Connection, instance: str, asset_id: str, source: str) -> set[str]:
    """Ids of the tags on this item that a transfer from ``source`` put there, by
    the ledger. Another server may hold the same file, with tags of its own."""
    last: dict[str, bool] = {}
    for r in conn.execute(
        "SELECT l.action, l.target, j.kind, json_extract(j.params, '$.source') AS source"
        " FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " WHERE l.instance = ? AND l.asset_id = ? AND l.undone_by IS NULL"
        " AND l.action IN (?, ?) ORDER BY l.id",
        (instance, asset_id, Action.TAG_ADD.value, Action.TAG_REMOVE.value),
    ):
        last[r["target"]] = (
            r["action"] == Action.TAG_ADD.value
            and r["kind"] == JobKind.TRANSFER.value
            and r["source"] == source
        )
    return {t for t, on in last.items() if on}


class TagCarrier:
    def __init__(
        self,
        conn: sqlite3.Connection,
        spec: TransferSpec,
        source: ImmichClient,
        target: ImmichClient,
        parent: str,
        known: dict[str, str],
        job_id: int,
        live: bool,
        report: Report,
        budget: WriteBudget,
    ) -> None:
        self.conn = conn
        self.spec = spec
        self.source = source
        self.target = target
        self.parent = parent
        self.job_id = job_id
        self.live = live
        self.report = report
        self.budget = budget
        self._names = {i: path for path, i in known.items()}  # the source's tags
        self._there: dict[str, str] = {}  # the target's, in a dry run
        self._old: dict[str, str] = {}  # originals in this batch of the last part -> copies

        self._seen: set[str] = set()  # in a dry run: copies counted already

    def begin(self) -> None:
        if self.live:
            registry.sync(self.conn, self.target, self.spec.target, self.parent)
        else:
            self._there = self.target.tags_under(self.parent)

    # -- one copy ------------------------------------------------------------------

    def _of(self, asset_id: str) -> set[str]:
        """The full paths of Siftar's tags on the original now."""
        if self._stopped(self.spec.source, asset_id):
            return set()
        ids = self.source.asset_tags(asset_id)[1]
        return {self._names[i] for i in ids if i in self._names}

    def _stopped(self, instance: str, asset_id: str) -> bool:
        return safety.held(self.conn, instance, asset_id) or safety_flagged(
            self.conn, instance, asset_id
        )

    def bring(self, asset_id: str, copy_id: str | None, batch: int) -> None:
        """Tags for the copy of a picked item. ``copy_id``: None if a dry run
        would only make it."""
        has = self._of(asset_id)
        stopped = self._stopped(self.spec.source, asset_id)
        want = {p for p in has if self.spec.carries(p.removeprefix(self.parent + "/"))}
        self._update(copy_id, want, has, batch, stopped)

    def _update(
        self, copy_id: str | None, want: set[str], has: set[str], batch: int, stopped: bool
    ) -> None:
        """``has``: the original's tags. ``stopped``: by the child-safety check."""
        if copy_id is None:
            self.report.add("tags_added", len(want))
            return
        if not self.live:  # for real, doing it twice changes nothing, and a retry needs it
            if copy_id in self._seen:
                return
            self._seen.add(copy_id)
        to = self.spec.target
        if stopped or self._stopped(to, copy_id):
            stopped, want, has = True, set(), set()
        given = put_on(self.conn, to, copy_id, self.spec.source)
        if not want and not given:
            return
        present = self.target.asset_tags(copy_id)[1]
        if self.live:
            ids, made = registry.ensure(
                self.conn, self.target, to, want, job_id=self.job_id, batch=batch
            )
            self.report.add("tags_created", made)
            paths = registry.reverse(self.conn, to)
        else:
            ids = {p: self._there.get(p, "new:" + p) for p in want}
            paths = {i: p for p, i in self._there.items()}
        ai_on, ai_off = marks.of(self.conn, to, copy_id)
        you_on, you_off = yours.of(self.conn, to, copy_id)
        off = (
            current_targets(self.conn, to, copy_id, Action.TAG_ADD, Action.TAG_REMOVE)
            | ai_off
            | you_off
        )
        add = sorted(set(ids.values()) - present - off)
        # Not one whose name is unknown: it was deleted there, or is another's now.
        gone = {t for t in given & present if t in paths and paths[t] not in has}
        if not stopped:
            gone -= ai_on | you_on  # put on there by a correction or an AI app since
        self.report.add("tags_added", len(add))
        self.report.add("tags_removed", len(gone))
        if not self.live or not (add or gone):
            return
        self.budget.acquire()
        if add:
            with tx(self.conn):
                self.target.add_tags(copy_id, add)
                for t in add:
                    self._record(batch, copy_id, Action.TAG_ADD, t)
        for t in sorted(gone):
            with tx(self.conn):
                self.target.remove_tag(copy_id, t)
                self._record(batch, copy_id, Action.TAG_REMOVE, t)
                if t in ai_on:
                    self._record(batch, copy_id, Action.AI_TAG_REMOVE, t)
                if t in you_on:
                    self._record(batch, copy_id, Action.YOU_TAG_REMOVE, t)

    def _record(self, batch: int, copy_id: str, action: Action, tag: str) -> None:
        on = action is Action.TAG_ADD
        change = Change(self.spec.target, copy_id, action, tag, before=not on, after=on)
        record(self.conn, self.job_id, batch, change)

    # -- copies made by earlier transfers ----------------------------------------------

    def after(self, fetch: Fetch, size: int) -> Fetch:
        """``fetch``, and then the earlier copies that have tags from a transfer."""

        def both(cursor: str | None) -> tuple[list[str], str | None]:
            if cursor is None or not cursor.startswith(OLD):
                self._old.clear()
                ids, token = fetch(cursor)
                return ids, token if token is not None else OLD
            rows = self.conn.execute(
                "SELECT source_asset, target_asset, MAX(job_id) FROM transfers t"
                " WHERE source_instance = ? AND target_instance = ? AND job_id != ?"
                " AND state IN ('copied', 'linked') AND source_asset > ?"
                " AND EXISTS (SELECT 1 FROM ledger l WHERE l.instance = t.target_instance"
                "  AND l.asset_id = t.target_asset AND l.action = ? AND l.undone_by IS NULL)"
                " GROUP BY source_asset ORDER BY source_asset LIMIT ?",
                (
                    self.spec.source,
                    self.spec.target,
                    self.job_id,
                    cursor.removeprefix(OLD),
                    Action.TAG_ADD.value,
                    size,
                ),
            ).fetchall()
            self._old = {r["source_asset"]: r["target_asset"] for r in rows}
            ids = list(self._old)
            return ids, OLD + ids[-1] if len(ids) == size else None

        return both

    def or_old(self, work: Work) -> Work:
        def either(asset_id: str, batch: int) -> None:
            if asset_id in self._old:
                self._look_again(asset_id, self._old[asset_id], batch)
            else:
                work(asset_id, batch)

        return either

    def _look_again(self, asset_id: str, copy_id: str, batch: int) -> None:
        try:
            has = self._of(asset_id)
            stopped = self._stopped(self.spec.source, asset_id)
            if not stopped:
                if self._picked(asset_id, has):
                    return  # done with the rest
                self.source.may_change(asset_id)  # left alone: nothing about it is passed on
            if self.target.asset(copy_id).isTrashed:
                return
        except AssetFault as fault:
            if fault.code not in (ErrorCode.HTTP_404, ErrorCode.HTTP_4XX):
                raise
            return  # the original or the copy is gone for good: nothing to keep in step
        self._update(copy_id, set(), has, batch, stopped)

    def _picked(self, asset_id: str, has: set[str]) -> bool:
        if self.spec.album and self.spec.album not in self.source.album_ids(asset_id):
            return False
        some = [any(under(p, f"{self.parent}/{t}") for p in has) for t in self.spec.tags]
        return not some or (any if self.spec.match == "any" else all)(some)
