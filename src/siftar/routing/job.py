"""The route job: put each asset in a style, so scoring runs only the models it needs.

Read-only, like scoring: it fetches each preview from Immich, asks Immich's
ML service for the picture's CLIP embedding, decides the style (router.py)
and stores the style names in ``asset_styles``. It writes nothing to Immich,
so it needs no dry run and leaves nothing to undo. The embedding is dropped
at once. Assets already sorted by the current router are skipped, so it can
stop and resume. Reports hold counts per style only.

An asset the ML service can't read is stored as ``unknown`` (every model runs
on it) and tried again after a day.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from collections.abc import Callable
from pathlib import Path

from ..config import Config
from ..db import tx, utcnow
from ..failures import AssetFault, ErrorCode, SiftarError
from ..health import BreakerConfig, CircuitBreaker
from ..immich.client import ImmichClient
from ..instances import ensure_row, verify
from ..jobs import ALL, JobKind, JobMode, JobResult, JobRunner, RunnerLimits, create_job
from ..rails import KillSwitch
from ..safelog import Report
from .clip import MlClient
from .router import UNKNOWN, Decision, Router, fingerprint, text_vectors

RETRY_ERRORS_AFTER = _dt.timedelta(days=1)


class NoMlService(SiftarError):
    code = ErrorCode.INVARIANT


def ml_client(cfg: Config, instance: str, *, transport=None) -> MlClient:  # noqa: ANN001
    inst = cfg.instance(instance)
    if not inst.ml_url or not cfg.routing.enabled:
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
        inst = cfg.instance(instance)
    except KeyError:
        return False
    return cfg.routing.enabled and bool(inst.ml_url)


class Sorter:
    """Sorts one asset into a style and stores it. Used by the route job and auto batches."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        ml: MlClient,
        *,
        guard: Callable[[Callable[[], object]], object] | None = None,
    ) -> None:
        self.conn = conn
        self.instance = instance
        self.client = client
        self.ml = ml
        self.fp = fingerprint(cfg.routing.clip_model)
        run = guard or (lambda fn: fn())
        vectors = run(lambda: text_vectors(conn, self.fp, ml.embed_text))
        self.router = Router(
            vectors,  # type: ignore[arg-type]
            second_min=cfg.routing.second_min,
            min_confidence=cfg.routing.min_confidence,
        )

    def sorted_now(self, asset_id: str) -> bool:
        row = self.conn.execute(
            "SELECT confidence, at FROM asset_styles WHERE instance = ? AND asset_id = ?"
            " AND router = ?",
            (self.instance, asset_id, self.fp),
        ).fetchone()
        if row is None:
            return False
        if row["confidence"] != "error":
            return True
        at = _dt.datetime.fromisoformat(row["at"])
        return _dt.datetime.now(_dt.UTC) - at < RETRY_ERRORS_AFTER

    def sort(self, asset_id: str, report: Report) -> Decision:
        try:
            vec = self.ml.embed_image(self.client.preview(asset_id))
            d = self.router.decide(vec)
        except (AssetFault, ValueError):
            # Unreadable for the ML service: every model runs on it, tried again later.
            d = Decision((UNKNOWN,), "error")
            report.add("assets_unreadable")
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO asset_styles(instance, asset_id, styles, confidence, router, at)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(instance, asset_id) DO UPDATE SET"
                " styles = excluded.styles, confidence = excluded.confidence,"
                " router = excluded.router, at = excluded.at",
                (self.instance, asset_id, d.text, d.confidence, self.fp, utcnow()),
            )
        report.add("assets_sorted")
        for s in d.styles:
            report.add(f"style_{s}")
        if len(d.styles) == 2:
            report.add("assets_two_styles")
        return d


def _todo(
    conn: sqlite3.Connection, instance: str, fp: str, after: str, size: int, videos: bool
) -> list[str]:
    types = "('image', 'video')" if videos else "('image')"
    cutoff = (_dt.datetime.now(_dt.UTC) - RETRY_ERRORS_AFTER).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT a.asset_id FROM assets a WHERE a.instance = ?"  # noqa: S608
        f" AND a.type IN {types} AND a.asset_id > ? AND a.status != 'parked'"
        " AND NOT EXISTS (SELECT 1 FROM asset_styles s WHERE s.instance = a.instance"
        "   AND s.asset_id = a.asset_id AND s.router = ?"
        "   AND (s.confidence != 'error' OR s.at > ?))"
        " ORDER BY a.asset_id LIMIT ?",
        (instance, after, fp, cutoff, size),
    )
    return [r["asset_id"] for r in rows]


def run_route_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    ml: MlClient | None = None,
    job_id: int | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    own = ml is None
    ml = ml or ml_client(cfg, instance)
    try:
        with tx(conn):
            ensure_row(conn, instance)
        if job_id is None:
            job_id = create_job(conn, JobKind.ROUTE, JobMode.DRY_RUN, instance=instance)
        kwargs = {}
        if sleep is not None:
            kwargs["sleep"] = sleep
        if clock is not None:
            kwargs["clock"] = clock

        def probe() -> None:
            client.ping()
            ml.ping()

        runner = JobRunner(
            conn,
            job_id,
            kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
            breaker=ml.breaker,
            limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
            before_batch=lambda: verify(conn, instance, client),
            probe=probe,
            **kwargs,
        )
        sorter = Sorter(conn, cfg, instance, client, ml, guard=runner.guard)
        size = cfg.siftar.batch_size

        def fetch(cursor: str | None) -> tuple[list[str], str | None]:
            ids = _todo(conn, instance, sorter.fp, cursor or "", size, cfg.video.enabled)
            return ids, (ids[-1] if len(ids) == size else None)

        def work(asset_id: str, batch: int) -> None:
            sorter.sort(asset_id, runner.report)

        def remaining(cursor: str | None) -> int:
            return len(_todo(conn, instance, sorter.fp, cursor or "", ALL, cfg.video.enabled))

        return job_id, runner.run(fetch, work, remaining=remaining)
    finally:
        if own:
            ml.close()


# -- what the page shows ------------------------------------------------------------


def counts(conn: sqlite3.Connection, cfg: Config, instance: str | None = None) -> dict[str, int]:
    """Assets per style, as counts. Two-style assets count once in each."""
    fp = fingerprint(cfg.routing.clip_model)
    where, args = ("WHERE instance = ?", [instance]) if instance else ("", [])
    out = {"photo": 0, "drawing": 0, "3d": 0, "text": 0, UNKNOWN: 0, "two_styles": 0}
    current = 0
    for r in conn.execute(
        f"SELECT styles, router FROM asset_styles {where}",  # noqa: S608
        args,
    ):
        if r["router"] != fp:
            continue
        current += 1
        parts = r["styles"].split(",")
        for p in parts:
            if p in out:
                out[p] += 1
        if len(parts) == 2:
            out["two_styles"] += 1
    total = conn.execute(
        f"SELECT COUNT(*) FROM assets {where}"  # noqa: S608
        + (" AND" if where else " WHERE")
        + " type IN ('image', 'video')",
        args,
    ).fetchone()[0]
    out["not_sorted"] = max(0, int(total) - current)
    return out
