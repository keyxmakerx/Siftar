"""The second-opinion job: show cleared pictures to a judge, keep its answers.

Order of checks, for every picture:

1. The kill switch, the judge's own switch, the night window (or "All day")
   and whether it is another job's turn.
2. The safety rules every tag goes through (``_Planner.look``): a held or
   flagged picture, or one a child-safety model hasn't scored, is never
   fetched, let alone shown.
3. The judge's own word on minors. Anything but a clear "no" holds the picture
   for good: Siftar's tags and description blocks come off it, and nothing is
   added later. An answer that can't be read is a failure, never a "no".

A dry run asks about a random sample and keeps nothing but counts. A live run
stores the answers as scores, under keyed hashes of the tags; it writes to
Immich only to take Siftar's own tags and blocks off a held picture. The tags
themselves come with the next tag job, with its own dry run.

One picture can take half a minute, so a run takes days. Pictures where the
answer can change a tag go first, a run lets other jobs go first, and a mapping
change asks only the questions that are new.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..captions import window
from ..captions.job import STATUS_KV, jpeg
from ..captions.lease import Lease, Status, drop_lease, read_status, write_lease
from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..describe import state as dstate
from ..describe.blocks import Kind
from ..describe.job import DryRunRequired, SwitchedOff
from ..describe.writer import DescribeWriter
from ..failures import ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import ensure_row, verify
from ..jobs import (
    JobKind,
    JobMode,
    JobResult,
    JobRunner,
    RunnerLimits,
    create_job,
    job_row,
    recent_dry_run,
)
from ..leave import guard as leave_guard
from ..models import store as mstore
from ..models.store import ModelError
from ..rails import KillSwitch, PauseReason, RailTripped, WriteBudget, WriteLimits
from ..scoring.scorer import pick_backend
from ..tagging import safety, scores
from ..tagging.job import Look, _Planner, model_categories, model_versions
from ..tagging.plan import ModelScores
from ..tagging.vocab import Mapping, load_mapping
from ..tagging.writer import TagWriter
from . import questions, selftest, state
from .client import Answer, JudgeError, client_for

BATCH = 5  # a picture takes long: save the place often
SCAN = 1000  # items looked over per batch at most, so a stop is never far off
SAMPLE_SCAN = 5000  # items a dry run looks over to find its sample
LINGER_S = 600.0  # keep the model loaded this long after giving way
DRY_RUN_LEASE_S = 3600.0
HOLD_RATIO = 0.2  # more pictures held than this is a sign of a confused model
HOLD_MIN = 50
BAD_ANSWERS = 5  # unusable answers in a row


def load(cfg: Config) -> Mapping:
    try:
        return load_mapping(cfg.tagging.mapping)
    except (OSError, ValueError):
        raise SiftarError(ErrorCode.MAPPING) from None


def version(conn: sqlite3.Connection, cfg: Config, model: str) -> str:
    """What a dry run and its live run share: the model, the wording, the
    picture size and the questions."""
    v = mstore.active_version(conn, model)
    if v is None:
        raise ModelError(ErrorCode.INVARIANT)
    asked = questions.build(load(cfg), dstate.key(conn))
    body = json.dumps(
        {
            "model": f"{model}@{state.answers_version(v)}",
            "questions": questions.set_id(q.label for q in asked),
            "preview_px": cfg.judge.preview_px,
            "per_request": cfg.judge.tags_per_request,
        },
        sort_keys=True,
    )
    return "judge-" + hashlib.sha256(body.encode()).hexdigest()[:16]


def allowed(conn: sqlite3.Connection, cfg: Config, now: dt.datetime) -> bool:
    """Whether a live run may go on now."""
    c = cfg.captions
    return (
        state.flag(conn, state.ALLDAY_KV) or window.current(now, c.window, c.timezone) is not None
    )


class Judge:
    """One run: which pictures, the model session, and each picture's answer."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        model: str,
        *,
        live: bool,
        judge_client: Any | None = None,
        now: Callable[[], dt.datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        v = mstore.active_version(conn, model)
        if v is None:
            raise ModelError(ErrorCode.INVARIANT)
        self.conn = conn
        self.cfg = cfg
        self.instance = instance
        self.client = client
        self.model = model
        self.live = live
        self.answers = state.answers_version(v)
        self.key = dstate.key(conn)
        self.mapping = mapping = load(cfg)
        self.questions = questions.build(mapping, self.key)
        self.labels = frozenset(q.label for q in self.questions)
        versions = model_versions(conn, mapping)
        cats = model_categories(cfg, versions) if mapping.categories else None
        self.planner = _Planner(conn, cfg, instance, mapping, versions, cats)
        self.sets = state.sets(conn)
        self._lease = Lease(model, v, pick_backend(conn, cfg, model).value, 0.0)
        self._dir = cfg.captions.run_dir
        self._now = now or (lambda: dt.datetime.now(dt.UTC))
        self._sleep = sleep
        self._ask = judge_client or client_for(
            model, self._dir, timeout_s=cfg.judge.request_timeout_s
        )
        self._started: float | None = None  # when this turn began (None: not yet)
        self._renewed = 0.0
        self._bad = 0

    # -- which pictures -----------------------------------------------------------

    def missing(self, asset_id: str) -> tuple[list[questions.Question], dict[str, float]]:
        """The questions this picture hasn't been asked yet, and the stored
        answers to those it has (only for questions still in the mapping)."""
        got = scores.asked(self.conn, self.instance, asset_id, self.model, self.answers)
        if got is None:
            return self.questions, {}
        asked = self.sets.get(got[0], frozenset())
        return (
            [q for q in self.questions if q.label not in asked],
            {k: v for k, v in got[1].items() if k in self.labels and k in asked},
        )

    def matters(self, asset_id: str, outs: list[ModelScores]) -> bool:
        """The answer can change a tag: one waits for another model to agree."""
        return self.planner.plan_outputs(asset_id, outs).short_of_agreement > 0

    def pictures(self, after: str, size: int) -> list[str]:
        rows = self.conn.execute(
            "SELECT a.asset_id FROM assets a WHERE a.instance = ? AND a.type = 'image'"
            " AND a.asset_id > ? AND a.status != 'parked'"
            " AND (a.status != 'failed' OR a.next_retry IS NULL OR a.next_retry <= ?)"
            " ORDER BY a.asset_id LIMIT ?",
            (self.instance, after, utcnow(), size),
        )
        return [r["asset_id"] for r in rows]

    def shuffled(self) -> list[str]:
        """Every picture in an order that has nothing to do with its age or
        album, so a dry run's sample speaks for the whole library."""

        def place(asset_id: str) -> bytes:
            return hmac.new(self.key, b"sample\0" + asset_id.encode(), hashlib.sha256).digest()

        return sorted(self.pictures("", 1_000_000_000), key=place)

    def left(self) -> int:
        """About how many pictures are left, for the progress bar."""
        total, seen = (
            self.conn.execute(sql, args).fetchone()[0]
            for sql, args in (
                (
                    "SELECT COUNT(*) FROM assets WHERE instance = ? AND type = 'image'"
                    " AND status != 'parked'",
                    (self.instance,),
                ),
                (
                    "SELECT COUNT(*) FROM scores WHERE instance = ? AND model = ?"
                    " AND model_version = ?",
                    (self.instance, self.model, self.answers),
                ),
            )
        )
        return max(0, int(total) - int(seen))

    def siftar_was_here(self, asset_id: str, tags: TagWriter) -> bool:
        """A held picture that still carries something of Siftar's (a run was
        cut off between holding it and tidying it)."""
        return tags.touched(asset_id) or any(self._block(asset_id, k) for k in Kind)

    def _block(self, asset_id: str, kind: Kind) -> bool:
        st = dstate.get(self.conn, self.instance, asset_id, kind)
        return st.mac is not None and not st.released

    # -- the model session ---------------------------------------------------------

    def check(self) -> None:
        """Before each picture: raise RailTripped if it may not go on."""
        if not state.is_on(self.conn, self.model):
            raise RailTripped(PauseReason.OPERATOR)
        if not self.live:
            return
        if not allowed(self.conn, self.cfg, self._now()):
            raise RailTripped(PauseReason.NIGHT_WINDOW)

    def give_way(self) -> None:
        """Between batches of a live run: let another job, or the next idle
        check, have the worker."""
        turn = self.cfg.judge.turn_minutes * 60
        now = self._now().timestamp()
        if self._started is not None and now - self._started >= turn:
            raise RailTripped(PauseReason.JUDGE_TURN)
        other = self.conn.execute(
            "SELECT 1 FROM jobs WHERE state = 'pending' AND kind != ? LIMIT 1",
            (JobKind.JUDGE.value,),
        ).fetchone()
        if other is not None:
            raise RailTripped(PauseReason.JUDGE_TURN)

    def _renew(self, extra: float) -> None:
        now = self._now().timestamp()
        if now - self._renewed < 60:
            return
        self._renewed = now
        lease = self._lease
        write_lease(self._dir, Lease(lease.model, lease.version, lease.backend, now + extra))

    def _note(self, st: Status) -> None:
        with tx(self.conn):
            kv_set(self.conn, STATUS_KV, f"{st.state}:{st.backend}:{st.code}")

    def ready(self, runner: JobRunner) -> None:
        """Have the model loaded and checked. Loads it for the first picture only,
        so a run with nothing to do never starts it."""
        c = self.cfg.judge
        stay = c.turn_minutes * 60 + LINGER_S if self.live else DRY_RUN_LEASE_S
        if self._started is not None:
            self._renew(stay)
            return
        if read_status(self._dir) is None:
            # The captioner notes its state as soon as it starts: it isn't there.
            raise RailTripped(PauseReason.CAPTIONER_NOT_READY)
        deadline = time.monotonic() + c.start_timeout_s
        while True:
            self._renew(c.start_timeout_s + stay)
            st = read_status(self._dir)
            if st is not None:
                self._note(st)
                if st.model == self._lease.key and st.state == "ready":
                    break
                if st.model == self._lease.key and st.state == "failed":
                    runner.report.add(f"captioner.{st.code or 'failed'}")
                    raise RailTripped(PauseReason.CAPTIONER_NOT_READY)
            if time.monotonic() >= deadline:
                raise RailTripped(PauseReason.CAPTIONER_NOT_READY)
            runner.check()
            self.check()
            self._sleep(2.0)
        # Once per load of the model: can it do this at all?
        load_id = f"{st.model}:{st.backend}:{st.at}:{state.PROMPT_VERSION}"
        if kv_get(self.conn, state.TESTED_KV) != load_id:
            if not selftest.passed(self._ask.ask):
                raise RailTripped(PauseReason.JUDGE_ANSWERS)
            with tx(self.conn):
                kv_set(self.conn, state.TESTED_KV, load_id)
        self._renewed = 0.0
        self._started = self._now().timestamp()
        self._renew(stay)

    def finish(self, reason: PauseReason | None) -> None:
        if reason is PauseReason.JUDGE_TURN:
            # Coming back soon: keep the model loaded for a while.
            if self._started is not None:
                self._renewed = 0.0
                self._renew(LINGER_S)
        else:
            drop_lease(self._dir)
        close = getattr(self._ask, "close", None)
        if close is not None:
            close()

    # -- one picture ----------------------------------------------------------------

    def ask(self, asset_id: str, todo: list[questions.Question]) -> dict[str, float] | None:
        """The answers to ``todo`` (question label -> score), or None to hold."""
        data = jpeg(self.client.preview(asset_id), self.cfg.judge.preview_px)
        out: dict[str, float] = {}
        n = self.cfg.judge.tags_per_request
        for i in range(0, len(todo), n):
            part = todo[i : i + n]
            try:
                a: Answer = self._ask.ask(data, [q.text for q in part])
            except JudgeError:
                self._bad += 1
                if self._bad >= BAD_ANSWERS:
                    raise RailTripped(PauseReason.JUDGE_ANSWERS) from None
                raise
            self._bad = 0
            if not a.clear:
                return None
            out.update({part[j].label: state.SURE for j in a.sure})
            out.update({part[j].label: state.MAYBE for j in a.maybe})
        return out


def _cursor(raw: str | None) -> tuple[str, str]:
    """``a:<id>``: pictures where a second opinion can change a tag. ``b:<id>``:
    all the others, once those are done."""
    phase, _, after = (raw or "a:").partition(":")
    return ("b" if phase == "b" else "a"), after


def run_judge_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    model: str,
    *,
    live: bool = False,
    job_id: int | None = None,
    confirm: bool = False,
    judge_client: Any | None = None,
    now: Callable[[], dt.datetime] | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    """``confirm``: the operator looked at how many pictures were held and let
    the run go on; the check for a confused model is then off for this job."""
    if not state.is_on(conn, model):
        raise SwitchedOff()
    rules = version(conn, cfg, model)
    with tx(conn):
        ensure_row(conn, instance)
    if job_id is None:
        if live and not recent_dry_run(
            conn, JobKind.JUDGE, instance, rules, cfg.judge.dry_run_max_age_h
        ):
            raise DryRunRequired()
        job_id = create_job(
            conn,
            JobKind.JUDGE,
            JobMode.LIVE if live else JobMode.DRY_RUN,
            instance=instance,
            rules_version=rules,
            caps={"max_writes_per_run": cfg.rails.max_writes_per_run},
            params={"model": model},
        )
    kw: dict[str, Callable] = {}
    if sleep is not None:
        kw["sleep"] = sleep
    j = Judge(
        conn, cfg, instance, client, model, live=live, judge_client=judge_client, now=now, **kw
    )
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
    tags = TagWriter(conn, client, instance, job_id=job_id, live=live, budget=budget, report=rep)
    row = job_row(conn, job_id)
    since = row["created_at"]
    if row["batch"] == 0:
        videos = conn.execute(
            "SELECT COUNT(*) FROM assets WHERE instance = ? AND type = 'video'", (instance,)
        ).fetchone()[0]
        rep.add("videos_skipped", int(videos))  # pictures only
        rep.add("questions_asked", len(j.questions))
        if not j.planner.has_safety_model():
            rep.add("judge_needs_safety_model")
        if not questions.can_change_a_tag(j.mapping, j.planner.layer, j.questions):
            rep.add("judge_changes_nothing")

    reason = leave_guard.begin(conn, instance, client, runner, shown=live)
    if reason is not None:
        j.finish(reason)
        return job_id, runner.pause(reason)

    def wanted(asset_id: str, first: bool, count: bool) -> bool:
        if safety.left_alone(conn, instance, asset_id):
            if count:
                rep.add("assets_left_alone")
            return False
        if safety.held(conn, instance, asset_id):
            return j.siftar_was_here(asset_id, tags)
        if not j.missing(asset_id)[0]:
            return False
        look, outs = j.planner.look(asset_id)
        if look is not Look.CLEARED:
            if count:
                rep.add("assets_safety_skipped" if look is Look.FLAGGED else "pictures_not_cleared")
            return False
        return not first or j.matters(asset_id, outs)

    def sample() -> list[str]:
        out: list[str] = []
        for asset_id in j.shuffled()[:SAMPLE_SCAN]:
            if len(out) >= cfg.judge.dry_run_sample:
                break
            if safety.left_alone(conn, instance, asset_id):
                rep.add("assets_left_alone")
                continue
            look, _ = j.planner.look(asset_id)
            if look is Look.CLEARED:
                out.append(asset_id)
            elif look is not Look.HELD:
                rep.add("assets_safety_skipped" if look is Look.FLAGGED else "pictures_not_cleared")
        return out

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        if not j.questions:
            return [], None
        if not live:
            return sample(), None
        j.give_way()
        phase, after = _cursor(cursor)
        seen = j.pictures(after, SCAN)
        ids: list[str] = []
        for asset_id in seen:
            after = asset_id
            if wanted(asset_id, phase == "a", phase == "b"):
                ids.append(asset_id)
                if len(ids) >= BATCH:
                    return ids, f"{phase}:{after}"
        if len(seen) == SCAN:
            return ids, f"{phase}:{after}"
        return ids, ("b:" if phase == "a" else None)

    def tidy(asset_id: str, batch: int) -> None:
        """Take Siftar's own tags and blocks off a held picture, and what AI
        apps put on it."""
        if tags.touched(asset_id):
            tags.apply(asset_id, [], batch, safety_skip=True)
        for kind in Kind:
            if j._block(asset_id, kind):
                w = DescribeWriter(
                    conn,
                    client,
                    instance,
                    kind,
                    job_id=job_id,
                    live=live,
                    budget=budget,
                    report=rep,
                    model=model,
                )
                w.apply(asset_id, client.description(asset_id), "", batch)

    def hold(asset_id: str, batch: int) -> None:
        rep.add("pictures_held")
        if live:
            with tx(conn):
                safety.hold(conn, instance, asset_id, "judge")
            tidy(asset_id, batch)

    def compare(asset_id: str, said: dict[str, float]) -> None:
        """What the answers change in the tag plan, as counts."""
        cut = len(j.planner.parent) + 1
        _, outs = j.planner.look(asset_id)
        others = [o for o in outs if o.model != model]
        without = j.planner.plan_outputs(asset_id, others)
        both = j.planner.plan_outputs(asset_id, [*others, ModelScores(model, said, judge=True)])
        planned = {t[cut:] for t in without.tags}
        written = j.planner.layer.tag  # merged tags count under the name they are written as
        asked = {written(q.tag) for q in j.questions}
        sure = {written(q.tag) for q in j.questions if said.get(q.label, 0.0) >= state.THRESHOLD}
        rep.add("tags_both_say", len(sure & planned))
        rep.add("tags_not_confirmed", len((planned & asked) - sure))
        rep.add("tags_reaching_agreement", len(both.tags - without.tags))
        rep.add("tags_only_second_opinion", both.judge_only)

    def brake() -> None:
        """Stop if the model holds far more pictures than it should: a hold
        can't be taken back. Counted from the database, over the whole job (a
        run is many turns)."""
        if not live or confirm:
            return
        held = conn.execute(
            "SELECT COUNT(*) FROM safety_holds WHERE instance = ? AND source = 'judge' AND at >= ?",
            (instance, since),
        ).fetchone()[0]
        if not held:
            return
        judged = conn.execute(
            "SELECT COUNT(*) FROM scores WHERE instance = ? AND model = ? AND model_version = ?"
            " AND created_at >= ?",
            (instance, model, j.answers, since),
        ).fetchone()[0]
        total = judged + held
        if total >= HOLD_MIN and held > HOLD_RATIO * total:
            raise RailTripped(PauseReason.JUDGE_HOLDS)

    def work(asset_id: str, batch: int) -> None:
        j.check()
        brake()
        leave_guard.look(client, asset_id)  # before the model sees it
        if safety.left_alone(conn, instance, asset_id):
            rep.add("assets_left_alone")
            return
        look, _ = j.planner.look(asset_id)
        if look is Look.HELD:
            if live:
                tidy(asset_id, batch)
            return
        if look is not Look.CLEARED:
            rep.add("assets_safety_skipped" if look is Look.FLAGGED else "pictures_not_cleared")
            return
        todo, kept = j.missing(asset_id) if live else (j.questions, {})
        if not todo:
            return
        j.ready(runner)
        said = j.ask(asset_id, todo)
        if said is None:
            hold(asset_id, batch)
            return
        rep.add("pictures_judged")
        rep.add("tags_sure", sum(1 for v in said.values() if v >= state.THRESHOLD))
        rep.add("tags_maybe", sum(1 for v in said.values() if v < state.THRESHOLD))
        said = {**kept, **said}
        compare(asset_id, said)
        if not live:
            return
        with tx(conn):
            sid = state.remember_set(conn, j.labels)
            scores.put(conn, instance, asset_id, model, j.answers, said, asked=sid)
        j.sets.setdefault(sid, j.labels)

    result: JobResult | None = None
    try:
        result = runner.run(fetch, work, remaining=lambda _: j.left() if live else None)
        return job_id, result
    finally:
        j.finish(result.reason if result is not None else None)
