"""Write one asset's Siftar block of one kind, recording every change.

Siftar's block is the one whose fingerprint matches ``describe_state``. The
cases, in order:

* another block of the same kind is there (someone edited Siftar's, or typed
  a lookalike): leave the description alone and let the asset go: Siftar
  doesn't touch that kind on it again;
* Siftar's block is gone (someone removed it): the same;
* the new text gives the same block: nothing to do;
* otherwise Siftar's block is replaced, added, or (no text) removed.

Just before writing, the description is read again. If it is not exactly what
was read before the model ran, the asset is skipped and counted: Siftar never
merges into a description that changed under it. Each write runs in one
transaction with its ledger row and state row. A dry run sends nothing and
produces the same counts. No text is ever stored, logged or reported.
"""

from __future__ import annotations

import sqlite3

from ..db import tx
from ..immich.client import ImmichClient
from ..ledger import Action, Change, record
from ..rails import WriteBudget
from ..safelog import Report
from . import blocks, state
from .blocks import Kind


class DescribeWriter:
    def __init__(
        self,
        conn: sqlite3.Connection,
        client: ImmichClient,
        instance: str,
        kind: Kind,
        *,
        job_id: int,
        live: bool,
        budget: WriteBudget,
        report: Report,
        model: str,
    ) -> None:
        self.conn = conn
        self.client = client
        self.instance = instance
        self.kind = kind
        self.job_id = job_id
        self.live = live
        self.budget = budget
        self.report = report
        self.model = model
        self.key = state.key(conn)

    def mac(self, body: str) -> str | None:
        return blocks.mac(self.key, self.kind, body) if body else None

    def released(self, asset_id: str) -> bool:
        return state.get(self.conn, self.instance, asset_id, self.kind).released

    def apply(self, asset_id: str, before: str, body: str, batch: int) -> str | None:
        """Bring Siftar's block on ``asset_id`` to ``body`` ("" for none).

        ``before`` is the description as read before the model ran. Returns the
        fingerprint of the block now there (None: none), or None if skipped.
        """
        rep = self.report
        st = state.get(self.conn, self.instance, asset_id, self.kind)
        if st.released:
            rep.add("assets_left_to_you")
            return None
        found = blocks.find(before, self.kind)
        ours = [f for f in found if st.mac and blocks.mac(self.key, self.kind, f.body) == st.mac]
        mine = ours[0] if ours else None
        if len(found) > len(ours[:1]) or (st.mac and mine is None):
            # Edited, removed or typed by someone else: theirs now.
            rep.add("blocks_changed_by_you" if found else "blocks_removed_by_you")
            if self.live:
                with tx(self.conn):
                    state.put(
                        self.conn,
                        self.instance,
                        asset_id,
                        self.kind,
                        mac=None,
                        model=st.model,
                        job_id=self.job_id,
                        released=True,
                    )
            return None
        new_mac = self.mac(body)
        if new_mac == st.mac:
            rep.add("assets_unchanged")
            if self.live and st.model != self.model:
                # Read by this model now, so a resumed or later run skips it.
                with tx(self.conn):
                    state.put(
                        self.conn,
                        self.instance,
                        asset_id,
                        self.kind,
                        mac=st.mac,
                        model=self.model,
                        job_id=self.job_id,
                    )
            return new_mac
        after = before
        if mine is not None:
            after = blocks.remove(after, mine)
        if body:
            after = blocks.add(after, self.kind, body)
        verb = "blocks_removed" if not body else "blocks_replaced" if mine else "blocks_added"
        if not self.live:
            rep.add(verb)
            rep.add(f"length_{blocks.length_bucket(body)}")
            return new_mac
        self.budget.acquire()
        if self.client.description(asset_id) != before:
            rep.add("assets_changed_while_reading")
            return None
        with tx(self.conn):
            self.client.set_description(asset_id, after, taking_off=not body)
            record(
                self.conn,
                self.job_id,
                batch,
                Change(
                    self.instance,
                    asset_id,
                    Action.DESCRIBE,
                    self.kind.value,
                    before=st.mac,
                    after=new_mac,
                ),
            )
            state.put(
                self.conn,
                self.instance,
                asset_id,
                self.kind,
                mac=new_mac,
                model=self.model,
                job_id=self.job_id,
            )
        rep.add(verb)
        rep.add(f"length_{blocks.length_bucket(body)}")
        return new_mac
