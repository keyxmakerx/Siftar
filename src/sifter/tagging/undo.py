"""Undo a tag job: put back exactly what it changed, newest change first.

Only changes nothing else has touched since are reversed. If a later job
added or removed the same tag on the same asset, that change is left as it
is and counted as a conflict, so undo never fights a newer job or the user.
Like every write path it runs as a dry run unless asked to go live.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path

from ..config import Config
from ..db import tx
from ..failures import ErrorCode, SifterError
from ..immich.client import ImmichClient
from ..instances import verify
from ..jobs import JobKind, JobMode, JobResult, JobRunner, RunnerLimits, create_job, job_row
from ..ledger import Action, Change, Entry, entries, inverse, mark_undone, record
from ..rails import KillSwitch, WriteBudget, WriteLimits

_TAG_ACTIONS = (Action.TAG_ADD, Action.TAG_REMOVE)


class CannotUndo(SifterError):
    code = ErrorCode.INVARIANT


def _later_touch(conn: sqlite3.Connection, e: Entry) -> bool:
    row = conn.execute(
        "SELECT 1 FROM ledger WHERE instance = ? AND asset_id = ? AND target = ? AND id > ?"
        " AND undone_by IS NULL AND job_id != ? AND action IN (?, ?) LIMIT 1",
        (e.instance, e.asset_id, e.target, e.id, e.job_id, *[a.value for a in _TAG_ACTIONS]),
    ).fetchone()
    return row is not None


def run_undo(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    target_job: int,
    *,
    live: bool = False,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    try:
        row = job_row(conn, target_job)
    except KeyError:
        raise CannotUndo() from None
    if (
        row["kind"] != JobKind.TAG.value
        or row["mode"] != JobMode.LIVE.value
        or row["instance"] != instance
    ):
        raise CannotUndo()

    todo = [e for e in entries(conn, target_job) if e.action in _TAG_ACTIONS and e.asset_id]
    by_asset: dict[str, list[Entry]] = defaultdict(list)
    for e in todo:
        by_asset[e.asset_id or ""].append(e)
    order = sorted(by_asset)

    job_id = create_job(
        conn, JobKind.UNDO, JobMode.LIVE if live else JobMode.DRY_RUN, instance=instance
    )
    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.sifter.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
        probe=client.ping,
        **kwargs,
    )
    budget = WriteBudget(
        WriteLimits(
            per_minute=cfg.rails.writes_per_minute,
            per_run=cfg.rails.max_writes_per_run,
            tags_per_asset=cfg.rails.max_tags_per_asset,
        ),
        **kwargs,
    )
    rep = runner.report
    size = cfg.sifter.batch_size

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        start = int(cursor or 0)
        ids = order[start : start + size]
        nxt = str(start + size) if start + size < len(order) else None
        return ids, nxt

    def work(asset_id: str, batch: int) -> None:
        # Entries already undone by an earlier, interrupted run of this undo are gone.
        pending = [
            (e, c)
            for e, c in inverse(by_asset[asset_id])
            if conn.execute("SELECT undone_by FROM ledger WHERE id = ?", (e.id,)).fetchone()[0]
            is None
        ]
        ready: list[tuple[Entry, Change]] = []
        for e, c in pending:
            if _later_touch(conn, e):
                rep.add("undo_conflicts")
            else:
                ready.append((e, c))
        if not ready:
            rep.add("assets_unchanged")
            return
        rep.add("assets_changed")
        if not live:
            for _, c in ready:
                rep.add("tags_removed" if c.action is Action.TAG_REMOVE else "tags_added")
            return
        budget.acquire()
        _, present = client.asset_tags(asset_id)
        for e, c in ready:
            tag = c.target or ""
            want_on = bool(c.after)
            with tx(conn):
                if want_on and tag not in present:
                    client.add_tags(asset_id, [tag])
                    record(conn, job_id, batch, c)
                    rep.add("tags_added")
                elif not want_on and tag in present:
                    client.remove_tag(asset_id, tag)
                    record(conn, job_id, batch, c)
                    rep.add("tags_removed")
                else:
                    # Already as it was before the job; only the bookkeeping changes.
                    rep.add("tags_already_right")
                mark_undone(conn, e.id, job_id)

    return job_id, runner.run(fetch, work)
