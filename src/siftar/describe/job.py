"""The job behind every kind of Siftar block: read each asset with a model,
then write the block (or, in a dry run, count what would change).

Order of checks for a live run:

1. The kind is switched on, and a finished dry run of the same model and
   settings exists and is recent.
2. Per asset: the kill switch, the minor-safety filter (stored image scores, a
   safety hold, then the text itself), the write budget and the same-text stop.

A safety hit treats the asset like an image hit: Siftar's tags and blocks come
off it, it is held so nothing is added later, and only a count is kept.

Reports hold counts only. The text never leaves memory except into Immich.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ..config import Config
from ..db import kv_get, kv_set, tx
from ..failures import ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import ensure_row, verify
from ..jobs import (
    ALL,
    JobKind,
    JobMode,
    JobResult,
    JobRunner,
    RunnerLimits,
    create_job,
    recent_dry_run,
)
from ..leave import guard as leave_guard
from ..rails import KillSwitch, PauseReason, SameTagStop, WriteBudget, WriteLimits
from ..safelog import Report
from ..tagging import safety, scores
from ..tagging.writer import TagWriter
from . import blocks
from .blocks import Kind
from .writer import DescribeWriter


class DryRunRequired(SiftarError):
    code = ErrorCode.DRY_RUN_REQUIRED


class SwitchedOff(SiftarError):
    code = ErrorCode.INVARIANT


def on_key(kind: Kind) -> str:
    return f"describe.on.{kind.value}"


def is_on(conn: sqlite3.Connection, kind: Kind) -> bool:
    return kv_get(conn, on_key(kind)) == "1"


def set_on(conn: sqlite3.Connection, kind: Kind, on: bool) -> None:
    with tx(conn):
        kv_set(conn, on_key(kind), "1" if on else None)


class Producer(Protocol):
    """What one kind needs: which assets, and how to read one."""

    kind: Kind
    job_kind: JobKind
    model_key: str  # name@version of the model in use
    max_chars: int
    sample: int  # assets a dry run reads
    max_age_h: float  # a live run's dry run must be this recent
    settings: dict[str, object]  # everything that changes the result, for the version hash

    def todo(self, after: str, size: int, live: bool) -> list[str]: ...

    def read(self, asset_id: str, report: Report) -> list[str]: ...


class Session(Protocol):
    """Optional extra a producer may have: work that needs a service started
    first (captions) and that may have to stop part way (the night ends)."""

    def begin(self, report: Report) -> PauseReason | None:
        """Get ready. A reason pauses the job before any picture is read."""
        ...

    def check(self) -> None:
        """Before each picture: raise RailTripped to pause the job."""
        ...

    def finish(self) -> None: ...


def version_of(kind: Kind, model_key: str, settings: dict[str, object]) -> str:
    body = json.dumps({"model": model_key, **settings}, sort_keys=True, default=str)
    return f"{kind.value}-" + hashlib.sha256(body.encode()).hexdigest()[:16]


def settings_version(p: Producer) -> str:
    return version_of(p.kind, p.model_key, p.settings)


def run_describe_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    producer: Producer,
    *,
    live: bool = False,
    job_id: int | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> tuple[int, JobResult]:
    p = producer
    if not is_on(conn, p.kind):
        raise SwitchedOff()
    version = settings_version(p)
    with tx(conn):
        ensure_row(conn, instance)
    if job_id is None:
        if live and not recent_dry_run(conn, p.job_kind, instance, version, p.max_age_h):
            raise DryRunRequired()
        job_id = create_job(
            conn,
            p.job_kind,
            JobMode.LIVE if live else JobMode.DRY_RUN,
            instance=instance,
            rules_version=version,
            caps={"max_writes_per_run": cfg.rails.max_writes_per_run},
            params={"model": p.model_key},
        )
    kw: dict[str, Callable] = {}
    if sleep is not None:
        kw["sleep"] = sleep
    if clock is not None:
        kw["clock"] = clock
    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
        probe=client.ping,
        **kw,
    )
    rep = runner.report
    budget = WriteBudget(
        WriteLimits(
            per_minute=cfg.rails.writes_per_minute,
            per_run=cfg.rails.max_writes_per_run,
            tags_per_asset=cfg.rails.max_tags_per_asset,
        ),
        **kw,
    )
    writer = DescribeWriter(
        conn,
        client,
        instance,
        p.kind,
        job_id=job_id,
        live=live,
        budget=budget,
        report=rep,
        model=p.model_key,
    )
    tags = TagWriter(conn, client, instance, job_id=job_id, live=live, budget=budget, report=rep)
    stop = SameTagStop(cfg.rails.same_tag_ratio, cfg.rails.same_tag_min_assets)
    size = cfg.siftar.batch_size
    seen = 0 if live else runner.items_saved()  # a dry run that goes on has read some

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        nonlocal seen
        want = size if live else max(0, min(size, p.sample - seen))
        if want == 0:
            return [], None
        ids = p.todo(cursor or "", want, live)
        seen += len(ids)
        done = len(ids) < want or (not live and seen >= p.sample)
        return ids, (None if done else ids[-1])

    def safety_stop(asset_id: str, before: str, batch: int, *, keep: bool = True) -> None:
        rep.add("assets_safety_skipped")
        if not live:
            return
        if keep:
            with tx(conn):
                safety.hold(conn, instance, asset_id, p.kind.value)
        # Siftar's own block of this kind comes off, and so do its tags
        # and what AI apps put on it.
        writer.apply(asset_id, before, "", batch)
        tags.apply(asset_id, [], batch, safety_skip=True)

    session = p if hasattr(p, "begin") else None
    reason = leave_guard.begin(conn, instance, client, runner, whole=False, shown=live)
    if reason is not None:
        return job_id, runner.pause(reason)

    def work(asset_id: str, batch: int) -> None:
        if session is not None:
            session.check()
        if writer.released(asset_id):
            rep.add("assets_left_to_you")
            return
        if not safety.left_alone(conn, instance, asset_id):
            leave_guard.look(client, asset_id)  # before a model reads it
        if safety.left_alone(conn, instance, asset_id):
            rep.add("assets_left_alone")
            return
        before = client.description(asset_id)
        flagged = scores.safety_flagged(conn, instance, asset_id)
        if flagged or safety.held(conn, instance, asset_id):
            # Held already: a birthday in Immich never becomes a hold for good.
            safety_stop(asset_id, before, batch, keep=flagged)
            return
        lines = p.read(asset_id, rep)
        body = blocks.clean(lines, max_chars=p.max_chars)
        rep.add("assets_read")
        # All that was read is checked, not only the part short enough to write.
        # The body is checked too: cutting a line can change what it says.
        full = blocks.clean(lines, capped=False)
        if any(safety.text_flagged(t) for t in ("\n".join(lines), full, body)):
            safety_stop(asset_id, before, batch)
            return
        if body:
            rep.add("assets_with_text")
        new_mac = writer.apply(asset_id, before, body, batch)
        if new_mac is not None:
            stop.observe([new_mac])

    def remaining(cursor: str | None) -> int:
        return len(p.todo(cursor or "", ALL if live else p.sample, live))

    if session is None:
        return job_id, runner.run(fetch, work, remaining=remaining)
    try:
        reason = session.begin(rep)
        if reason is not None:
            return job_id, runner.pause(reason)
        return job_id, runner.run(fetch, work, remaining=remaining)
    finally:
        session.finish()
