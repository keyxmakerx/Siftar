"""The score job: fetch each photo's preview, score it, store the scores.

It writes nothing to Immich. Videos are scored from a few frames (see
video.py). Assets already scored by the active model version are skipped,
so the job can stop and resume at any point. Assets that failed wait for
their retry time; parked assets are left out.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import Config
from ..db import tx, utcnow
from ..failures import ErrorCode
from ..immich.client import ImmichClient
from ..instances import ensure_row, verify
from ..jobs import ALL, JobKind, JobMode, JobResult, JobRunner, RunnerLimits, create_job
from ..models import store as mstore
from ..models.manifest import Manifest
from ..models.store import ModelError, ModelStore
from ..rails import KillSwitch
from ..safelog import Report
from ..tagging import scores
from . import sound, video
from .imaging import decode
from .scorer import Scorer, pick_backend


def make_scorer(store: ModelStore, m: Manifest, **kw: object) -> object:
    """The scorer for a manifest: a picture model's Scorer or a SoundScorer."""
    if sound.is_sound(m):
        return sound.SoundScorer(store, m, **kw)  # type: ignore[arg-type]
    return Scorer(store, m, **kw)  # type: ignore[arg-type]


@dataclass(frozen=True)
class StyleFilter:
    """Which assets a model may skip because of their style (see routing/).

    ``styles`` empty means the model runs on everything. A model whose labels
    include any on the minor-safety list always runs on everything, whatever
    its manifest says, so routing never narrows what the safety filter sees.
    """

    router: str
    styles: frozenset[str]

    @property
    def active(self) -> bool:
        return bool(self.styles)

    def sql(self) -> tuple[str, list[str]]:
        """A condition on asset ``a``: false only for an asset sorted into other styles."""
        if not self.active:
            return "", []
        anyof = " OR ".join("(',' || st.styles || ',') LIKE ?" for _ in self.styles)
        cond = (
            " AND NOT EXISTS (SELECT 1 FROM asset_styles st WHERE st.instance = a.instance"  # noqa: S608
            "   AND st.asset_id = a.asset_id AND st.router = ? AND st.styles != 'unknown'"
            f"   AND NOT ({anyof}))"
        )
        return cond, [self.router, *(f"%,{s},%" for s in sorted(self.styles))]


NO_FILTER = StyleFilter("", frozenset())


def style_filter(cfg: Config, m: Manifest, labels: list[str]) -> StyleFilter:
    from ..models.manifest import Style
    from ..routing.router import fingerprint
    from ..tagging.safety import indicates_minor

    styles = frozenset(s.value for s in m.styles)
    if not styles or len(styles) == len(Style) or not cfg.routing.enabled:
        return NO_FILTER
    if any(indicates_minor(n) for n in labels):
        return NO_FILTER  # carries safety labels: runs on every picture
    return StyleFilter(fingerprint(cfg.routing.clip_model), styles)


def _todo(
    conn: sqlite3.Connection,
    instance: str,
    model: str,
    version: str,
    after: str,
    size: int,
    videos: bool,
    flt: StyleFilter = NO_FILTER,
    redo_videos: bool = False,
    *,
    only_videos: bool = False,
) -> list[tuple[str, str]]:
    """Assets the model version hasn't scored. With ``redo_videos`` (ffmpeg is
    there), also videos it scored before frame scores were kept, once each.
    ``only_videos``: a sound model's work (it hears videos, and keeps no frames)."""
    types = "('video')" if only_videos else "('image', 'video')" if videos else "('image')"
    cond, args = flt.sql()
    rows = conn.execute(
        "SELECT a.asset_id, a.type FROM assets a WHERE a.instance = ?"  # noqa: S608
        f" AND a.type IN {types} AND a.asset_id > ? AND a.status != 'parked'"
        " AND (a.status != 'failed' OR a.next_retry IS NULL OR a.next_retry <= ?)"
        " AND NOT EXISTS (SELECT 1 FROM scores s WHERE s.instance = a.instance"
        "   AND s.asset_id = a.asset_id AND s.model = ? AND s.model_version = ?"
        f"   AND (a.type != 'video' OR s.frames IS NOT NULL OR ? = 0)){cond}"
        " ORDER BY a.asset_id LIMIT ?",
        (instance, after, utcnow(), model, version, int(redo_videos), *args, size),
    )
    return [(r["asset_id"], r["type"]) for r in rows]


def _skipped_by_style(
    conn: sqlite3.Connection, instance: str, videos: bool, flt: StyleFilter
) -> int:
    if not flt.active:
        return 0
    types = "('image', 'video')" if videos else "('image')"
    cond, args = flt.sql()
    total = conn.execute(
        f"SELECT COUNT(*) FROM assets a WHERE a.instance = ? AND a.type IN {types}",  # noqa: S608
        (instance,),
    ).fetchone()[0]
    kept = conn.execute(
        f"SELECT COUNT(*) FROM assets a WHERE a.instance = ? AND a.type IN {types}{cond}",  # noqa: S608
        (instance, *args),
    ).fetchone()[0]
    return int(total) - int(kept)


class AssetScorer:
    """Scores one asset with a model's active version and stores the scores.

    Used by the score job, and by the tag job's auto batches (tag new uploads),
    which score their own few items before tagging them.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        model: str,
        *,
        scorer_factory: Callable[..., Scorer] | None = None,
    ) -> None:
        version = mstore.active_version(conn, model)
        if version is None:
            raise ModelError(ErrorCode.INVARIANT)
        store = ModelStore(cfg.models.dir)
        m = store.get_manifest(model, version)
        self.conn = conn
        self.cfg = cfg
        self.instance = instance
        self.client = client
        self.model = model
        self.version = version
        kw: dict[str, object] = {
            "backend": pick_backend(conn, cfg, model),
            "threads": cfg.accel.cpu_threads,
        }
        self.is_sound = sound.is_sound(m)
        if self.is_sound:
            kw.update(window_s=cfg.sound.window_s, min_windows=cfg.sound.min_windows)
        self.scorer = (scorer_factory or make_scorer)(store, m, **kw)
        if self.is_sound:
            # Sound has no picture style: a sound model hears every video.
            self.frame_px = 0
            self.styles = NO_FILTER
            self.ffmpeg = sound.audio.ffmpeg_path()
            self.has_ffmpeg = self.ffmpeg is not None
        else:
            self.frame_px = min(1024, max(256, self.scorer.spec.size * 2))
            self.styles = style_filter(cfg, m, self.scorer.info.labels)
            self.has_ffmpeg = video.ffmpeg_paths() is not None

    def has(self, asset_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM scores WHERE instance = ? AND asset_id = ? AND model = ?"
            " AND model_version = ?",
            (self.instance, asset_id, self.model, self.version),
        ).fetchone()
        return row is not None

    def runs_on(self, asset_id: str) -> bool:
        """False only if routing sorted this asset into styles the model isn't for,
        or for a sound model, if it is not a video (or there is no ffmpeg)."""
        if self.is_sound:
            row = self.conn.execute(
                "SELECT type FROM assets WHERE instance = ? AND asset_id = ?",
                (self.instance, asset_id),
            ).fetchone()
            return self.has_ffmpeg and row is not None and row["type"] == "video"
        if not self.styles.active:
            return True
        row = self.conn.execute(
            "SELECT styles FROM asset_styles WHERE instance = ? AND asset_id = ? AND router = ?",
            (self.instance, asset_id, self.styles.router),
        ).fetchone()
        if row is None or row["styles"] == "unknown":
            return True  # not sorted (yet): every model runs
        return bool(set(row["styles"].split(",")) & self.styles.styles)

    def _from_preview(self, asset_id: str) -> dict[str, float]:
        img = decode(self.client.preview(asset_id), target=self.frame_px)
        return self.scorer.score(img)

    def _hear(self, asset_id: str, report: Report) -> dict[str, float]:
        sc = self.cfg.sound
        assert self.ffmpeg is not None  # noqa: S101 - checked by the callers
        got, seconds = sound.hear(
            self.scorer,  # type: ignore[arg-type]
            lambda write: self.client.video_chunks(asset_id, max_bytes=sc.max_bytes, sink=write),
            ffmpeg=self.ffmpeg,
            max_seconds=sc.max_seconds,
            timeout=sc.timeout_s,
        )
        if got is None:
            report.add("videos_no_sound")
            return {}
        report.add("videos_heard")
        report.add("sound_seconds", int(seconds))
        return got

    def score(self, asset_id: str, kind: str | None, report: Report) -> None:
        frames = None
        if self.is_sound:
            # Sound has no frames: its scores never take the frame or share path.
            if kind != "video" or not self.has_ffmpeg:
                report.add("sound_skipped")
                return
            sc = self._hear(asset_id, report)
        elif kind == "video" and self.has_ffmpeg:
            redo = self.has(asset_id)
            got = video.score_video(
                lambda dest, mx: self.client.video_to(asset_id, dest, max_bytes=mx),
                self.scorer.score,
                self.cfg.video,
                size=self.frame_px,
                timeout=self.cfg.timeouts.video_extract_s,
            )
            sc, frames = got.scores, got.frames
            report.add("videos_scored")
            report.add("video_frames", frames.n)
            report.add(f"videos_frames_{got.scene}")
            if redo:
                report.add("videos_rescored_for_frames")
        elif kind == "video":
            # No ffmpeg in this image: use Immich's own preview frame.
            sc = self._from_preview(asset_id)
            report.add("videos_preview_only")
        else:
            sc = self._from_preview(asset_id)
        with tx(self.conn):
            scores.put(
                self.conn,
                self.instance,
                asset_id,
                self.model,
                self.version,
                sc,
                detector=bool(getattr(self.scorer, "is_detector", False)),
                frames=frames,
            )
        report.add("assets_scored")
        report.add("scores_stored", len(sc))


def run_score_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    model: str,
    *,
    job_id: int | None = None,
    scorer_factory: Callable[..., Scorer] | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    one = AssetScorer(conn, cfg, instance, client, model, scorer_factory=scorer_factory)
    version = one.version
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
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
        probe=client.ping,
        **kwargs,
    )
    if one.scorer.info.fell_back:
        runner.report.add("backend_fell_back")
    if not one.styles.active and one.scorer.info.manifest.styles:
        runner.report.add("model_runs_on_every_style")
    skipped = _skipped_by_style(conn, instance, cfg.video.enabled, one.styles)
    if skipped:
        runner.report.add("assets_skipped_other_style", skipped)
    if one.is_sound:
        pictures = conn.execute(
            "SELECT COUNT(*) FROM assets WHERE instance = ? AND type = 'image'", (instance,)
        ).fetchone()[0]
        if pictures:
            runner.report.add("pictures_skipped", int(pictures))  # sound models hear videos
        if not one.has_ffmpeg:
            # Every image ships ffmpeg; without it there is nothing to hear.
            runner.report.add("sound_needs_ffmpeg")
    size = cfg.siftar.batch_size
    kinds: dict[str, str] = {}

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        if one.is_sound and not one.has_ffmpeg:
            return [], None
        rows = _todo(
            conn,
            instance,
            model,
            version,
            cursor or "",
            size,
            cfg.video.enabled,
            one.styles,
            redo_videos=one.has_ffmpeg and not one.is_sound,
            only_videos=one.is_sound,
        )
        kinds.clear()
        kinds.update(rows)
        ids = [r[0] for r in rows]
        return ids, (ids[-1] if len(ids) == size else None)

    def work(asset_id: str, batch: int) -> None:
        one.score(asset_id, kinds.get(asset_id), runner.report)

    def remaining(cursor: str | None) -> int:
        if one.is_sound and not one.has_ffmpeg:
            return 0
        return len(
            _todo(
                conn,
                instance,
                model,
                version,
                cursor or "",
                ALL,
                cfg.video.enabled,
                one.styles,
                redo_videos=one.has_ffmpeg and not one.is_sound,
                only_videos=one.is_sound,
            )
        )

    return job_id, runner.run(fetch, work, remaining=remaining)
