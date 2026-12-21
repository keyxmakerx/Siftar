"""Inventory: learn which assets exist, by id, type and updatedAt only.

This is the first stage of every backfill. It writes nothing to Immich. It
pages through the instance's assets and records each one's id, type and
``updatedAt`` so later stages know what is new or changed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import Config
from .db import tx, utcnow
from .immich.client import AssetRef, ImmichClient
from .instances import ensure_row, verify
from .jobs import JobKind, JobMode, JobResult, JobRunner, JobState, RunnerLimits, create_job
from .rails import KillSwitch


def run_inventory(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    job_id: int | None = None,
    page_size: int = 250,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    with tx(conn):
        ensure_row(conn, instance)
    if job_id is None:
        job_id = create_job(conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance=instance)

    pages: dict[str, AssetRef] = {}

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        it = client.iter_assets(page_size=page_size, start=cursor)
        items, nxt = next(it)
        pages.clear()
        for a in items:
            pages[a.id] = a
        return [a.id for a in items], nxt

    def work(asset_id: str, batch: int) -> None:
        a = pages[asset_id]
        with tx(conn):
            conn.execute(
                "INSERT INTO assets(instance, asset_id, type, updated_at, seen_at, taken_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(instance, asset_id) DO UPDATE SET"
                "   type = excluded.type,"
                "   taken_at = excluded.taken_at,"
                "   seen_at = excluded.seen_at,"
                "   status = CASE WHEN assets.updated_at IS NOT excluded.updated_at"
                "            THEN 'new' ELSE assets.status END,"
                "   updated_at = excluded.updated_at",
                (instance, a.id, a.asset_type.value, a.updatedAt, utcnow(), a.fileCreatedAt),
            )

    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
        probe=client.ping,
        **kwargs,
    )
    return job_id, runner.run(fetch, work)


def seen_since(conn: sqlite3.Connection, instance: str) -> str:
    """When the last finished library check began ("" if there was none). An
    item whose ``seen_at`` is older has left the library, or is in Immich's
    trash or Locked folder."""
    row = conn.execute(
        "SELECT created_at FROM jobs WHERE kind = ? AND instance = ? AND state = ?"
        " ORDER BY id DESC LIMIT 1",
        (JobKind.INVENTORY.value, instance, JobState.DONE.value),
    ).fetchone()
    return str(row["created_at"]) if row else ""
