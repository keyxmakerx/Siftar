"""The tag job: plan every scored asset, then write the plan (or count it).

Order of checks for a live run:

1. A finished dry run of the same mapping must exist, and be recent.
2. Tag ids are re-read from the server.
3. The shift check compares the new plan with the tags Sifter has written;
   if too much would change, the job pauses before writing anything.
4. Per asset: the kill switch, the write budget and the same-tag stop.

Reports hold counts only. Which tags, which labels and which assets never
leave the database.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import sqlite3
from collections.abc import Mapping as MappingT
from pathlib import Path

from ..config import Config
from ..db import tx
from ..failures import ErrorCode, SifterError
from ..immich.client import ImmichClient
from ..instances import ensure_row, verify
from ..jobs import JobKind, JobMode, JobResult, JobRunner, JobState, RunnerLimits, create_job
from ..models import store as mstore
from ..rails import (
    KillSwitch,
    PauseReason,
    RailTripped,
    SameTagStop,
    WriteBudget,
    WriteLimits,
    shift_ratio,
)
from . import registry, scores
from .plan import Plan, family_of, plan_tags
from .safety import indicates_minor
from .vocab import Mapping, load_mapping
from .writer import TagWriter


class DryRunRequired(SifterError):
    code = ErrorCode.DRY_RUN_REQUIRED


def mapping_version(path: Path) -> str:
    """A hash of the mapping file, so a live run can match its dry run."""
    return "map-" + hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def check_mapping(m: Mapping) -> dict[str, int]:
    """Counts describing a mapping. Rules that can never apply are counted too."""
    blocked = sum(1 for r in m.labels if indicates_minor(r.label) or indicates_minor(r.tag))
    return {
        "families": len(m.families),
        "families_off": sum(1 for f in m.families.values() if not f.enabled),
        "label_rules": len(m.labels),
        "category_rules": len(m.categories),
        "rules_never_applied_safety": blocked,
        "models": len({r.model for r in m.labels} | {c.model for c in m.categories}),
    }


def model_versions(conn: sqlite3.Connection, m: Mapping) -> dict[str, str]:
    names = {r.model for r in m.labels} | {c.model for c in m.categories}
    out = {}
    for n in sorted(names):
        v = mstore.active_version(conn, n)
        if v is not None:
            out[n] = v
    return out


def model_categories(cfg: Config, versions: dict[str, str]) -> dict[str, dict[str, str]]:
    """Label categories from each model's labels file, for [[categories]] rules."""
    from ..scoring.labels import load_labels

    store = mstore.ModelStore(cfg.models.dir)
    out: dict[str, dict[str, str]] = {}
    for name, ver in versions.items():
        try:
            m = store.get_manifest(name, ver)
            lf = m.labels_file()
            if lf is None:
                continue
            _, cats = load_labels(store.final_dir(m) / lf.path, m.labels)
        except (KeyError, OSError, ValueError, SifterError):
            continue
        out[name] = cats
    return out


def _recent_dry_run(
    conn: sqlite3.Connection, instance: str, rules_version: str, max_age_h: float
) -> bool:
    row = conn.execute(
        "SELECT updated_at FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND state = ?"
        " AND rules_version = ? ORDER BY id DESC LIMIT 1",
        (JobKind.TAG.value, JobMode.DRY_RUN.value, instance, JobState.DONE.value, rules_version),
    ).fetchone()
    if row is None:
        return False
    at = _dt.datetime.fromisoformat(row["updated_at"])
    return _dt.datetime.now(_dt.UTC) - at <= _dt.timedelta(hours=max_age_h)


class _Planner:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        mapping: Mapping,
        versions: dict[str, str],
        categories: MappingT[str, MappingT[str, str]] | None,
    ) -> None:
        self.conn = conn
        self.instance = instance
        self.mapping = mapping
        self.versions = versions
        self.categories = categories
        self.parent = cfg.sifter.parent_tag
        self.max_per_asset = cfg.rails.max_tags_per_asset

    def plan(self, asset_id: str) -> Plan:
        outs = scores.get(self.conn, self.instance, asset_id, self.versions, self.categories)
        return plan_tags(outs, self.mapping, parent=self.parent, max_per_asset=self.max_per_asset)

    def all_assets(self, page: int = 500) -> list[str]:
        out: list[str] = []
        after: str | None = None
        while True:
            ids = scores.page(self.conn, self.instance, self.versions, after, page)
            if not ids:
                return out
            out += ids
            after = ids[-1]


def _shift(planner: _Planner, writer: TagWriter) -> float:
    names = registry.reverse(planner.conn, planner.instance)
    before: dict[str, set[str]] = {}
    after: dict[str, set[str]] = {}
    for aid in planner.all_assets():
        had = writer.written(aid)
        if not had:
            continue
        before[aid] = {names.get(t, t) for t in had}
        after[aid] = set(planner.plan(aid).tags)
    return shift_ratio(before, after)


def run_tag_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    live: bool = False,
    mapping: Mapping | None = None,
    mapping_path: Path | None = None,
    categories: MappingT[str, MappingT[str, str]] | None = None,
    job_id: int | None = None,
    force_shift: bool = False,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    path = mapping_path or cfg.tagging.mapping
    if mapping is None:
        try:
            mapping = load_mapping(path)
        except (OSError, ValueError):
            raise SifterError(ErrorCode.MAPPING) from None
    rules_version = mapping_version(path) if path.exists() else "map-inline"
    with tx(conn):
        ensure_row(conn, instance)

    mode = JobMode.LIVE if live else JobMode.DRY_RUN
    if job_id is None:
        if live and not _recent_dry_run(
            conn, instance, rules_version, cfg.tagging.dry_run_max_age_h
        ):
            raise DryRunRequired()
        job_id = create_job(
            conn,
            JobKind.TAG,
            mode,
            instance=instance,
            rules_version=rules_version,
            caps={
                "max_writes_per_run": cfg.rails.max_writes_per_run,
                "max_tags_per_asset": cfg.rails.max_tags_per_asset,
            },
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
    budget_kwargs = {k: v for k, v in kwargs.items() if k in ("sleep", "clock")}
    budget = WriteBudget(
        WriteLimits(
            per_minute=cfg.rails.writes_per_minute,
            per_run=cfg.rails.max_writes_per_run,
            tags_per_asset=cfg.rails.max_tags_per_asset,
        ),
        **budget_kwargs,
    )
    writer = TagWriter(
        conn, client, instance, job_id=job_id, live=live, budget=budget, report=runner.report
    )
    versions = model_versions(conn, mapping)
    if categories is None and mapping.categories:
        categories = model_categories(cfg, versions)
    planner = _Planner(conn, cfg, instance, mapping, versions, categories)
    stop = SameTagStop(cfg.rails.same_tag_ratio, cfg.rails.same_tag_min_assets)
    exempt = set(cfg.rails.same_tag_exempt)
    parent = cfg.sifter.parent_tag

    fresh = conn.execute("SELECT batch FROM jobs WHERE id = ?", (job_id,)).fetchone()["batch"] == 0
    if live and fresh:
        try:
            runner.guard(lambda: registry.sync(conn, client, instance, parent))
            if not force_shift and _shift(planner, writer) > cfg.rails.shift_ratio:
                raise RailTripped(PauseReason.SHIFT)
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        ids = scores.page(conn, instance, versions, cursor, cfg.sifter.batch_size)
        nxt = ids[-1] if len(ids) == cfg.sifter.batch_size else None
        return ids, nxt

    def work(asset_id: str, batch: int) -> None:
        p = planner.plan(asset_id)
        if p.safety_skip:
            runner.report.add("assets_safety_skipped")
        runner.report.add("tags_dropped_by_limit", p.dropped_by_limit)
        runner.report.add("tags_blocked_safety", p.blocked)
        stop.observe(t for t in p.tags if family_of(t, parent) not in exempt)
        writer.apply(asset_id, p.tags, batch)

    return job_id, runner.run(fetch, work)
