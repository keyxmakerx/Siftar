"""Jobs and the runner that fences every asset.

A job walks a source of asset ids in batches. Each asset is processed on its
own: a fault on one asset fails only that asset; a service fault waits on the
circuit breaker and retries the same asset; a missing key or a changed
identity pauses the job; a Siftar fault stops it with its state kept. The
resume cursor is saved after every batch, so a restart repeats at most one
batch, and every write is idempotent, so a repeat changes nothing. A job
stopped from the page also keeps the ids it covered in the batch it was in, so
continuing it repeats nothing (see carry_on.py for when it may go on).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import enum
import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from . import effort, safelog
from .db import kv_get, kv_set, tx, utcnow
from .failures import FaultClass, classify, next_retry
from .health import CircuitBreaker
from .leave import store as leave_store
from .leave.store import LeftAlone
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
    MODEL_DELETE = "model_delete"  # delete a model's files (see models/delete.py)
    ROUTE = "route"  # sort assets into styles with Immich's CLIP (writes nothing to Immich)
    OCR = "ocr"  # read text in pictures into a Siftar block of the description
    CAPTION = "caption"  # describe pictures overnight into a Siftar block
    SPEECH = "speech"  # write down speech in videos overnight into a Siftar block
    JUDGE = "judge"  # ask a large picture model which tags fit (see judge/)
    TAG_MAP = "tag_map"  # count the items per tag for the Tag map page (reads the database only)
    LEARN = "learn"  # learn a tag from examples and score items with it (writes nothing to Immich)
    FIX = "fix"  # tags the operator corrected on the Photos page (see photos/fix.py)
    AI_CHANGE = "ai_change"  # a change an AI app asked for (see ai/changes.py)
    CHECK = "check"  # fetch a sample of pictures for the accuracy check (writes nothing to Immich)
    PILES = "piles"  # find look-alike photos without tags (writes nothing to Immich)
    DUP_VIDEOS = "dup_videos"  # find duplicate videos (writes nothing to Immich)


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
JOB_STOPPED = Event("job.stopped")
ASSET_FAILED = Event("asset.failed", Level.WARNING)

HEARTBEAT_S = 600.0
# How often a running job writes its progress for the page (items looked at
# so far, and when). The counts themselves are saved once a batch.
PROGRESS_S = 2.0

# Jobs where a model works on each item: these rest between items when the
# operator lowered the server load (see effort.py). A batch of tag new
# uploads counts too, because it scores its own items.
MODEL_KINDS = frozenset(
    {
        JobKind.SCORE,
        JobKind.ROUTE,
        JobKind.LEARN,
        JobKind.PILES,
        JobKind.DUP_VIDEOS,
        JobKind.OCR,
        JobKind.CAPTION,
        JobKind.SPEECH,
        JobKind.JUDGE,
    }
)
# A rest is slept in steps this long, so Stop, Pause and a new setting are
# noticed during it.
REST_STEP_S = 1.0

# In a job's saved progress: ids it covered in a batch it didn't finish.
COVERED = "covered"

# A LIMIT big enough for "all of them", for counting what a job has left.
ALL = 1_000_000_000

# Remaining(cursor) -> how many items the job still has to look at from
# ``cursor``, for the page's progress bar (None: not known).
Remaining = Callable[[str | None], int | None]


# Jobs whose finished dry run can be written for real.
WRITABLE = frozenset(
    {
        JobKind.TAG,
        JobKind.REORGANIZE,
        JobKind.TRANSFER,
        JobKind.OCR,
        JobKind.CAPTION,
        JobKind.SPEECH,
        JobKind.JUDGE,
        JobKind.FIX,
    }
)


def _stop_key(job_id: int) -> str:
    return f"jobs.stop.{int(job_id)}"


def ask_stop(conn: sqlite3.Connection, job_id: int) -> None:
    """Ask a running job to stop after the item it is on. Call inside a transaction."""
    kv_set(conn, _stop_key(job_id), "1")


def stop_asked(conn: sqlite3.Connection, job_id: int) -> bool:
    return kv_get(conn, _stop_key(job_id)) == "1"


def covered(row: sqlite3.Row) -> list[str] | None:
    """The items a job looked at after its last saved batch, noted when it was
    stopped. None if there is no such note: it wasn't stopped, or a version of
    Siftar stopped it that kept none."""
    try:
        ids = json.loads(row["progress"] or "{}").get(COVERED)
    except (ValueError, AttributeError):
        return None
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return None
    return ids


def begun(row: sqlite3.Row) -> bool:
    """Whether a job looked at any items yet, so that going on adds to them."""
    return row["batch"] > 0 or bool(covered(row))


def stop_now(conn: sqlite3.Connection, row: sqlite3.Row, *, keep: bool) -> None:
    """End a job no worker is running. ``keep``: it may be continued later.
    Call inside a transaction."""
    progress = json.loads(row["progress"] or "{}")
    if keep:
        progress[COVERED] = covered(row) or []
    else:
        progress.pop(COVERED, None)
    conn.execute(
        "UPDATE jobs SET state = ?, pause_reason = ?, progress = ?, updated_at = ? WHERE id = ?",
        (
            JobState.FAILED.value,
            PauseReason.OPERATOR.value,
            json.dumps(progress, sort_keys=True) if progress else None,
            utcnow(),
            row["id"],
        ),
    )
    kv_set(conn, _stop_key(row["id"]), None)


def can_dismiss(row: sqlite3.Row) -> bool:
    """Whether this is a finished dry run that waits for the operator."""
    return (
        row["state"] == JobState.DONE.value
        and row["mode"] == JobMode.DRY_RUN.value
        and JobKind(row["kind"]) in WRITABLE | {JobKind.UNDO}
    )


def dismiss(conn: sqlite3.Connection, job_id: int, on: bool) -> None:
    """Put a finished dry run aside, or take it back. ``updated_at`` stays: it
    says how old the dry run is. Call inside a transaction."""
    conn.execute(
        "UPDATE jobs SET dismissed_at = ? WHERE id = ?", (utcnow() if on else None, job_id)
    )


def create_job(
    conn: sqlite3.Connection,
    kind: JobKind,
    mode: JobMode,
    *,
    instance: str | None = None,
    caps: dict[str, int | float] | None = None,
    rules_version: str | None = None,
    params: dict[str, str | int] | None = None,
    from_job: int | None = None,
    check: Callable[[], None] | None = None,
) -> int:
    """Queue a job. ``from_job``: for a live job, the dry run it was written from.
    ``check``: called in the same transaction; it raises to call the job off."""
    now = utcnow()
    with tx(conn):
        if check is not None:
            check()
        cur = conn.execute(
            "INSERT INTO jobs(kind, instance, mode, state, rules_version, caps, params,"
            " from_job, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind.value,
                instance,
                mode.value,
                JobState.PENDING.value,
                rules_version,
                json.dumps(caps or {}),
                json.dumps(params or {}, sort_keys=True),
                from_job,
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
    conn: sqlite3.Connection,
    kind: JobKind,
    instance: str,
    rules_version: str,
    max_age_h: float,
    *,
    also: tuple[str, ...] = (),
) -> bool:
    """True if a dry run of ``kind`` with the same rules finished within ``max_age_h``,
    nothing came off the leave-alone list since, and the operator answered what it
    asked (tagging/runaway.py). One the operator dismissed counts as never run,
    except that a question it asks still holds until it is answered or a newer dry
    run is done. ``also``: other servers whose list counts (a transfer reads one
    server and writes to another)."""
    from .tagging import runaway

    row = conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND mode = ? AND instance = ? AND state = ?"
        " AND rules_version = ? AND dismissed_at IS NULL ORDER BY id DESC LIMIT 1",
        (kind.value, JobMode.DRY_RUN.value, instance, JobState.DONE.value, rules_version),
    ).fetchone()
    if row is None:
        return False
    if kind is JobKind.TAG and runaway.asks(conn, instance, rules_version):
        return False
    if any(leave_store.loosened_since(conn, i, row["updated_at"]) for i in (instance, *also)):
        return False  # it didn't show what happens to items let go since
    if runaway.unanswered(conn, row):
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
    # Items set aside like that one after another, with none that worked in
    # between: then it is more than a few bad files (say, Immich's storage is
    # gone while Immich itself answers), so pause before the whole library fails.
    poison_run: int = 25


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
        self._rests = self.kind in MODEL_KINDS or (
            self.kind is JobKind.TAG and bool(json.loads(row["params"] or "{}").get("auto"))
        )
        self._effort: effort.Effort | None = None
        self._waited = 0.0  # time spent waiting for a service, which is no work
        self.kill = kill
        self.breaker = breaker
        self.limits = limits or RunnerLimits()
        self.before_batch = before_batch
        self.probe = probe
        self._clock = clock
        self._sleep = sleep
        self.report = Report(self.kind)
        # Items of the batch it was stopped in that need no second look.
        self._covered = frozenset(covered(row) or ())
        self._before: dict[str, int] | None = None
        if begun(row):
            # Resuming (Continue, or a restart): the saved counts cover the
            # items already done, and this run adds to them.
            self.report.merge(_saved(self.kind, row["counters"]))
            self._before = self.report.counts()
        self._batch_ids: list[str] = []
        self._dry = row["mode"] == JobMode.DRY_RUN.value
        self._clean: dict[str, int] | None = None
        self._last_beat = clock()
        self._last_progress = clock()
        self._outage_since: float | None = None
        self._poison_run = 0  # items set aside since the last one that worked
        self._batch_report: Report | None = None
        self._progress: dict[str, object] = {}

    # -- public -----------------------------------------------------------

    def run(
        self,
        fetch: Fetch,
        work: Work,
        *,
        remaining: Remaining | None = None,
        finish: Callable[[], None] | None = None,
    ) -> JobResult:
        """Walk ``fetch`` to the end. ``remaining`` (optional) says how many
        items are left from a cursor, so the page can show how far along it is.
        ``finish`` (optional) saves what the job found, just before it counts as
        done. It only touches Siftar's own database."""
        try:
            return self._run(fetch, work, remaining, finish)
        finally:
            # A stop asked for applies to this run only.
            if stop_asked(self.conn, self.job_id):
                with tx(self.conn):
                    kv_set(self.conn, _stop_key(self.job_id), None)

    def _run(
        self,
        fetch: Fetch,
        work: Work,
        remaining: Remaining | None,
        finish: Callable[[], None] | None,
    ) -> JobResult:
        row = job_row(self.conn, self.job_id)
        cursor: str | None = row["cursor"]
        batch: int = row["batch"]
        set_state(self.conn, self.job_id, JobState.RUNNING)
        if self._before is not None:
            # What a job counts while it gets ready was counted the first time too.
            was, now = self._before, self.report.counts()
            self.report.set_counts(
                {k: max(was.get(k, 0), n - was.get(k, 0)) for k, n in now.items()}
            )
        self._start_progress(cursor, remaining)
        safelog.emit(JOB_STARTED, job=self._ref(), kind=self.kind, resume_batch=batch)
        try:
            while True:
                self.kill.check()
                if self.before_batch is not None:
                    self._guard(self.before_batch)
                had = self.report.counts()
                ids, next_cursor = self._guard(lambda c=cursor: fetch(c))
                if self._covered:
                    # The batch it was stopped in, again: only the rest of it.
                    self.report.set_counts(had)
                    ids = self._skip_covered(ids)
                batch += 1
                batch_report = Report(self.kind)
                self._batch_report = batch_report
                self._batch_ids = []
                self._clean = self._merged().counts()
                for asset_id in ids:
                    self.kill.check()
                    self._check_stop()
                    with self._turn():
                        began, self._waited = self._clock(), 0.0
                        self._one(asset_id, batch, work, batch_report)
                        self._batch_ids.append(asset_id)
                        self._clean = self._merged().counts()
                        if self._poison_run >= self.limits.poison_run:
                            raise RailTripped(PauseReason.UNREADABLE_ITEMS)
                        if asset_id != ids[-1] or next_cursor is not None:
                            self._rest(self._clock() - began - self._waited)
                self._batch_report = None
                self.report.merge(batch_report)
                self._checkpoint(next_cursor, batch, batch_report)
                cursor = next_cursor
                if cursor is None:
                    break
        except RailTripped as trip:
            if trip.reason is PauseReason.UNREADABLE_ITEMS:
                # Continue goes on after those items, not with them again.
                self._keep_place()
            return self._pause(trip.reason)
        except _Stop as stop:
            return self._fail(stop.fault)
        except _StopAsked:
            return self._stopped()
        if finish is not None:
            finish()
        set_state(self.conn, self.job_id, JobState.DONE)
        safelog.emit(JOB_DONE, job=self._ref(), **self._summary())
        return JobResult(JobState.DONE, None, self.report)

    def guard[T](self, fn: Callable[[], T]) -> T:
        """Run a whole-job setup call with the same fault handling as a fetch."""
        return self._guard(fn)

    def prepare(self, fn: Callable[[], None]) -> JobResult | None:
        """Setup that takes a while, with the same fault handling. ``fn`` calls
        ``between`` now and then, so that it can be stopped. Returns how the job
        ended, or None if it can go on."""
        try:
            self.check()
            self._guard(fn)
        except RailTripped as trip:
            return self._pause(trip.reason)
        except _Stop as stop:
            return self._fail(stop.fault)
        except _StopAsked:
            result = self._stopped()
            with tx(self.conn):
                kv_set(self.conn, _stop_key(self.job_id), None)
            return result
        return None

    def between(self) -> None:
        """Between two steps of ``prepare``: stop here if asked to."""
        self.check()
        self._beat()

    @contextlib.contextmanager
    def paced(self) -> Iterator[Callable[[], None]]:
        """For long work of the whole job, done in blocks. Yields a function to
        call between two blocks: it stops there if asked to, and rests as after
        an item (see effort.py)."""
        with contextlib.ExitStack() as turn:
            turn.enter_context(self._turn())
            began = self._clock()

            def between() -> None:
                nonlocal began
                self.between()
                self._rest(self._clock() - began)
                turn.close()  # another model may work now
                turn.enter_context(self._turn())
                began = self._clock()

            yield between

    def pause(self, reason: PauseReason) -> JobResult:
        """Pause the job before it starts (a pre-flight check tripped)."""
        return self._pause(reason)

    def check(self) -> None:
        """For work on one item that takes minutes: stop here if asked to."""
        self.kill.check()
        self._check_stop()

    def items_saved(self) -> int:
        """Items looked at up to the saved cursor, for a job with a limit."""
        return _items(self.report) - len(self._covered)

    # -- internals --------------------------------------------------------

    def _skip_covered(self, ids: list[str]) -> list[str]:
        rest = [i for i in ids if i not in self._covered]
        total = self._progress.get("total")
        if isinstance(total, int):
            # They were counted as done and as left.
            self._progress["total"] = total - (len(ids) - len(rest))
            self._write_progress()
        return rest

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
            self._tick(waiting=True)
            asleep = self._clock()
            self._sleep(max(1.0, self.breaker.seconds_until_probe()))
            self._waited += self._clock() - asleep
            self.kill.check()
            self._check_stop()
            self._beat()

    @contextlib.contextmanager
    def _turn(self) -> Iterator[None]:
        """Below full speed, one model works or rests at a time (see effort.py).
        Otherwise one model would work through another one's rest."""
        held = False
        while self._rests and effort.level(self.conn) is not effort.Effort.FULL:
            held = effort.TURN.acquire(blocking=False)
            if held:
                break
            self._sleep(REST_STEP_S)
            self.kill.check()
            self._check_stop()
            self._beat()
            self._tick()
        try:
            yield
        finally:
            if held:
                effort.TURN.release()

    def _rest(self, worked_s: float) -> None:
        """Leave the server alone for a while after an item, as set on the page."""
        if not self._rests:
            return
        began = self._clock()
        while True:
            level = effort.level(self.conn)
            if self._effort is not None and level is not self._effort:
                self._new_pace()
            self._effort = level
            left = effort.rest_s(level, worked_s) - (self._clock() - began)
            if left <= 0:
                return
            self._sleep(min(REST_STEP_S, left))
            self.kill.check()
            self._check_stop()
            self._beat()
            self._tick()

    def _guard[T](self, fn: Callable[[], T]) -> T:
        """Run a whole-job call (fetch, identity check), retrying service faults."""
        while True:
            self._wait_for_breaker()
            try:
                result = fn()
            except (RailTripped, _StopAsked):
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
            except (RailTripped, _StopAsked):
                raise
            except LeftAlone as left:
                # Found on the leave-alone list, or a minor on it, just before
                # the write. Kept, so the next plan knows it too.
                if left.asset_id is not None:
                    with tx(self.conn):
                        leave_store.note(self.conn, left.instance, left.asset_id, left.why)
                rep.add("assets_left_alone")
                rep.add("assets_ok")
                self._tick()
                return
            except Exception as exc:  # noqa: BLE001
                fault, code = classify(exc, asset_scoped=True)
                if fault is FaultClass.SERVICE:
                    rep.add(f"service.{code.value}")
                    service_faults += 1
                    self._service_fault()
                    if service_faults >= self.limits.poison_after and self._service_is_up():
                        # The time it took was this item's, not an outage's.
                        self._outage_since = None
                        self._poison_run += 1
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
                self._poison_run = 0
                rep.add("assets_ok")
                self._beat()
                self._tick()
                return

    def _asset_failed(self, asset_id: str, code: str, rep: Report) -> None:
        if self.instance is None:
            rep.add("assets_failed")
            return
        with tx(self.conn):
            row = self.conn.execute(
                "SELECT status, tries, next_retry FROM assets WHERE instance = ? AND asset_id = ?",
                (self.instance, asset_id),
            ).fetchone()
            tries = (row["tries"] if row else 0) + 1
            when = next_retry(tries, _dt.datetime.now(_dt.UTC), self.limits.retry_schedule_s)
            status = AssetStatus.PARKED if when is None else AssetStatus.FAILED
            if (
                self.kind is JobKind.SCORE
                and row is not None
                and row["status"] == AssetStatus.FAILED.value
                and (row["next_retry"] or "") > utcnow()
            ):
                # Another model, working at the same time, failed on it just
                # now. That is one try, not two: it keeps its retry time.
                tries, status = row["tries"], AssetStatus.FAILED
            else:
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
        self._tick()

    # -- progress, for the page -------------------------------------------

    def _done(self) -> int:
        """Items looked at so far, the batch under way included."""
        n = _items(self.report)
        if self._batch_report is not None:
            n += _items(self._batch_report)
        return n

    def _start_progress(self, cursor: str | None, remaining: Remaining | None) -> None:
        done = _items(self.report)
        left: int | None = None
        if remaining is not None:
            try:
                left = remaining(cursor)
            except Exception:  # noqa: BLE001 - a progress bar never stops a job
                left = None
        now = utcnow()
        self._progress = {
            "done": done,
            "total": None if left is None else done + max(0, int(left)),
            "since": now,  # when this run started (Continue starts a new one)
            "since_done": done,
            "at": now,
        }
        if self._covered:
            # Kept until the batch is finished, in case this run is cut off.
            self._progress[COVERED] = sorted(self._covered)
        self._write_progress()

    def _new_pace(self) -> None:
        """The speed changed: measure the time left from here on."""
        if self._progress:
            self._progress["since"] = utcnow()
            self._progress["since_done"] = self._done()

    def _tick(self, *, waiting: bool = False) -> None:
        """Note progress every few seconds, so the page can show it's moving."""
        now = self._clock()
        same = bool(self._progress.get("waiting")) == waiting
        if not self._progress or (same and now - self._last_progress < PROGRESS_S):
            return
        self._last_progress = now
        self._progress["done"] = self._done()
        self._progress["at"] = utcnow()
        if waiting:
            self._progress["waiting"] = "service"
        else:
            self._progress.pop("waiting", None)
        self._write_progress()

    def _write_progress(self, *, in_tx: bool = False) -> None:
        if not self._progress:
            return
        total = self._progress.get("total")
        if isinstance(total, int) and total < self._done():
            self._progress["total"] = None  # more than expected: say "so far" instead
        sql = "UPDATE jobs SET progress = ? WHERE id = ?"
        args = (json.dumps(self._progress, sort_keys=True), self.job_id)
        if in_tx:
            self.conn.execute(sql, args)
        else:
            with tx(self.conn):
                self.conn.execute(sql, args)

    def _checkpoint(self, cursor: str | None, batch: int, rep: Report) -> None:
        self._covered = frozenset()
        self._batch_ids = []
        if self._progress:
            self._progress.pop(COVERED, None)
            self._progress["done"] = self._done()
            self._progress["at"] = utcnow()
            self._progress.pop("waiting", None)
            self._last_progress = self._clock()
        with tx(self.conn):
            self.conn.execute(
                "UPDATE jobs SET cursor = ?, batch = ?, counters = ?, updated_at = ? WHERE id = ?",
                (cursor, batch, json.dumps(self.report.counts()), utcnow(), self.job_id),
            )
            self._write_progress(in_tx=True)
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

    def _check_stop(self) -> None:
        if stop_asked(self.conn, self.job_id):
            raise _StopAsked()

    def _stopped(self) -> JobResult:
        """Stopped from the page while running: kept as it is, like a stop when paused.
        What it wrote so far stays in the ledger, so History can undo it. The
        ids covered since the last saved batch are kept, so it can go on."""
        counts = self._merged().counts()
        if self._dry and self._clean is not None:
            # An item it was in the middle of comes again, and counts then. (In a
            # real run, what it wrote for that item isn't written again.)
            counts = self._clean
        with tx(self.conn):
            self.conn.execute(
                "UPDATE jobs SET state = ?, pause_reason = ?, counters = ?, updated_at = ?"
                " WHERE id = ?",
                (
                    JobState.FAILED.value,
                    PauseReason.OPERATOR.value,
                    json.dumps(counts),
                    utcnow(),
                    self.job_id,
                ),
            )
            kv_set(self.conn, _stop_key(self.job_id), None)
            if self._progress:
                self._progress["done"] = self._done()
                self._progress["at"] = utcnow()
                self._progress[COVERED] = sorted(self._covered.union(self._batch_ids))
                self._write_progress(in_tx=True)
        safelog.emit(JOB_STOPPED, job=self._ref(), **self._summary())
        return JobResult(JobState.FAILED, PauseReason.OPERATOR, self.report)

    def _keep_place(self) -> None:
        """Save what was covered since the last saved batch, as a stop does."""
        with tx(self.conn):
            self.conn.execute(
                "UPDATE jobs SET counters = ? WHERE id = ?",
                (json.dumps(self._merged().counts()), self.job_id),
            )
            self._progress["done"] = self._done()
            self._progress["at"] = utcnow()
            self._progress[COVERED] = sorted(self._covered.union(self._batch_ids))
            self._write_progress(in_tx=True)

    def _merged(self) -> Report:
        rep = Report(self.kind)
        rep.merge(self.report)
        if self._batch_report is not None:
            rep.merge(self._batch_report)
        return rep

    def _pause(self, reason: PauseReason) -> JobResult:
        set_state(self.conn, self.job_id, JobState.PAUSED, reason)
        safelog.emit(JOB_PAUSED, job=self._ref(), reason=reason)
        return JobResult(JobState.PAUSED, reason, self.report)

    def _fail(self, exc: BaseException) -> JobResult:
        set_state(self.conn, self.job_id, JobState.FAILED, PauseReason.SIFTAR_FAULT)
        safelog.emit(JOB_FAILED, job=self._ref(), **safelog.exc_fields(exc))
        return JobResult(JobState.FAILED, PauseReason.SIFTAR_FAULT, self.report)


class _StopAsked(Exception):  # noqa: N818
    """The page asked this job to stop."""


class _Stop(Exception):  # noqa: N818
    def __init__(self, fault: BaseException) -> None:
        self.fault = fault
        super().__init__("stop")


def _items(rep: Report) -> int:
    """Items a report has looked at: each ends ok, failed or parked."""
    return rep["assets_ok"] + rep["assets_failed"] + rep["assets_parked"]


def _saved(kind: JobKind, counters: str | None) -> Report:
    rep = Report(kind)
    try:
        saved = json.loads(counters or "{}")
    except ValueError:
        return rep
    if isinstance(saved, dict):
        for k, v in saved.items():
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                with contextlib.suppress(safelog.PrivacyViolation):
                    rep.add(k, v)
    return rep


def _safe_ref(asset_id: str) -> Ref | None:
    try:
        return Ref(asset_id)
    except safelog.PrivacyViolation:
        return None
