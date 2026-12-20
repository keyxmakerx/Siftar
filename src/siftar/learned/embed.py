"""CLIP embeddings kept for learned tags, in Siftar's own database only.

Learning and re-scoring a learned tag need each item's CLIP embedding, and
asking Immich's machine-learning service again for every retrain would load
it for nothing. So the embeddings that learned tags use are kept here, as
float16, keyed by the CLIP model. They are never logged, reported, exported
or sent anywhere. They go when the CLIP model changes, when an item has left
Immich (a library check no longer sees it), or when a server has no learned
tags left. Style routing on its own keeps none.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable

import numpy as np

from ..config import Config
from ..db import tx, utcnow
from ..failures import ErrorCode, SiftarError
from ..health import BreakerConfig, CircuitBreaker
from ..immich.client import ImmichClient
from ..jobs import JobKind, JobState
from ..routing.clip import MlClient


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
    """Cached embeddings for one server, fetched from the ML service when missing."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        instance: str,
        clip_model: str,
        client: ImmichClient | None = None,
        ml: MlClient | None = None,
    ) -> None:
        self.conn = conn
        self.instance = instance
        self.key = clip_key(clip_model)
        self.client = client
        self.ml = ml

    def cached(self, asset_id: str) -> np.ndarray | None:
        r = self.conn.execute(
            "SELECT vec FROM embeddings WHERE instance = ? AND asset_id = ? AND clip = ?",
            (self.instance, asset_id, self.key),
        ).fetchone()
        return None if r is None else np.frombuffer(r["vec"], dtype="<f2").astype(np.float64)

    def many(self, ids: Iterable[str]) -> dict[str, np.ndarray]:
        out: dict[str, np.ndarray] = {}
        ids = list(ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for r in self.conn.execute(
                "SELECT asset_id, vec FROM embeddings WHERE instance = ? AND clip = ?"  # noqa: S608
                f" AND asset_id IN ({marks})",
                (self.instance, self.key, *chunk),
            ):
                out[r["asset_id"]] = np.frombuffer(r["vec"], dtype="<f2").astype(np.float64)
        return out

    def get(self, asset_id: str) -> tuple[np.ndarray, bool]:
        """(embedding, fetched now). Raises AssetFault / ServiceFault from the ML call."""
        v = self.cached(asset_id)
        if v is not None:
            return v, False
        if self.client is None or self.ml is None:
            raise NoMlService()
        raw = self.ml.embed_image(self.client.preview(asset_id))
        v = np.asarray(raw, dtype=np.float64)
        n = float(np.linalg.norm(v))
        if not np.isfinite(n) or n == 0:
            raise ValueError("embedding")
        v = v / n
        self.put(asset_id, v)
        return v, True

    def put(self, asset_id: str, v: np.ndarray) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO embeddings(instance, asset_id, clip, vec, at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(instance, asset_id) DO UPDATE SET clip = excluded.clip,"
                " vec = excluded.vec, at = excluded.at",
                (self.instance, asset_id, self.key, np.asarray(v, "<f2").tobytes(), utcnow()),
            )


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
