"""Jobs and the runner that fences every asset.

A job walks a source of asset ids in batches. Each asset is processed on its
own: a fault on one asset fails only that asset; a service fault waits on the
circuit breaker and retries the same asset; a missing key or a changed
identity pauses the job; a Siftar fault stops it with its state kept. The
resume cursor is saved after every batch, so a restart repeats at most one
batch, and every write is idempotent, so a repeat changes nothing.
"""

from __future__ import annotations

import datetime as _dt
import enum
import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import safelog
from .db import tx, utcnow
from .failures import FaultClass, classify, next_retry
from .health import CircuitBreaker
from .rails import KillSwitch, PauseReason, RailTripped
from .safelog import Event, Level, Ref, Report


class JobKind(enum.StrEnum):
    INVENTORY = "inventory"
    TAG = "tag"
    REORGANIZE = "reorganize"
    TRANSFER = "transfer"
    UNDO = "undo"
    SCORE = "score"
    MODEL_SWITCH = "model_switch"  # switch a model's version (database only)
    ROUTE = "route"  # sort assets into styles with Immich's CLIP (writes nothing to Immich)
    OCR = "ocr"  # read text in pictures into a Siftar block of the description
    CAPTION = "caption"  # describe pictures overnight into a Siftar block
    SPEECH = "speech"  # write down speech in videos overnight into a Siftar block
    LEARN = "learn"  # learn a tag from examples and score items with it (writes nothing to Immich)


class JobMode(enum.StrEnum):
    DRY_RUN = "dry_run"
    LIVE = "live"


class JobState(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"


class AssetStatus(enum.StrEnum):
    NEW = "new"
    DONE = "done"
    FAILED = "failed"
    PARKED = "parked"


JOB_STARTED = Event("job.started")
JOB_BATCH = Event("job.batch")
JOB_PAUSED = Event("job.paused", Level.WARNING)
JOB_DONE = Event("job.done")
JOB_FAILED = Event("job.failed", Level.ERROR)
JOB_HEARTBEAT = Event("job.heartbeat")
ASSET_FAILED = Event("asset.failed", Level.WARNING)

HEARTBEAT_S = 600.0


def create_job(
    conn: sqlite3.Connection,
    kind: JobKind,
    mode: JobMode,
    *,
    instance: str | None = None,
    caps: dict[str, int | float] | None = None,
    rules_version: str | None = None,
    params: dict[str, str | int] | None = None,
) -> int:
    now = utcnow()
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO jobs(kind, instance, mode, state, rules_version, caps, params,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind.value,
                instance,
                mode.value,
                JobState.PENDING.value,
                rules_version,
                json.dumps(caps or {}),
                json.dumps(params or {}, sort_keys=True),
                now,
                now,
            ),
        )
    return int(cur.lastrowid or 0)


def set_state(
    conn: sqlite3.Connection, job_id: int, state: JobState, reason: PauseReason | None = None
) -> None:
    conn.execute(
        "UPDATE jobs SET state = ?, pause_reason = ?, updated_at = ? WHERE id = ?",
        (state.value, reason.value if reason else None, utcnow(), job_id),
    )


def recent_dry_run(
    conn: sqlite3.Connection, kind: JobKind, instance: str, rules_version: str, max_age_h: float
) -> bool:
    """True if a dry run of ``kind`` with the same rules finished within ``max_age_h``."""
    row = conn.execute(
        "SELECT updated_at FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND state = ?"
        " AND rules_version = ? ORDER BY id DESC LIMIT 1",
        (kind.value, JobMode.DRY_RUN.value, instance, JobState.DONE.value, rules_version),
    ).fetchone()
    if row is None:
        return False
    at = _dt.datetime.fromisoformat(row["updated_at"])
    return _dt.datetime.now(_dt.UTC) - at <= _dt.timedelta(hours=max_age_h)


def job_row(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise KeyError("no such job")
    return row


# fetch(cursor) -> (asset ids, next cursor or None when done)
Fetch = Callable[[str | None], tuple[list[str], str | None]]
# work(asset id, batch number) -> None; raises on failure
Work = Callable[[str, int], None]


@dataclass
class RunnerLimits:
    max_breaker_wait_s: float = 1800.0
    retry_schedule_s: tuple[int, ...] = (300, 1800, 10800)
    # After this many service faults on one asset, ask the probe whether the
    # service is up. If it is, the asset itself is the problem (a v1 lesson:
    # one corrupt file made the ML service return 500 and looked like an outage).
    poison_after: int = 3


@dataclass
class JobResult:
    state: JobState
    reason: PauseReason | None
    report: Report = field(default_factory=lambda: Report(JobKind.INVENTORY))


class JobRunner:
    def __init__(
        self,
        conn: sqlite3.Connection,
        job_id: int,
        *,
        kill: KillSwitch,
        breaker: CircuitBreaker,
        limits: RunnerLimits | None = None,
        before_batch: Callable[[], None] | None = None,
        probe: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.conn = conn
        self.job_id = job_id
        row = job_row(conn, job_id)
        self.kind = JobKind(row["kind"])
        self.instance = row["instance"]
        self.kill = kill
        self.breaker = breaker
        self.limits = limits or RunnerLimits()
        self.before_batch = before_batch
        self.probe = probe
        self._clock = clock
        self._sleep = sleep
        self.report = Report(self.kind)
        self._last_beat = clock()
        self._outage_since: float | None = None

    # -- public -----------------------------------------------------------

    def run(self, fetch: Fetch, work: Work) -> JobResult:
        row = job_row(self.conn, self.job_id)
        cursor: str | None = row["cursor"]
        batch: int = row["batch"]
        set_state(self.conn, self.job_id, JobState.RUNNING)
        safelog.emit(JOB_STARTED, job=self._ref(), kind=self.kind, resume_batch=batch)
        try:
            while True:
                self.kill.check()
                if self.before_batch is not None:
                    self._guard(self.before_batch)
                ids, next_cursor = self._guard(lambda c=cursor: fetch(c))
                batch += 1
                batch_report = Report(self.kind)
                for asset_id in ids:
                    self.kill.check()
                    self._one(asset_id, batch, work, batch_report)
                self.report.merge(batch_report)
                self._checkpoint(next_cursor, batch, batch_report)
                cursor = next_cursor
                if cursor is None:
                    break
        except RailTripped as trip:
            return self._pause(trip.reason)
        except _Stop as stop:
            return self._fail(stop.fault)
        set_state(self.conn, self.job_id, JobState.DONE)
        safelog.emit(JOB_DONE, job=self._ref(), **self._summary())
        return JobResult(JobState.DONE, None, self.report)

    def guard[T](self, fn: Callable[[], T]) -> T:
        """Run a whole-job setup call with the same fault handling as a fetch."""
        return self._guard(fn)

    def pause(self, reason: PauseReason) -> JobResult:
        """Pause the job before it starts (a pre-flight check tripped)."""
        return self._pause(reason)

    # -- internals --------------------------------------------------------

    def _ref(self) -> Ref:
        return Ref(f"job-{self.job_id}")

    def _summary(self) -> dict[str, object]:
        c = self.report.counts()
        return {k.replace(".", "_"): v for k, v in c.items() if k.count(".") == 0}

    def _service_fault(self) -> None:
        """Note a service fault; pause the job if the outage has lasted too long."""
        now = self._clock()
        if self._outage_since is None:
            self._outage_since = now
        elif now - self._outage_since >= self.limits.max_breaker_wait_s:
            raise RailTripped(PauseReason.BREAKER)

    def _wait_for_breaker(self) -> None:
        while not self.breaker.ready():
            if (
                self._outage_since is not None
                and self._clock() - self._outage_since >= self.limits.max_breaker_wait_s
            ):
                raise RailTripped(PauseReason.BREAKER)
            self._sleep(max(1.0, self.breaker.seconds_until_probe()))
            self.kill.check()
            self._beat()

    def _guard[T](self, fn: Callable[[], T]) -> T:
        """Run a whole-job call (fetch, identity check), retrying service faults."""
        while True:
            self._wait_for_breaker()
            try:
                result = fn()
            except RailTripped:
                raise
            except Exception as exc:  # noqa: BLE001
                fault, code = classify(exc, asset_scoped=False)
                if fault is FaultClass.SERVICE:
                    self.report.add(f"service.{code.value}")
                    self._service_fault()
                    continue
                if fault is FaultClass.AUTH:
                    raise RailTripped(PauseReason.WAITING_FOR_KEY) from None
                raise _Stop(exc) from None
            self._outage_since = None
            return result

    def _service_is_up(self) -> bool:
        if self.probe is None:
            return False
        self._wait_for_breaker()
        try:
            self.probe()
        except Exception:  # noqa: BLE001
            return False
        return True

    def _one(self, asset_id: str, batch: int, work: Work, rep: Report) -> None:
        service_faults = 0
        while True:
            self._wait_for_breaker()
            try:
                work(asset_id, batch)
            except RailTripped:
                raise
            except Exception as exc:  # noqa: BLE001
                fault, code = classify(exc, asset_scoped=True)
                if fault is FaultClass.SERVICE:
                    rep.add(f"service.{code.value}")
                    service_faults += 1
                    self._service_fault()
                    if service_faults >= self.limits.poison_after and self._service_is_up():
                        rep.add("assets_poison")
                        self._asset_failed(asset_id, code.value, rep)
                        return
                    continue  # same asset again, once the breaker allows
                if fault is FaultClass.AUTH:
                    raise RailTripped(PauseReason.WAITING_FOR_KEY) from None
                if fault is FaultClass.ASSET:
                    self._asset_failed(asset_id, code.value, rep)
                    return
                raise _Stop(exc) from None
            else:
                self._outage_since = None
                rep.add("assets_ok")
                self._beat()
                return

    def _asset_failed(self, asset_id: str, code: str, rep: Report) -> None:
        if self.instance is None:
            rep.add("assets_failed")
            return
        row = self.conn.execute(
            "SELECT tries FROM assets WHERE instance = ? AND asset_id = ?",
            (self.instance, asset_id),
        ).fetchone()
        tries = (row["tries"] if row else 0) + 1
        when = next_retry(tries, _dt.datetime.now(_dt.UTC), self.limits.retry_schedule_s)
        status = AssetStatus.PARKED if when is None else AssetStatus.FAILED
        with tx(self.conn):
            self.conn.execute(
                "UPDATE assets SET status = ?, tries = ?, next_retry = ?, error_class = ?,"
                " error_code = ? WHERE instance = ? AND asset_id = ?",
                (
                    status.value,
                    tries,
                    when.isoformat(timespec="seconds") if when else None,
                    FaultClass.ASSET.value,
                    code,
                    self.instance,
                    asset_id,
                ),
            )
        rep.add("assets_parked" if status is AssetStatus.PARKED else "assets_failed")
        rep.add(f"error.{code}")
        safelog.emit(ASSET_FAILED, job=self._ref(), asset=_safe_ref(asset_id), tries=tries)

    def _checkpoint(self, cursor: str | None, batch: int, rep: Report) -> None:
        with tx(self.conn):
            self.conn.execute(
                "UPDATE jobs SET cursor = ?, batch = ?, counters = ?, updated_at = ? WHERE id = ?",
                (cursor, batch, json.dumps(self.report.counts()), utcnow(), self.job_id),
            )
        c = rep.counts()
        safelog.emit(
            JOB_BATCH,
            job=self._ref(),
            batch=batch,
            ok=c.get("assets_ok", 0),
            failed=c.get("assets_failed", 0),
            parked=c.get("assets_parked", 0),
            service_retries=sum(v for k, v in c.items() if k.startswith("service.")),
        )

    def _beat(self) -> None:
        now = self._clock()
        if now - self._last_beat >= HEARTBEAT_S:
            self._last_beat = now
            safelog.emit(JOB_HEARTBEAT, job=self._ref(), ok=self.report["assets_ok"])

    def _pause(self, reason: PauseReason) -> JobResult:
        set_state(self.conn, self.job_id, JobState.PAUSED, reason)
        safelog.emit(JOB_PAUSED, job=self._ref(), reason=reason)
        return JobResult(JobState.PAUSED, reason, self.report)

    def _fail(self, exc: BaseException) -> JobResult:
        set_state(self.conn, self.job_id, JobState.FAILED, PauseReason.SIFTAR_FAULT)
        safelog.emit(JOB_FAILED, job=self._ref(), **safelog.exc_fields(exc))
        return JobResult(JobState.FAILED, PauseReason.SIFTAR_FAULT, self.report)


class _Stop(Exception):  # noqa: N818
    def __init__(self, fault: BaseException) -> None:
        self.fault = fault
        super().__init__("stop")


def _safe_ref(asset_id: str) -> Ref | None:
    try:
        return Ref(asset_id)
    except safelog.PrivacyViolation:
        return None
