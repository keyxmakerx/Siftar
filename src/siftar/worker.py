"""The worker: runs jobs that the control API (or the CLI) queued.

The API never runs a job itself. It writes a ``pending`` row; the worker
claims it, runs it with the same code the CLI uses, and the job row holds
the outcome. A live tag or rules job whose mapping or rules file changed
since its dry run is not run: it pauses with ``rules_changed``. So does a
batch of tag new uploads whose model versions changed since it was queued.
When idle, the worker also tends model updates and tag new uploads; between
jobs it runs learned tags' example checks.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import safelog, steps
from .config import Config
from .db import connect, kv_get, kv_set, tx, utcnow
from .failures import SiftarError
from .immich.client import ImmichClient
from .instances import make_client
from .jobs import JobKind, JobMode, JobState, set_state
from .keyring import Keyring
from .rails import PauseReason, RailTripped
from .safelog import Event, Level, Ref
from .secrets import SecretMissing

WORKER_CLAIMED = Event("worker.claimed")
AI_FAILED = Event("ai.failed", Level.ERROR)
WORKER_FAILED = Event("worker.failed", Level.ERROR)

ClientFactory = Callable[[Config, str], ImmichClient]
DESCRIBE_KINDS = (JobKind.OCR, JobKind.CAPTION, JobKind.SPEECH)


def _default_client(cfg: Config, instance: str) -> ImmichClient:
    return make_client(cfg, cfg.instance(instance))


# The job the worker is running, so a worker that was stopped part way
# (a restart, an upgrade) can put it back in the queue when it starts again.
CLAIMED_KV = "worker.claimed"
# How often in a row the worker came back to the same job at the same batch.
# A job that takes the worker down each time is paused, not tried for ever.
RECOVERED_KV = "worker.recovered"
RECOVER_TRIES = 3
WORKER_RESUMED = Event("worker.resumed")


def claim(conn: sqlite3.Connection) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM jobs WHERE state = ? ORDER BY id LIMIT 1", (JobState.PENDING.value,)
    ).fetchone()
    if row is None:
        return None
    with tx(conn):
        cur = conn.execute(
            "UPDATE jobs SET state = ? WHERE id = ? AND state = ?",
            (JobState.RUNNING.value, row["id"], JobState.PENDING.value),
        )
        if cur.rowcount == 1:
            kv_set(conn, CLAIMED_KV, str(int(row["id"])))
    return row if cur.rowcount == 1 else None


def recover(conn: sqlite3.Connection) -> int | None:
    """At start: a job the worker was running when it stopped goes back in the
    queue. It carries on from its last saved batch (writes are idempotent).
    After RECOVER_TRIES starts without finishing a batch it is paused instead.
    Jobs run from the command line are never touched."""
    raw = kv_get(conn, CLAIMED_KV)
    if raw is None or not raw.isdigit():
        return None
    job_id = int(raw)
    row = conn.execute("SELECT state, batch FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None or row["state"] != JobState.RUNNING.value:
        with tx(conn):
            kv_set(conn, CLAIMED_KV, None)
        return None
    here = f"{job_id}:{row['batch']}:"
    last = kv_get(conn, RECOVERED_KV) or ""
    tries = int(last.removeprefix(here)) + 1 if last.startswith(here) else 1
    with tx(conn):
        if tries > RECOVER_TRIES:
            set_state(conn, job_id, JobState.PAUSED, PauseReason.SIFTAR_FAULT)
            kv_set(conn, RECOVERED_KV, None)
        else:
            set_state(conn, job_id, JobState.PENDING)
            kv_set(conn, RECOVERED_KV, f"{here}{tries}")
        kv_set(conn, CLAIMED_KV, None)
    safelog.emit(WORKER_RESUMED, job=Ref(f"job-{job_id}"), tries=tries)
    return job_id


def run_one(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    client_factory: ClientFactory = _default_client,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> int | None:
    """Run the oldest pending job. Returns its id, or None if nothing was waiting."""
    row = claim(conn)
    if row is None:
        return None
    try:
        job_id = _run_claimed(conn, cfg, row, client_factory, sleep, clock)
        # Part of "Tag your library"? Then the next step's job, if it is done.
        steps.go_on(conn, cfg, job_id)
        return job_id
    finally:
        # Still "running" means it was cut off: leave the note for recover().
        with tx(conn):
            conn.execute(
                "DELETE FROM kv WHERE key = ? AND NOT EXISTS"
                " (SELECT 1 FROM jobs WHERE id = ? AND state = ?)",
                (CLAIMED_KV, int(row["id"]), JobState.RUNNING.value),
            )


def _run_claimed(
    conn: sqlite3.Connection,
    cfg: Config,
    row: sqlite3.Row,
    client_factory: ClientFactory,
    sleep,  # noqa: ANN001
    clock,  # noqa: ANN001
) -> int:
    # Servers added on the web page since the worker started count too.
    from .server_settings import effective

    cfg = effective(cfg, conn)
    job_id = int(row["id"])
    kind = JobKind(row["kind"])
    live = row["mode"] == JobMode.LIVE.value
    params = json.loads(row["params"] or "{}")
    instance = row["instance"]
    kw = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
    safelog.emit(WORKER_CLAIMED, job=Ref(f"job-{job_id}"), kind=kind)
    try:
        auto = live and kind is JobKind.TAG and bool(params.get("auto"))
        if kind in DESCRIBE_KINDS and _describe_stale(conn, cfg, row, live):
            set_state(conn, job_id, JobState.PAUSED, PauseReason.RULES_CHANGED)
            return job_id
        if kind is JobKind.JUDGE and _judge_stale(conn, cfg, row, str(params["model"]), live):
            set_state(conn, job_id, JobState.PAUSED, PauseReason.RULES_CHANGED)
            return job_id
        if live and kind in (JobKind.TAG, JobKind.REORGANIZE) and _changed(conn, cfg, kind, row):
            set_state(conn, job_id, JobState.PAUSED, PauseReason.RULES_CHANGED)
            return job_id
        if auto:
            from .autotag import batch_stale

            if batch_stale(conn, cfg, row):
                set_state(conn, job_id, JobState.PAUSED, PauseReason.RULES_CHANGED)
                return job_id
        if kind is JobKind.TAG_MAP:
            # Reads the database only: needs no key and no Immich.
            from .tagging.tagmap import run_count_job

            run_count_job(conn, cfg, instance, job_id=job_id, **kw)
            return job_id
        try:
            client_cm = client_factory(cfg, instance)
        except SecretMissing:
            # No key (yet): the job waits for one instead of failing.
            set_state(conn, job_id, JobState.PAUSED, PauseReason.WAITING_FOR_KEY)
            return job_id
        with client_cm as client:
            if auto:
                from .autotag import run_batch

                run_batch(
                    conn,
                    cfg,
                    instance,
                    client,
                    job_id,
                    confirm=bool(params.get("confirm")),
                    **kw,
                )
            elif kind is JobKind.INVENTORY:
                from .inventory import run_inventory

                run_inventory(conn, cfg, instance, client, job_id=job_id, **kw)
            elif kind is JobKind.TAG:
                from .tagging.job import run_tag_job

                run_tag_job(
                    conn,
                    cfg,
                    instance,
                    client,
                    live=live,
                    job_id=job_id,
                    force_shift=bool(params.get("confirm")),
                    **kw,
                )
            elif kind is JobKind.REORGANIZE:
                from .rules.job import run_rules_job

                run_rules_job(
                    conn,
                    cfg,
                    instance,
                    client,
                    live=live,
                    job_id=job_id,
                    confirm_large=bool(params.get("confirm")),
                    confirm_trash=bool(params.get("confirm_trash")),
                    **kw,
                )
            elif kind is JobKind.SCORE:
                from .scoring.job import run_score_job

                run_score_job(
                    conn, cfg, instance, client, str(params["model"]), job_id=job_id, **kw
                )
            elif kind is JobKind.ROUTE:
                from .routing.job import run_route_job

                run_route_job(conn, cfg, instance, client, job_id=job_id, **kw)
            elif kind is JobKind.LEARN:
                from .learned.job import run_learn_job

                run_learn_job(conn, cfg, instance, client, job_id, **kw)
            elif kind is JobKind.CHECK:
                from .check.job import run_check_job

                run_check_job(conn, cfg, instance, client, job_id, **kw)
            elif kind is JobKind.AI_CHANGE:
                from .ai.changes import run_change_job

                run_change_job(conn, cfg, instance, client, live=live, job_id=job_id, **kw)
            elif kind is JobKind.OCR:
                from .ocr.job import run_ocr_job

                run_ocr_job(conn, cfg, instance, client, live=live, job_id=job_id, **kw)
            elif kind is JobKind.SPEECH:
                from .speech.job import run_speech_job

                run_speech_job(conn, cfg, instance, client, live=live, job_id=job_id, **kw)
            elif kind is JobKind.CAPTION:
                from .captions.job import run_caption_job

                run_caption_job(conn, cfg, instance, client, live=live, job_id=job_id, **kw)
            elif kind is JobKind.JUDGE:
                from .judge.job import run_judge_job

                run_judge_job(
                    conn,
                    cfg,
                    instance,
                    client,
                    str(params["model"]),
                    live=live,
                    job_id=job_id,
                    confirm=bool(params.get("confirm")),
                    **kw,
                )
            elif kind is JobKind.TRANSFER:
                from .transfer import TransferSpec, run_transfer_job

                spec = TransferSpec.from_job(instance, params)
                with client_factory(cfg, spec.source) as source:
                    run_transfer_job(
                        conn, cfg, spec, source, client, live=live, job_id=job_id, **kw
                    )
            elif kind is JobKind.UNDO:
                from .undo import run_undo

                target = int(params["target"])
                with contextlib.ExitStack() as stack:
                    others = {
                        name: stack.enter_context(client_factory(cfg, name))
                        for name in _moved_from(conn, target)
                    }
                    run_undo(
                        conn,
                        cfg,
                        instance,
                        client,
                        target,
                        live=live,
                        job_id=job_id,
                        others=others,
                        **kw,
                    )
            else:
                raise SiftarError()
    except (SiftarError, KeyError, ValueError, OSError) as exc:
        set_state(conn, job_id, JobState.FAILED, PauseReason.SIFTAR_FAULT)
        safelog.emit(WORKER_FAILED, job=Ref(f"job-{job_id}"), **safelog.exc_fields(exc))
    return job_id


def _describe_stale(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row, live: bool) -> bool:
    """A text or captions job waits if its kind was switched off, or (live) the
    model in use or the settings changed since its dry run."""
    from .describe.blocks import Kind
    from .describe.job import is_on
    from .models.store import ModelError

    kind = JobKind(row["kind"])
    if kind is JobKind.CAPTION:
        from .captions.job import version
    elif kind is JobKind.SPEECH:
        from .speech.job import version
    else:
        from .ocr.job import version
    if not is_on(conn, Kind(kind.value)):
        return True
    if not live:
        return False
    try:
        return version(conn, cfg) != row["rules_version"]
    except ModelError:
        return True


def _judge_stale(
    conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row, model: str, live: bool
) -> bool:
    """A second-opinion job waits if its model was switched off, or (live) the
    model, the tags or the settings changed since its dry run."""
    from .judge.job import version
    from .judge.state import is_on

    if not is_on(conn, model):
        return True
    if not live:
        return False
    try:
        return version(conn, cfg, model) != row["rules_version"]
    except SiftarError:
        return True


def _moved_from(conn: sqlite3.Connection, job_id: int) -> list[str]:
    """Instances a job moved originals off (they need a client to restore them)."""
    rows = conn.execute(
        "SELECT DISTINCT instance FROM ledger WHERE job_id = ? AND action = 'asset.retire'",
        (job_id,),
    )
    return sorted(r["instance"] for r in rows)


def _changed(conn: sqlite3.Connection, cfg: Config, kind: JobKind, row: sqlite3.Row) -> bool:
    if kind is JobKind.TAG:
        from .tagging.job import tag_rules_version

        path = cfg.tagging.mapping
        if not path.exists():
            return True
        return tag_rules_version(conn, path, row["instance"]) != row["rules_version"]
    from .rules.job import run_version

    path = cfg.rules.file
    return not path.exists() or run_version(conn, path) != row["rules_version"]


def tend_models(conn: sqlite3.Connection, cfg: Config) -> None:
    """Record, test and compare new model versions the fetcher brought in."""
    from .models.switch import TEND_FAILED, tend

    try:
        tend(conn, cfg)
    except (SiftarError, KeyError, ValueError, OSError) as exc:
        safelog.emit(TEND_FAILED, **safelog.exc_fields(exc))


def tend_tag_map(conn: sqlite3.Connection, cfg: Config) -> None:
    """Keep the Tag map page's list of tags and labels current."""
    from .tagging.tagmap import tend

    tend(conn, cfg)


def tend_servers(
    conn: sqlite3.Connection, cfg: Config, keyring: Keyring, *, ping: bool = False
) -> None:
    """Publish the keyring's public half, run queued server tests, and (now and
    then) check each server can be reached, for the page's health dot."""
    from .server_settings import ping_all, run_checks

    try:
        if keyring.publish(conn):
            run_checks(conn, cfg, keyring=keyring)
        if ping:
            ping_all(conn, cfg, keyring=keyring)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(WORKER_FAILED, **safelog.exc_fields(exc))


def tend_autotag(
    conn: sqlite3.Connection, cfg: Config, *, client_factory: ClientFactory = _default_client
) -> None:
    """Tag new uploads: check switched-on servers that are due, queue batches."""
    from .autotag import AUTOTAG_FAILED, tend

    try:
        tend(conn, cfg, client_factory)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(AUTOTAG_FAILED, **safelog.exc_fields(exc))


# The worker says it is alive every ALIVE_S seconds, from a thread of its own
# so a long job can't hide it. The web page reads it to tell "busy" or
# "idle" from "not running". A time only.
ALIVE_KV = "worker.alive"
ALIVE_S = 15.0


def note_alive(conn: sqlite3.Connection) -> None:
    with tx(conn):
        kv_set(conn, ALIVE_KV, json.dumps({"at": utcnow()}))


def _keep_alive(path: Path, stop: threading.Event) -> None:
    conn = connect(path)
    try:
        while True:
            try:
                note_alive(conn)
            except sqlite3.Error as exc:
                safelog.emit(WORKER_FAILED, **safelog.exc_fields(exc))
            if stop.wait(ALIVE_S):
                return
    finally:
        conn.close()


def start_alive(path: Path) -> threading.Event:
    """Start the alive note in the background. Set the returned event to stop it."""
    stop = threading.Event()
    threading.Thread(target=_keep_alive, args=(path, stop), name="alive", daemon=True).start()
    return stop


DISK_KV = "disk.usage"


def record_disk(conn: sqlite3.Connection, cfg: Config) -> dict[str, int]:
    """Note how full the data and models folders are, in whole percent, for
    the web service's notifications (it can't see the models folder)."""
    import shutil

    out: dict[str, int] = {}
    for name, path in (("data", cfg.siftar.data_dir), ("models", cfg.models.dir)):
        try:
            du = shutil.disk_usage(path)
        except OSError:
            continue
        if du.total > 0:
            out[name] = int(du.used * 100 // du.total)
    with tx(conn):
        kv_set(conn, DISK_KV, json.dumps({**out, "at": utcnow()}, sort_keys=True))
    return out


def tend_disk(conn: sqlite3.Connection, cfg: Config) -> None:
    try:
        record_disk(conn, cfg)
    except (OSError, sqlite3.Error) as exc:
        safelog.emit(WORKER_FAILED, **safelog.exc_fields(exc))


def tend_captions(conn: sqlite3.Connection, cfg: Config) -> None:
    """Captions: note the captioner's state for the page, and in the night
    window pick up paused runs (and, with "every night" on, start new ones)."""
    from .captions.nightly import CAPTIONS_FAILED, tend

    try:
        tend(conn, cfg)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(CAPTIONS_FAILED, **safelog.exc_fields(exc))


def tend_speech(conn: sqlite3.Connection, cfg: Config) -> None:
    """Speech: in the night window, pick up paused runs (and with "every night"
    on, start new ones)."""
    from .captions.nightly import CAPTIONS_FAILED
    from .speech.job import tend

    try:
        tend(conn, cfg)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(CAPTIONS_FAILED, **safelog.exc_fields(exc))


def tend_judge(conn: sqlite3.Connection, cfg: Config) -> None:
    """Second opinions: go on with a run that gave way, or start one. Last, so
    everything else that waits for an idle worker comes first."""
    from .judge.nightly import JUDGE_FAILED, tend

    try:
        tend(conn, cfg)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(JUDGE_FAILED, **safelog.exc_fields(exc))


def tend_learned(
    conn: sqlite3.Connection, cfg: Config, *, client_factory: ClientFactory = _default_client
) -> None:
    """Learned tags: find the examples the operator named (the Check button)."""
    from .learned.job import LEARNED_CHECK_FAILED, run_checks
    from .server_settings import effective

    try:
        run_checks(conn, effective(cfg, conn), client_factory)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(LEARNED_CHECK_FAILED, **safelog.exc_fields(exc))


def tend_leave(
    conn: sqlite3.Connection, cfg: Config, *, client_factory: ClientFactory = _default_client
) -> None:
    """The leave-alone list: read it from Immich when it changed."""
    from .leave.guard import LIST_FAILED, tend
    from .server_settings import effective

    try:
        tend(conn, effective(cfg, conn), client_factory)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(LIST_FAILED, **safelog.exc_fields(exc))


def tend_check(conn: sqlite3.Connection, cfg: Config) -> None:
    """Accuracy check: delete pictures nobody needs any more, close rounds
    whose job ended badly."""
    from .check.store import tidy

    try:
        tidy(conn, cfg, between_jobs=True)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(WORKER_FAILED, **safelog.exc_fields(exc))


def tend_ai(
    conn: sqlite3.Connection, cfg: Config, *, client_factory: ClientFactory = _default_client
) -> None:
    """AI access: count items per tag, and read the operator's own tag and
    album names, when an AI app that may see them asked."""
    from .ai import own
    from .ai.counts import tend
    from .server_settings import effective

    try:
        own.tend(conn, effective(cfg, conn), client_factory)
        tend(conn, effective(cfg, conn), client_factory)
    except (SiftarError, RailTripped, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(AI_FAILED, **safelog.exc_fields(exc))


def loop(
    conn: sqlite3.Connection, cfg: Config, *, poll_s: float = 5.0, tend_every_s: float = 60.0
) -> None:
    last_tend = last_ping = -tend_every_s
    keyring = Keyring.for_config(cfg)
    start_alive(cfg.db_path)
    recover(conn)
    while True:
        due = time.monotonic() - last_ping >= tend_every_s
        if due:
            last_ping = time.monotonic()
            tend_disk(conn, cfg)
        tend_servers(conn, cfg, keyring, ping=due)
        tend_leave(conn, cfg)
        tend_learned(conn, cfg)
        tend_check(conn, cfg)
        tend_ai(conn, cfg)
        if run_one(conn, cfg) is None:
            if time.monotonic() - last_tend >= tend_every_s:
                last_tend = time.monotonic()
                tend_models(conn, cfg)
                tend_tag_map(conn, cfg)
                steps.tend(conn, cfg)
            tend_autotag(conn, cfg)
            tend_captions(conn, cfg)
            tend_speech(conn, cfg)
            tend_judge(conn, cfg)
            time.sleep(poll_s)
