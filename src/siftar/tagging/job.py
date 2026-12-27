"""The tag job: plan every scored asset, then write the plan (or count it).

Order of checks for a live run:

1. A finished dry run of the same mapping must exist, and be recent.
2. Tag ids are re-read from the server.
3. The shift check compares the new plan with the tags Siftar has written;
   if too much would change, the job pauses before writing anything.
4. Per asset: the kill switch, the write budget and the same-tag stop.

A dry run doesn't stop at a tag that goes on nearly everything: it notes it, and
the operator says whether that is right before a real run (see runaway.py).

Reports hold counts only. Which tags, which labels and which assets never
leave the database.
"""

from __future__ import annotations

import enum
import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from collections.abc import Mapping as MappingT
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..carry_on import was_continued
from ..config import Config
from ..db import tx
from ..failures import ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import ensure_row, verify
from ..jobs import (
    JobKind,
    JobMode,
    JobResult,
    JobRunner,
    JobState,
    RunnerLimits,
    begun,
    covered,
    create_job,
    job_row,
    recent_dry_run,
)
from ..leave import guard as leave_guard
from ..models import store as mstore
from ..rails import (
    KillSwitch,
    PauseReason,
    RailTripped,
    SameTagNote,
    SameTagStop,
    WriteBudget,
    WriteLimits,
    shift_ratio,
)
from ..safelog import Report
from . import layer as tag_layer
from . import registry, runaway, scores, settle
from . import shares as tag_shares
from .plan import ModelScores, Plan, family_of, plan_tags
from .safety import held, indicates_minor, left_alone
from .vocab import LabelRule, Mapping, load_mapping
from .writer import TagWriter

# "tags_added.g3": tags added in the third group of the job (see _groups).
GROUP_KEY = "tags_added.g"


class DryRunRequired(SiftarError):
    code = ErrorCode.DRY_RUN_REQUIRED


def mapping_version(path: Path) -> str:
    """A hash of the mapping file, so a live run can match its dry run."""
    return "map-" + hashlib.sha256(path.read_bytes()).hexdigest()[:16]


class TagsUnanswered(SiftarError):
    code = ErrorCode.TAGS_UNANSWERED


def tag_rules_version(
    conn: sqlite3.Connection,
    path: Path,
    instance: str,
    layer: tag_layer.Layer | None = None,
    said: runaway.Said | None = None,
) -> str:
    """What a tag dry run and its live run must share: the mapping file, the
    changes to it saved from the web page, the learned tags and second-opinion
    models that are on (each with its version), and the tags left out here."""
    from ..judge.state import fingerprint as judge_fingerprint
    from ..learned.store import fingerprint as learned_fingerprint

    base = mapping_version(path) if path.exists() else "map-inline"
    learned = learned_fingerprint(conn, instance)
    layer = tag_layer.load(conn) if layer is None else layer
    said = runaway.load(conn, instance, layer) if said is None else said
    parts = (base, tag_layer.version(layer), learned, judge_fingerprint(conn), said.version())
    return "+".join(p for p in parts if p is not None)


def models_version(versions: MappingT[str, str]) -> str:
    """A hash of the model versions a plan uses. Tag dry runs record it, so
    tagging new uploads can tell when the models changed since its dry run."""
    body = json.dumps(dict(sorted(versions.items())), sort_keys=True).encode()
    return "mdl-" + hashlib.sha256(body).hexdigest()[:16]


# Shift check for a scoped job: only judged once this many of Siftar's own
# tags are on the items seen, so one edited photo can't trip it alone.
SCOPED_SHIFT_MIN_TAGS = 20


@dataclass
class Scope:
    """Limits a live tag job to a few items: the batches of tag new uploads.

    ``prepare`` runs for each item before it is planned (it scores the item).
    ``stop`` replaces the per-job runaway-tag check with one that remembers
    earlier batches. The shift check is counted over the items that already
    have Siftar tags, and trips before the item that tips it is written.
    """

    ids: list[str]
    prepare: Callable[[str, Report], None] | None = None
    stop: SameTagStop | None = None


def check_mapping(m: Mapping) -> dict[str, int]:
    """Counts describing a mapping. Rules that can never apply are counted too."""
    blocked = sum(1 for r in m.labels if indicates_minor(r.label) or indicates_minor(r.tag))
    return {
        "families": len(m.families),
        "families_off": sum(1 for f in m.families.values() if not f.enabled),
        "label_rules": len(m.labels),
        "category_rules": len(m.categories),
        "rules_never_applied_safety": blocked,
        "agreement_settings_unreachable": m.unreachable_agreement(),
        "models": len({r.model for r in m.labels} | {c.model for c in m.categories}),
    }


def model_versions(conn: sqlite3.Connection, m: Mapping) -> dict[str, str]:
    """The mapping's models that have an active version. A picture-describing
    or speech model is never one: it has no labels to score, even if a rule
    names it, and must not be taken for a model that checks for minors."""
    names = {r.model for r in m.labels} | {c.model for c in m.categories}
    out = {}
    for n in sorted(names):
        v = mstore.active_version(conn, n)
        if v is not None and not mstore.is_text_model(conn, n, v):
            out[n] = v
    return out


def safety_models(cfg: Config, versions: dict[str, str]) -> frozenset[str]:
    """Models whose labels include any on the minor-safety list. A learned or
    detector tag is planned only on items all of these have scored (see
    _Planner). A model whose labels can't be read counts as one, to err
    towards holding back."""
    from ..models.manifest import Output
    from ..scoring.labels import model_labels

    store = mstore.ModelStore(cfg.models.dir)
    out: set[str] = set()
    for name, ver in versions.items():
        try:
            m = store.get_manifest(name, ver)
            if m.output is Output.TEXT:
                continue  # reads or writes text: it has no labels to check
            labels, _ = model_labels(store, m)
        except (KeyError, OSError, ValueError, TypeError, SiftarError):
            out.add(name)
            continue
        if any(indicates_minor(str(n)) for n in labels):
            out.add(name)
    return frozenset(out)


def safety_only_models(
    conn: sqlite3.Connection, cfg: Config, versions: dict[str, str]
) -> dict[str, str]:
    """Models switched on that the mapping doesn't use (``versions`` are those
    it does) but whose labels include any on the minor-safety list. They add no
    tags, yet a flag from one stops an item (scores.safety_flagged), so whatever
    scores items for tagging must let them look too."""
    rest = {
        str(r["name"]): str(r["version"])
        for r in conn.execute("SELECT name, version FROM models WHERE status = 'active'")
        if r["name"] not in versions and not mstore.is_text_model(conn, r["name"], r["version"])
    }
    safety = safety_models(cfg, rest)
    return {n: v for n, v in rest.items() if n in safety}


def detector_models(cfg: Config, versions: dict[str, str]) -> frozenset[str]:
    """Models in the mapping that are detectors (manifest task "detect"). Their
    stored scores are also marked (scores.put), which is what the plan relies
    on when a manifest can't be read."""
    from ..models.manifest import Task

    store = mstore.ModelStore(cfg.models.dir)
    out: set[str] = set()
    for name, ver in versions.items():
        try:
            if store.get_manifest(name, ver).task is Task.DETECT:
                out.add(name)
        except (KeyError, OSError, ValueError, TypeError, SiftarError):
            continue
    return frozenset(out)


def sound_models(cfg: Config, versions: dict[str, str]) -> frozenset[str]:
    """Models in the mapping that hear sound (manifest task "sound"). They score
    videos only, so they never count towards the safety gate of a picture. A
    model whose manifest can't be read is not one (it then counts for every
    item, which errs towards holding back)."""
    from ..models.manifest import Task

    store = mstore.ModelStore(cfg.models.dir)
    out: set[str] = set()
    for name, ver in versions.items():
        try:
            if store.get_manifest(name, ver).task is Task.SOUND:
                out.add(name)
        except (KeyError, OSError, ValueError, TypeError, SiftarError):
            continue
    return frozenset(out)


def seeing_models(cfg: Config, versions: dict[str, str]) -> frozenset[str]:
    """The models that can open the safety gate for learned and detector tags:
    child-safety labels, and neither a detector nor a sound model."""
    return (
        safety_models(cfg, versions) - detector_models(cfg, versions) - sound_models(cfg, versions)
    )


def model_categories(cfg: Config, versions: dict[str, str]) -> dict[str, dict[str, str]]:
    """Label categories from each model's labels file, for [[categories]] rules."""
    from ..scoring.labels import model_labels

    store = mstore.ModelStore(cfg.models.dir)
    out: dict[str, dict[str, str]] = {}
    for name, ver in versions.items():
        try:
            _, cats = model_labels(store, store.get_manifest(name, ver))
        except (KeyError, OSError, ValueError, SiftarError):
            continue
        out[name] = cats
    return out


class Look(enum.Enum):
    """What the safety rules say about showing an item to another model."""

    HELD = "held"
    FLAGGED = "flagged"
    NOT_CLEARED = "not_cleared"
    CLEARED = "cleared"


class _Planner:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        mapping: Mapping,
        versions: dict[str, str],
        categories: MappingT[str, MappingT[str, str]] | None,
        layer: tag_layer.Layer | None = None,
        said: runaway.Said | None = None,
    ) -> None:
        from ..describe.state import key as describe_key
        from ..judge import state as judge_state
        from ..judge.questions import build as build_questions
        from ..learned import LABEL
        from ..learned.store import active

        self.conn = conn
        self.instance = instance
        self.layer = tag_layer.load(conn) if layer is None else layer
        self.leave_out = (runaway.load(conn, instance, self.layer) if said is None else said).out
        self.versions = versions
        self.categories = categories
        self.parent = cfg.siftar.parent_tag
        self.max_per_asset = cfg.rails.max_tags_per_asset
        # Learned tags that are on: one rule each, scored like a one-label model.
        self.learned = active(conn, instance)
        self.all_versions = dict(versions)
        rules = [
            LabelRule(model=a.model, label=LABEL, tag=a.tag, threshold=a.threshold)
            for a in self.learned
        ]
        self.all_versions.update({a.model: a.weights_version for a in self.learned})
        # Second opinions that are on: one rule per question they were asked.
        # A judge is never one of the ordinary models, whatever the mapping says.
        self.judges = judge_state.active(conn)
        self.versions = versions = {k: v for k, v in versions.items() if k not in self.judges}
        if self.judges:
            asked = build_questions(mapping, describe_key(conn))
            rules += [
                LabelRule(model=j, label=q.label, tag=q.tag, threshold=judge_state.THRESHOLD)
                for j in self.judges
                for q in asked
            ]
            self.all_versions.update(self.judges)
        if rules:
            mapping = Mapping(
                families=dict(mapping.families),
                labels=[*mapping.labels, *rules],
                categories=list(mapping.categories),
                min_sources=dict(mapping.min_sources),
                min_share=dict(mapping.min_share),
                questions=dict(mapping.questions),
                judge_alone=dict(mapping.judge_alone),
            )
        # Detectors: their tags are held like learned tags (fail closed).
        self.detectors = detector_models(cfg, versions)
        self._cfg = cfg
        self._sets_read = False
        self.safety: frozenset[str] = frozenset()
        self.sound: frozenset[str] = frozenset()
        if self.learned or self.detectors or self.judges:
            self._read_sets()
        self.mapping = mapping

    def _read_sets(self) -> None:
        if not self._sets_read:
            self.safety = safety_models(self._cfg, self.versions)
            self.sound = sound_models(self._cfg, self.versions)
            self._sets_read = True

    def _is_video(self, asset_id: str) -> bool:
        row = self.conn.execute(
            "SELECT type FROM assets WHERE instance = ? AND asset_id = ?",
            (self.instance, asset_id),
        ).fetchone()
        return row is None or row["type"] != "image"  # unknown: the stricter case

    def _cleared(self, asset_id: str, outs: list[ModelScores]) -> bool:
        """Whether child-safety models have looked at this item: the one rule
        that lets through a learned tag, a detector tag, a second opinion, and
        a picture on its way to a second-opinion model.

        Fails closed: no model with child-safety labels at all means "no"
        everywhere, as does one that hasn't scored this item. (What they said
        is checked first, by scores.safety_flagged.) A detector never counts as that
        model, even one with safety labels, and neither does a learned tag or
        a second opinion. A sound model never does either: it can't see a
        picture. It must have heard a video, and only counts for videos.
        """
        from ..learned import is_learned

        self._read_sets()
        judged = {o.model for o in outs if o.judge} | set(self.judges)
        own = {o.model for o in outs if not is_learned(o.model)} - judged
        checks = self.safety - judged
        boxes = self.detectors | {o.model for o in outs if o.detector}
        need = checks if self._is_video(asset_id) else checks - self.sound
        return bool(checks - boxes - self.sound) and need <= own

    def has_safety_model(self) -> bool:
        """Whether any model that can clear a picture is in use at all."""
        self._read_sets()
        return bool(self.safety - self.detectors - self.sound - set(self.judges))

    def look(self, asset_id: str) -> tuple[Look, list[ModelScores]]:
        """Whether a second-opinion model may see this item, and its scores.
        The same checks, in the same order, as ``plan``."""
        if held(self.conn, self.instance, asset_id):
            return Look.HELD, []
        outs = scores.get(self.conn, self.instance, asset_id, self.all_versions, self.categories)
        if scores.safety_flagged(self.conn, self.instance, asset_id):
            return Look.FLAGGED, outs
        return (Look.CLEARED if self._cleared(asset_id, outs) else Look.NOT_CLEARED), outs

    def plan(self, asset_id: str) -> Plan:
        if held(self.conn, self.instance, asset_id):
            return Plan(frozenset(), safety_skip=True)
        outs = scores.get(self.conn, self.instance, asset_id, self.all_versions, self.categories)
        return self.plan_outputs(asset_id, outs)

    def plan_outputs(self, asset_id: str, outs: list[ModelScores]) -> Plan:
        from ..learned import is_learned

        # The safety check sees every model's output, gated ones too, before anything else.
        if scores.safety_flagged(self.conn, self.instance, asset_id):
            return Plan(frozenset(), safety_skip=True)
        n_learned = n_detector = n_judge = 0
        gated_det = {o.model for o in outs if o.detector or o.model in self.detectors}
        judged = {o.model for o in outs if o.judge or o.model in self.judges}
        gated = gated_det | judged | {o.model for o in outs if is_learned(o.model)}
        if gated and not self._cleared(asset_id, outs):
            n_learned = sum(1 for o in outs if is_learned(o.model))
            n_detector = sum(1 for o in outs if o.model in gated_det)
            n_judge = sum(1 for o in outs if o.model in judged)
            outs = [o for o in outs if o.model not in gated]
        p = plan_tags(
            outs,
            self.mapping,
            parent=self.parent,
            max_per_asset=self.max_per_asset,
            layer=self.layer,
            leave_out=self.leave_out,
        )
        if n_learned or n_detector or n_judge:
            p = replace(p, learned_held=n_learned, detector_held=n_detector, judge_held=n_judge)
        return p

    def now_called(self, paths: Iterable[str]) -> set[str]:
        """Full tag paths as they are written now: a tag merged into another
        counts as that one, so a merge alone is not a shift."""
        return {self.layer.full(p, self.parent) for p in paths}

    def up_to(
        self, cursor: str | None, more: list[str], between: Callable[[], None], page: int = 500
    ) -> Iterator[str]:
        """The items a job covered: those up to ``cursor``, and ``more``."""
        after: str | None = None
        while cursor is not None:
            between()
            ids = scores.page(self.conn, self.instance, self.all_versions, after, page)
            yield from (a for a in ids if a <= cursor)
            if len(ids) < page or ids[-1] >= cursor:
                break
            after = ids[-1]
        yield from more

    def all_assets(self, page: int = 500) -> list[str]:
        out: list[str] = []
        after: str | None = None
        while True:
            ids = scores.page(self.conn, self.instance, self.all_versions, after, page)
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
        if not had or left_alone(planner.conn, planner.instance, aid):
            continue
        before[aid] = planner.now_called(names.get(t, t) for t in had)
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
    scope: Scope | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    path = mapping_path or cfg.tagging.mapping
    if mapping is None:
        try:
            mapping = load_mapping(path)
        except (OSError, ValueError):
            raise SiftarError(ErrorCode.MAPPING) from None
    with tx(conn):
        ensure_row(conn, instance)
    # Read once: what this run writes is exactly what its version stands for.
    layer = tag_layer.load(conn)
    said = runaway.load(conn, instance, layer)
    rules_version = tag_rules_version(conn, path, instance, layer, said)

    mode = JobMode.LIVE if live else JobMode.DRY_RUN
    if job_id is None:
        if live and not recent_dry_run(
            conn, JobKind.TAG, instance, rules_version, cfg.tagging.dry_run_max_age_h
        ):
            if runaway.asks(conn, instance, rules_version):
                raise TagsUnanswered()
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
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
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
    versions = model_versions(conn, mapping)
    if not live:
        _note_models(conn, job_id, versions)
    if categories is None and mapping.categories:
        categories = model_categories(cfg, versions)
    planner = _Planner(conn, cfg, instance, mapping, versions, categories, layer, said)
    writer = TagWriter(
        conn,
        client,
        instance,
        job_id=job_id,
        live=live,
        budget=budget,
        report=runner.report,
        merged=(lambda p: layer.full(p, cfg.siftar.parent_tag)) if layer.merges else None,
        group=_groups(conn, job_id, planner.mapping, cfg.siftar.parent_tag)
        if scope is None
        else None,
    )
    # With learned tags and second opinions counted: they are sources too.
    unreachable = tag_layer.unreachable_agreement(planner.mapping, planner.layer)
    if unreachable:
        # A warning, not a stop: those tags are simply never planned.
        runner.report.add("agreement_settings_unreachable", unreachable)
    if planner.detectors and not (planner.safety - planner.detectors):
        runner.report.add("detectors_need_safety_model")
    stop = (scope.stop if scope is not None else None) or (SameTagStop if live else SameTagNote)(
        cfg.rails.same_tag_ratio, cfg.rails.same_tag_min_assets
    )
    from ..learned import LEARNED_FAMILY

    # Learned tags always count for the runaway-tag stop.
    exempt = set(cfg.rails.same_tag_exempt) - {LEARNED_FAMILY}
    parent = cfg.siftar.parent_tag
    # So does any tag a learned tag was merged into, whatever its family.
    taught = {
        f"{parent}/{into}"
        for old, into in planner.layer.merges.items()
        if family_of(old, parent) == LEARNED_FAMILY
    }
    if live:
        # A dry run notes these too, so the page can list them with their answer.
        stop.ignore = frozenset(f"{parent}/{t}" for t in said.right)

    def observe(p: Plan) -> None:
        stop.observe(t for t in p.tags if t in taught or family_of(t, parent) not in exempt)

    if live:
        row = conn.execute("SELECT rules_version FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row["rules_version"] not in (None, rules_version):
            # Saved from the page after the worker checked this job.
            return job_id, runner.pause(PauseReason.RULES_CHANGED)
        with tx(conn):
            settle.note(conn, instance, layer)

    reason = leave_guard.begin(
        conn, instance, client, runner, whole=scope is None, shown=live and scope is None
    )
    if reason is not None:
        return job_id, runner.pause(reason)

    row = job_row(conn, job_id)
    fresh = row["batch"] == 0 or was_continued(row)
    if live and fresh:
        try:
            runner.guard(lambda: registry.sync(conn, client, instance, parent))
            if (
                scope is None
                and not force_shift
                and _shift(planner, writer) > cfg.rails.shift_ratio
            ):
                raise RailTripped(PauseReason.SHIFT)
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)

    size = cfg.siftar.batch_size
    scoped = sorted(set(scope.ids)) if scope is not None else []
    before: dict[str, set[str]] = {}
    after: dict[str, set[str]] = {}

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        if scope is not None:
            ids = [a for a in scoped if a > (cursor or "")][:size]
        else:
            ids = scores.page(conn, instance, planner.all_versions, cursor, size)
        nxt = ids[-1] if len(ids) == size else None
        return ids, nxt

    def check_shift(asset_id: str, p: Plan) -> None:
        had = writer.written(asset_id)
        if not had or force_shift:
            return
        names = registry.reverse(conn, instance)
        before[asset_id] = planner.now_called(names.get(t, t) for t in had)
        after[asset_id] = set(p.tags)
        existing = sum(len(v) for v in before.values())
        if existing >= SCOPED_SHIFT_MIN_TAGS and shift_ratio(before, after) > cfg.rails.shift_ratio:
            raise RailTripped(PauseReason.SHIFT)

    def work(asset_id: str, batch: int) -> None:
        if scope is not None:
            # A new item: no run has looked through the library since it came.
            leave_guard.look(client, asset_id)
        if left_alone(conn, instance, asset_id):
            runner.report.add("assets_left_alone")
            return
        if scope is not None and scope.prepare is not None:
            scope.prepare(asset_id, runner.report)
        p = planner.plan(asset_id)
        if scope is not None and live:
            check_shift(asset_id, p)
        if p.safety_skip:
            runner.report.add("assets_safety_skipped")
        runner.report.add("tags_dropped_by_limit", p.dropped_by_limit)
        runner.report.add("tags_blocked_safety", p.blocked)
        runner.report.add("learned_held_for_safety", p.learned_held)
        runner.report.add("detector_held_for_safety", p.detector_held)
        runner.report.add("judge_held_for_safety", p.judge_held)
        runner.report.add("tags_short_of_agreement", p.short_of_agreement)
        runner.report.add("tags_only_second_opinion", p.judge_only)
        runner.report.add("tags_short_of_share", p.short_of_share)
        runner.report.add("tags_left_out_by_you", p.left_out)
        observe(p)
        had = writer.written(asset_id) if planner.layer.merges else set()
        if had:
            names = registry.reverse(conn, instance)
            old = {names.get(t, t) for t in had}
            runner.report.add(
                "tags_moved_by_merge",
                sum(1 for t in old if t not in p.tags and planner.now_called([t]) <= p.tags),
            )
        writer.apply(asset_id, p.tags, batch, safety_skip=p.safety_skip)
        if live:
            tag_shares.keep(conn, instance, asset_id, p.shares, parent=parent, job_id=job_id)

    def remaining(cursor: str | None) -> int:
        if scope is not None:
            return sum(1 for a in scoped if a > (cursor or ""))
        return scores.count_after(conn, instance, planner.all_versions, cursor)

    def note_runaway() -> None:
        ids = scoped if scope is not None else None
        runaway.note(conn, job_id, instance, planner, stop, parent, ids)

    if not live and begun(row):
        # The runaway-tag check counts from the first item, whatever came between.
        def recount() -> None:
            for asset_id in planner.up_to(row["cursor"], covered(row) or [], runner.between):
                if not left_alone(conn, instance, asset_id):
                    observe(planner.plan(asset_id))

        ended = runner.prepare(recount)
        if ended is not None:
            return job_id, ended

    result = runner.run(fetch, work, remaining=remaining, finish=None if live else note_runaway)
    if live and result.reason is PauseReason.SAME_TAG:
        note_runaway()
    if (
        live
        and scope is None
        and result.state is JobState.DONE
        and not result.report.counts().get("assets_failed")
    ):
        settle.settle(
            conn,
            instance,
            layer,
            parent,
            lambda a: planner.plan(a).tags,
            lambda a: left_alone(conn, instance, a),
        )
    return job_id, result


def _groups(
    conn: sqlite3.Connection, job_id: int, mapping: Mapping, parent: str
) -> Callable[[str], str | None] | None:
    """How a run counts the tags it adds by group (the first part of a tag's
    path), for the page. A count is called only "group 3": the names are the
    operator's, so they stay in the job's own settings (see ``group_counts``).

    None for a run that added tags before Siftar counted groups: the rest
    alone would look like the whole."""
    from ..learned import LEARNED_FAMILY

    row = conn.execute(
        "SELECT batch, counters, params FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    params = json.loads(row["params"] or "{}")
    names = params.get("groups")
    if not isinstance(names, list):
        # In its first batch a run starts its counts again (see JobRunner).
        if row["batch"] > 0 and json.loads(row["counters"] or "{}").get("tags_added"):
            return None
        names = []
    # The mapping can get a new group while the run is paused. It goes last,
    # so the numbers in use keep their names.
    new = sorted({*mapping.families, LEARNED_FAMILY} - set(names))
    if new:
        params["groups"] = names = [*names, *new]
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET params = ? WHERE id = ?",
                (json.dumps(params, sort_keys=True), job_id),
            )
    keys = {name: f"{GROUP_KEY}{n}" for n, name in enumerate(names)}
    return lambda path: keys.get(family_of(path, parent))


def group_counts(params: MappingT[str, Any], counts: MappingT[str, int]) -> list[list[Any]]:
    """Tags added per group, as [name, count], most first. Empty for a run
    from before these were counted."""
    names = params.get("groups")
    if not isinstance(names, list):
        return []
    found = [[name, counts.get(f"{GROUP_KEY}{n}", 0)] for n, name in enumerate(names)]
    return sorted((g for g in found if g[1]), key=lambda g: (-g[1], g[0]))


def _note_models(conn: sqlite3.Connection, job_id: int, versions: MappingT[str, str]) -> None:
    """Record which model versions a dry run used (see models_version)."""
    row = conn.execute("SELECT params FROM jobs WHERE id = ?", (job_id,)).fetchone()
    params = json.loads(row["params"] or "{}") if row else {}
    params["models"] = models_version(versions)
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET params = ? WHERE id = ?", (json.dumps(params, sort_keys=True), job_id)
        )
