"""CLIP embeddings kept for learned tags, in Siftar's own database only.

Learning and re-scoring a learned tag need each item's CLIP embedding, and
asking Immich's machine-learning service again for every retrain would load
it for nothing. So the embeddings that learned tags use are kept here, as
float16, keyed by the CLIP model. They are never logged, reported, exported
or sent anywhere. Finding piles of photos without tags (piles.py)
uses them too. They go when the CLIP model changes, when an item has left
Immich (a library check no longer sees it), or when nothing needs them any
more: the server has no learned tags, and no search for piles in the last 30
days (``drop_unused``). Style routing on its own keeps none.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable

import numpy as np

from ..config import Config, VideoConfig
from ..db import tx, utcnow
from ..failures import AssetFault, ErrorCode, SiftarError
from ..health import BreakerConfig, CircuitBreaker
from ..immich.client import ImmichClient
from ..jobs import JobKind, JobState
from ..routing.clip import MlClient
from ..safelog import Report


class NoMlService(SiftarError):
    code = ErrorCode.INVARIANT


def clip_key(clip_model: str) -> str:
    return "clip-" + hashlib.sha256(clip_model.encode()).hexdigest()[:16]


def ml_for(cfg: Config, instance: str, *, transport=None) -> MlClient:  # noqa: ANN001
    """The ML client for a server. Learned tags need only its ``ml_url``
    (style sorting may be off)."""
    inst = cfg.instance(instance)
    if not inst.ml_url:
        raise NoMlService()
    br = CircuitBreaker(
        f"{instance}-ml",
        BreakerConfig(
            consecutive_failures=cfg.breaker.consecutive_failures,
            cooldown_s=cfg.breaker.cooldown_s,
            health_window_s=cfg.breaker.health_window_s,
        ),
    )
    return MlClient(
        inst.ml_url,
        cfg.routing.clip_model,
        br,
        timeout_s=cfg.routing.timeout_s,
        transport=transport,
    )


def available(cfg: Config, instance: str) -> bool:
    try:
        return bool(cfg.instance(instance).ml_url)
    except KeyError:
        return False


class Embeddings:
    """Cached embeddings for one server, fetched from the ML service when missing.

    A picture has one vector, from Immich's preview. A video (with ``video``
    settings whose ``learned_frames`` is on, and ffmpeg there) has one per
    frame it was read from, picked the same way as for model scores; its one
    vector (``get``/``many``) is the normalised mean of those. A video that
    can't be read that way keeps the preview's vector (counted, not retried).
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        instance: str,
        clip_model: str,
        client: ImmichClient | None = None,
        ml: MlClient | None = None,
        video: VideoConfig | None = None,
        *,
        frame_timeout_s: float = 60,
    ) -> None:
        self.conn = conn
        self.instance = instance
        self.key = clip_key(clip_model)
        self.client = client
        self.ml = ml
        self.video = video
        self.frame_timeout_s = frame_timeout_s
        self.min_agree = video.min_agree if video is not None else 1

    @property
    def reads_frames(self) -> bool:
        """Videos get one vector per frame (else Immich's preview frame only)."""
        from ..scoring.video import ffmpeg_paths

        return bool(
            self.video is not None
            and self.video.enabled
            and self.video.learned_frames
            and ffmpeg_paths() is not None
        )

    def _kind(self, asset_id: str) -> str | None:
        r = self.conn.execute(
            "SELECT type FROM assets WHERE instance = ? AND asset_id = ?",
            (self.instance, asset_id),
        ).fetchone()
        return None if r is None else str(r["type"])

    def _row(self, asset_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT vec, frames FROM embeddings WHERE instance = ? AND asset_id = ? AND clip = ?",
            (self.instance, asset_id, self.key),
        ).fetchone()

    def _stale(self, asset_id: str, row: sqlite3.Row) -> bool:
        """A video's preview-only vector from before frames were read: redo once."""
        return row["frames"] is None and self.reads_frames and self._kind(asset_id) == "video"

    def cached(self, asset_id: str) -> np.ndarray | None:
        r = self._row(asset_id)
        return None if r is None else _mean(_matrix(r))

    def many(self, ids: Iterable[str]) -> dict[str, np.ndarray]:
        return {a: _mean(m) for a, m in self.many_frames(ids).items()}

    def many_frames(self, ids: Iterable[str]) -> dict[str, np.ndarray]:
        """Each item's vectors, one row per frame (one row for a picture)."""
        out: dict[str, np.ndarray] = {}
        ids = list(ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for r in self.conn.execute(
                "SELECT asset_id, vec, frames FROM embeddings WHERE instance = ?"  # noqa: S608
                f" AND clip = ? AND asset_id IN ({marks})",
                (self.instance, self.key, *chunk),
            ):
                out[r["asset_id"]] = _matrix(r)
        return out

    def get(self, asset_id: str) -> tuple[np.ndarray, bool]:
        """(embedding, fetched now). Raises AssetFault / ServiceFault from the ML call."""
        m, fetched = self.get_frames(asset_id)
        return _mean(m), fetched

    def get_frames(self, asset_id: str, report: Report | None = None) -> tuple[np.ndarray, bool]:
        """(vectors, one row per frame; fetched now)."""
        r = self._row(asset_id)
        if r is not None and not self._stale(asset_id, r):
            return _matrix(r), False
        if self.client is None or self.ml is None:
            raise NoMlService()
        frames: int | None = 1
        rows: list[np.ndarray] = []
        if self._kind(asset_id) == "video" and self.reads_frames:
            rows = self._video_rows(asset_id, report)
            frames = len(rows) if rows else 0
        if not rows:
            rows = [_unit(self.ml.embed_image(self.client.preview(asset_id)))]
        m = np.vstack(rows)
        self.put(asset_id, m, frames=frames)
        return m, True

    def _video_rows(self, asset_id: str, report: Report | None) -> list[np.ndarray]:
        from ..scoring import video as vid

        assert self.client is not None and self.ml is not None and self.video is not None
        client, ml = self.client, self.ml
        try:
            got = vid.read_frames(
                lambda dest, mx: client.video_to(asset_id, dest, max_bytes=mx),
                self.video,
                size=FRAME_PX,
                timeout=self.frame_timeout_s,
            )
        except AssetFault:
            if report is not None:
                report.add("videos_preview_only")
            return []
        rows: list[np.ndarray] = []
        for raw in got.images:
            try:
                rows.append(_unit(ml.embed_image(raw)))
            except (AssetFault, ValueError):
                continue
        if report is not None:
            report.add("video_frames_embedded", len(rows))
            if not rows:
                report.add("videos_preview_only")
        return rows

    def put(self, asset_id: str, v: np.ndarray, *, frames: int | None = 1) -> None:
        """Store an item's vectors (one row, or one per frame). ``frames``: how
        many frames they come from (0: a video that used the preview)."""
        m = np.atleast_2d(np.asarray(v))
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO embeddings(instance, asset_id, clip, vec, at, frames)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(instance, asset_id) DO UPDATE SET clip = excluded.clip,"
                " vec = excluded.vec, at = excluded.at, frames = excluded.frames",
                (
                    self.instance,
                    asset_id,
                    self.key,
                    np.asarray(m, "<f2").tobytes(),
                    utcnow(),
                    frames,
                ),
            )


FRAME_PX = 512  # video frames are read this big for the ML service


def _unit(raw: Iterable[float] | np.ndarray) -> np.ndarray:
    v = np.asarray(raw, dtype=np.float64).ravel()
    n = float(np.linalg.norm(v))
    if not np.isfinite(n) or n == 0:
        raise ValueError("embedding")
    return v / n


def _matrix(r: sqlite3.Row) -> np.ndarray:
    flat = np.frombuffer(r["vec"], dtype="<f2").astype(np.float64)
    rows = max(1, int(r["frames"] or 1))
    if flat.size % rows:
        rows = 1
    return flat.reshape(rows, -1)


def _mean(m: np.ndarray) -> np.ndarray:
    """One vector for an item: its only row, or the normalised mean of its frames."""
    if m.shape[0] == 1:
        return m[0]
    return _unit(m.mean(axis=0))


def tidy(conn: sqlite3.Connection, instance: str, clip_model: str) -> int:
    """Drop embeddings of another CLIP model, and of items that left Immich.

    An item has left when the last finished library check no longer saw it
    (its ``seen_at`` is older than that check's start) or Siftar never knew
    it. Returns how many went.
    """
    key = clip_key(clip_model)
    gone = 0
    with tx(conn):
        gone += conn.execute(
            "DELETE FROM embeddings WHERE instance = ? AND clip != ?", (instance, key)
        ).rowcount
        last = conn.execute(
            "SELECT created_at FROM jobs WHERE kind = ? AND instance = ? AND state = ?"
            " ORDER BY id DESC LIMIT 1",
            (JobKind.INVENTORY.value, instance, JobState.DONE.value),
        ).fetchone()
        gone += conn.execute(
            "DELETE FROM embeddings WHERE instance = ? AND asset_id NOT IN"
            " (SELECT asset_id FROM assets WHERE instance = ? AND seen_at >= ?)",
            (instance, instance, last["created_at"] if last else ""),
        ).rowcount
    return gone


def drop_unused(conn: sqlite3.Connection, instance: str) -> int:
    """Drop a server's embeddings if neither a learned tag nor a search for
    piles needs them. Call inside a transaction. Returns how many went."""
    from .piles import live

    taught = conn.execute("SELECT 1 FROM learned_tags WHERE instance = ?", (instance,)).fetchone()
    if taught is not None or live(conn, instance):
        return 0
    return conn.execute("DELETE FROM embeddings WHERE instance = ?", (instance,)).rowcount
