"""May a job that was stopped go on from where it was?

Stopping a job keeps its place: the last saved batch, and the ids it covered
after that (see ``jobs.COVERED``). Continuing is only right if the rest would
be worked out the same way as the part that is done, so everything a job of
that kind goes by is compared first: the settings, never the version of
Siftar, so an update in between is fine. ``refusal`` answers for the web page.
The worker asks ``outdated`` too, when it starts a job that already did a
part, because a job can wait in the queue for hours.

Left out: jobs that are short or keep their results in memory until the end
(find photos, tag map), an undo (a new one only does what is left), and jobs
another part of Siftar takes further by itself (batches for new uploads,
learned tags, accuracy checks, changes AI apps ask for). Of the two jobs for
piles only the search keeps its place.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from typing import Any

from .config import Config
from .db import utcnow
from .failures import SiftarError
from .jobs import JobKind, JobMode, JobState, begun, covered, recent_dry_run
from .leave import store as leave_store
from .models import store as mstore
from .rails import PauseReason

KINDS = frozenset(
    {
        JobKind.SCORE,
        JobKind.ROUTE,
        JobKind.TAG,
        JobKind.REORGANIZE,
        JobKind.TRANSFER,
        JobKind.OCR,
        JobKind.CAPTION,
        JobKind.SPEECH,
        JobKind.JUDGE,
        JobKind.PILES,
        JobKind.DUP_VIDEOS,
    }
)
# These pick the items nobody has looked at yet, so they start from the top:
# that also finds what a switched model or a new upload left behind.
FROM_THE_TOP = frozenset({JobKind.SCORE, JobKind.ROUTE})
# Pauses that say nothing about what the job would do. A job stopped while it
# waited for any other reason, a safety check above all, can't be continued.
HARMLESS = frozenset(
    {
        PauseReason.KILL_SWITCH,
        PauseReason.RUN_CAP,
        PauseReason.BREAKER,
        PauseReason.UNREADABLE_ITEMS,
        PauseReason.WAITING_FOR_KEY,
        PauseReason.TARGET_SPACE,
        PauseReason.NIGHT_WINDOW,
        PauseReason.CAPTIONER_NOT_READY,
        PauseReason.JUDGE_TURN,
        PauseReason.LEAVE_ALONE,
        PauseReason.WHISPER_MISSING,
    }
)
# In a job's params: it was stopped and continued, so its checks run again.
CONTINUED = "continued"
# Params that say how a job went, not what it is about.
_ABOUT_THE_RUN = frozenset({"confirm", "confirm_trash", CONTINUED})


def _params(row: sqlite3.Row) -> dict[str, Any]:
    out = json.loads(row["params"] or "{}")
    return out if isinstance(out, dict) else {}


def was_continued(row: sqlite3.Row) -> bool:
    return bool(_params(row).get(CONTINUED))


def _continuable(row: sqlite3.Row) -> bool:
    p = _params(row)
    # Filling a round for the marking screen is short, and its round is over.
    return JobKind(row["kind"]) in KINDS and not p.get("auto") and "round" not in p


def keeps_place(row: sqlite3.Row) -> bool:
    """Whether a job of this kind can be continued if it is stopped now."""
    if not _continuable(row):
        return False
    return row["pause_reason"] is None or PauseReason(row["pause_reason"]) in HARMLESS


def stopped(row: sqlite3.Row) -> bool:
    return (
        row["state"] == JobState.FAILED.value and row["pause_reason"] == PauseReason.OPERATOR.value
    )


def refusal(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> str | None:
    """Why this stopped job can't go on, as a code for the page. None: it can."""
    if not stopped(row):
        return "not_paused"
    if not _continuable(row) or covered(row) is None:
        return "stopped_no_place"
    if _replaced(conn, row):
        return "stopped_replaced"
    live = row["mode"] == JobMode.LIVE.value
    if live and _undone(conn, row):
        return "stopped_undone"
    if live and _dismissed(conn, row):
        return "stopped_dismissed"
    if outdated(conn, cfg, row):
        return "stopped_changed"
    if live:
        if _dry_run_counts(conn, cfg, row):
            return None
        from .tagging import runaway

        if row["kind"] == JobKind.TAG.value and runaway.asks(
            conn, row["instance"], str(row["rules_version"])
        ):
            return "tags_unanswered"  # a yes was taken back since
        return "stopped_too_old"
    ago = _dt.datetime.now(_dt.UTC) - _dt.datetime.fromisoformat(row["updated_at"])
    return "stopped_too_old" if ago > _dt.timedelta(hours=_max_age_h(cfg, row)) else None


def go_on(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """Queue a stopped job again. Call inside a transaction, after ``refusal``."""
    params = _params(row)
    # A limit the operator let it pass once is asked about again.
    params.pop("confirm", None)
    params[CONTINUED] = 1
    top = JobKind(row["kind"]) in FROM_THE_TOP
    conn.execute(
        "UPDATE jobs SET state = ?, pause_reason = NULL, params = ?, cursor = ?, updated_at = ?"
        " WHERE id = ?",
        (
            JobState.PENDING.value,
            json.dumps(params, sort_keys=True),
            None if top else row["cursor"],
            utcnow(),
            row["id"],
        ),
    )


def outdated(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> bool:
    """Whether something this kind of job goes by changed since it did its
    first part. Only what the job uses counts."""
    try:
        return _outdated(conn, cfg, row)
    except (SiftarError, KeyError, ValueError, OSError):
        return True  # it can't be read, so it can't be compared


def may_start(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> bool:
    """For the worker: whether a job that did a part already may do the rest."""
    again = was_continued(row)
    if not begun(row) and not again:
        return True
    live = row["mode"] == JobMode.LIVE.value
    if live and not again:
        return True  # paused or cut off, never stopped: the worker's own checks
    if not _continuable(row):
        return True
    return not outdated(conn, cfg, row) and (not live or _dry_run_counts(conn, cfg, row))


def _outdated(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> bool:
    from . import worker

    kind = JobKind(row["kind"])
    live = row["mode"] == JobMode.LIVE.value
    if kind is JobKind.ROUTE:
        return False
    if kind is JobKind.SCORE:
        return mstore.active_version(conn, str(_params(row).get("model"))) is None
    if kind is JobKind.PILES:
        from .learned import piles

        now = piles.basis(conn, cfg, str(row["instance"]), int(_params(row)["most"]))
        return now != row["rules_version"]
    if kind is JobKind.DUP_VIDEOS:
        from .dupvideo import store as dups

        return dups.basis(conn, cfg, str(row["instance"])) != row["rules_version"]
    if kind in worker.DESCRIBE_KINDS and worker.describe_stale(conn, cfg, row, True):
        return True
    if kind is JobKind.JUDGE and worker.judge_stale(
        conn, cfg, row, str(_params(row)["model"]), True
    ):
        return True
    if kind in (JobKind.TAG, JobKind.REORGANIZE) and worker.changed(conn, cfg, kind, row):
        return True
    if live:
        return False
    # A dry run left out what was on the leave-alone list when it looked.
    servers = {str(row["instance"]), str(_params(row).get("source") or row["instance"])}
    if any(leave_store.loosened_since(conn, s, row["created_at"]) for s in servers):
        return True
    return begun(row) and _overtaken(conn, cfg, kind, row)


def _overtaken(conn: sqlite3.Connection, cfg: Config, kind: JobKind, row: sqlite3.Row) -> bool:
    """Whether the first part of a tag or rules dry run was worked out from
    scores or tags that other jobs have changed since."""
    if kind not in (JobKind.TAG, JobKind.REORGANIZE):
        return False
    if kind is JobKind.TAG:
        from .tagging.job import model_versions, models_version
        from .tagging.vocab import load_mapping

        now = models_version(model_versions(conn, load_mapping(cfg.tagging.mapping)))
        if _params(row).get("models") != now:
            return True
    since = json.loads(row["progress"] or "{}").get("at") or row["created_at"]
    for r in conn.execute(
        "SELECT kind, mode, params, counters FROM jobs WHERE instance = ? AND id != ?"
        " AND updated_at > ? AND kind IN (?, ?, ?, ?)",
        (
            row["instance"],
            row["id"],
            since,
            JobKind.SCORE.value,
            JobKind.TAG.value,
            JobKind.REORGANIZE.value,
            JobKind.UNDO.value,
        ),
    ):
        if r["kind"] == JobKind.SCORE.value:
            if kind is JobKind.TAG and json.loads(r["counters"] or "{}").get("assets_scored"):
                return True
        elif r["mode"] == JobMode.LIVE.value and not _params(r).get("auto"):
            return True
    return False


def _about(row: sqlite3.Row) -> Any:
    """What tells two jobs of a kind apart: another model, or another transfer."""
    p = _params(row)
    if row["kind"] == JobKind.TRANSFER.value:
        return {k: v for k, v in p.items() if k not in _ABOUT_THE_RUN}
    if row["kind"] in (JobKind.SCORE.value, JobKind.JUDGE.value):
        return p.get("model")
    if row["kind"] in (JobKind.PILES.value, JobKind.DUP_VIDEOS.value):
        return p.get("step")
    return None


def _replaced(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """A newer job of the same kind about the same thing took its place, or
    "Tag your library" was started again."""
    steps = bool(_params(row).get("steps"))
    for r in conn.execute(
        "SELECT kind, params FROM jobs WHERE instance = ? AND mode = ? AND id > ?"
        " AND kind IN (?, ?)",
        (row["instance"], row["mode"], row["id"], row["kind"], JobKind.INVENTORY.value),
    ):
        p = _params(r)
        if r["kind"] == JobKind.INVENTORY.value:
            if steps and p.get("steps"):
                return True
        elif not p.get("auto") and _about(r) == _about(row):
            return True
    if row["from_job"] is None:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM jobs WHERE from_job = ? AND id > ? LIMIT 1",
            (row["from_job"], row["id"]),
        ).fetchone()
        is not None
    )


def _dismissed(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """The operator put aside the dry run this real run was written from."""
    return (
        conn.execute(
            "SELECT 1 FROM jobs WHERE id = ? AND dismissed_at IS NOT NULL", (row["from_job"],)
        ).fetchone()
        is not None
    )


def _undone(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """An undo of this job ran, or is about to."""
    some = conn.execute(
        "SELECT 1 FROM ledger WHERE job_id = ? AND undone_by IS NOT NULL LIMIT 1", (row["id"],)
    ).fetchone()
    if some is not None:
        return True
    return any(
        _params(r).get("target") == row["id"]
        for r in conn.execute(
            "SELECT params FROM jobs WHERE kind = ? AND mode = ? AND id > ?"
            " AND state IN ('pending', 'running', 'paused')",
            (JobKind.UNDO.value, JobMode.LIVE.value, row["id"]),
        )
    )


def _max_age_h(cfg: Config, row: sqlite3.Row) -> float:
    kind = JobKind(row["kind"])
    of = {
        JobKind.OCR: cfg.ocr,
        JobKind.CAPTION: cfg.captions,
        JobKind.SPEECH: cfg.speech,
        JobKind.JUDGE: cfg.judge,
        JobKind.TRANSFER: cfg.transfer,
    }.get(kind, cfg.tagging)
    return float(of.dry_run_max_age_h)


def _dry_run_counts(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row) -> bool:
    """The check a new real run has to pass: a finished, recent dry run of the same."""
    if row["rules_version"] is None:
        return False
    source = _params(row).get("source")
    return recent_dry_run(
        conn,
        JobKind(row["kind"]),
        row["instance"],
        row["rules_version"],
        _max_age_h(cfg, row),
        also=(str(source),) if source else (),
    )
