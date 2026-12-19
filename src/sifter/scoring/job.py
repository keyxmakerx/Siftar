"""The score job: fetch each photo's preview, score it, store the scores.

It writes nothing to Immich. Videos are scored from a few frames (see
video.py). Assets already scored by the active model version are skipped,
so the job can stop and resume at any point. Assets that failed wait for
their retry time; parked assets are left out.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from ..config import Config
from ..db import tx, utcnow
from ..failures import ErrorCode
from ..immich.client import ImmichClient
from ..instances import ensure_row, verify
from ..jobs import JobKind, JobMode, JobResult, JobRunner, RunnerLimits, create_job
from ..models import store as mstore
from ..models.store import ModelError, ModelStore
from ..rails import KillSwitch
from ..tagging import scores
from . import video
from .imaging import decode
from .scorer import Scorer, pick_backend


def _todo(
    conn: sqlite3.Connection,
    instance: str,
    model: str,
    version: str,
    after: str,
    size: int,
    videos: bool,
) -> list[tuple[str, str]]:
    types = "('image', 'video')" if videos else "('image')"
    rows = conn.execute(
        "SELECT a.asset_id, a.type FROM assets a WHERE a.instance = ?"  # noqa: S608
        f" AND a.type IN {types} AND a.asset_id > ? AND a.status != 'parked'"
        " AND (a.status != 'failed' OR a.next_retry IS NULL OR a.next_retry <= ?)"
        " AND NOT EXISTS (SELECT 1 FROM scores s WHERE s.instance = a.instance"
        "   AND s.asset_id = a.asset_id AND s.model = ? AND s.model_version = ?)"
        " ORDER BY a.asset_id LIMIT ?",
        (instance, after, utcnow(), model, version, size),
    )
    return [(r["asset_id"], r["type"]) for r in rows]


def run_score_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    model: str,
    *,
    job_id: int | None = None,
    scorer_factory: Callable[..., Scorer] = Scorer,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    version = mstore.active_version(conn, model)
    if version is None:
        raise ModelError(ErrorCode.INVARIANT)
    store = ModelStore(cfg.models.dir)
    m = store.get_manifest(model, version)
    scorer = scorer_factory(
        store, m, backend=pick_backend(conn, cfg, model), threads=cfg.accel.cpu_threads
    )
    with tx(conn):
        ensure_row(conn, instance)
    if job_id is None:
        job_id = create_job(conn, JobKind.SCORE, JobMode.DRY_RUN, instance=instance)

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
    if scorer.info.fell_back:
        runner.report.add("backend_fell_back")
    size = cfg.sifter.batch_size
    kinds: dict[str, str] = {}
    frame_px = min(1024, max(256, scorer.spec.size * 2))
    has_ffmpeg = video.ffmpeg_paths() is not None

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        rows = _todo(conn, instance, model, version, cursor or "", size, cfg.video.enabled)
        kinds.clear()
        kinds.update(rows)
        ids = [r[0] for r in rows]
        return ids, (ids[-1] if len(ids) == size else None)

    def from_preview(asset_id: str) -> dict[str, float]:
        img = decode(client.preview(asset_id), target=frame_px)
        return scorer.score(img)

    def work(asset_id: str, batch: int) -> None:
        if kinds.get(asset_id) == "video" and has_ffmpeg:
            sc, n = video.score_video(
                lambda dest, mx: client.video_to(asset_id, dest, max_bytes=mx),
                scorer.score,
                cfg.video,
                size=frame_px,
                timeout=cfg.timeouts.video_extract_s,
            )
            runner.report.add("videos_scored")
            runner.report.add("video_frames", n)
        elif kinds.get(asset_id) == "video":
            # No ffmpeg in this image: use Immich's own preview frame.
            sc = from_preview(asset_id)
            runner.report.add("videos_preview_only")
        else:
            sc = from_preview(asset_id)
        with tx(conn):
            scores.put(conn, instance, asset_id, model, version, sc)
        runner.report.add("assets_scored")
        runner.report.add("scores_stored", len(sc))

    return job_id, runner.run(fetch, work)
