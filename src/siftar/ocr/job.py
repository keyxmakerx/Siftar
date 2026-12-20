"""The OCR job: read the text in pictures into a Siftar block of each one's
description. See ``siftar.describe`` for the write rules and the job itself."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from ..config import Config
from ..db import utcnow
from ..describe.blocks import Kind
from ..describe.job import run_describe_job
from ..failures import ErrorCode
from ..immich.client import ImmichClient
from ..jobs import JobKind, JobResult
from ..models import store as mstore
from ..models.store import ModelError, ModelStore
from ..safelog import Report
from ..scoring.imaging import decode
from ..scoring.scorer import pick_backend
from .reader import OcrReader

IMMICH_OCR_KV = "immich.ocr."  # + server name: "1" or "0", from the last text job


def styles_used(cfg: Config) -> list[str] | None:
    """The styles whose pictures are read, or None for every picture."""
    if cfg.ocr.all_images or not cfg.routing.enabled or not cfg.ocr.styles:
        return None
    return sorted(set(cfg.ocr.styles))


def settings(conn: sqlite3.Connection, cfg: Config) -> tuple[str, dict[str, object]]:
    """The model in use and every setting that changes what a run writes.

    Needs no model files, so the web page can work out a job's version too.
    """
    from ..routing.router import fingerprint

    version = mstore.active_version(conn, cfg.ocr.model)
    if version is None:
        raise ModelError(ErrorCode.INVARIANT)
    styles = styles_used(cfg)
    return f"{cfg.ocr.model}@{version}", {
        "styles": styles,
        "max_chars": cfg.ocr.max_chars,
        "preview_px": cfg.ocr.preview_px,
        "router": fingerprint(cfg.routing.clip_model) if styles else "",
    }


def version(conn: sqlite3.Connection, cfg: Config) -> str:
    """The version a dry run records and a live run must match."""
    from ..describe.job import version_of

    key, s = settings(conn, cfg)
    return version_of(Kind.OCR, key, s)


class OcrProducer:
    kind = Kind.OCR
    job_kind = JobKind.OCR

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        *,
        reader_factory: Callable[..., Any] | None = None,
    ) -> None:
        name = cfg.ocr.model
        version = mstore.active_version(conn, name)
        if version is None:
            raise ModelError(ErrorCode.INVARIANT)
        store = ModelStore(cfg.models.dir)
        m = store.get_manifest(name, version)
        make = reader_factory or OcrReader
        self.reader = make(
            store, m, backend=pick_backend(conn, cfg, name), threads=cfg.accel.cpu_threads
        )
        self.conn = conn
        self.cfg = cfg
        self.instance = instance
        self.client = client
        self.model_key, self.settings = settings(conn, cfg)
        self.max_chars = cfg.ocr.max_chars
        self.sample = cfg.ocr.dry_run_sample
        self.max_age_h = cfg.ocr.dry_run_max_age_h
        self.styles = styles_used(cfg)
        self.router = str(self.settings["router"])

    def todo(self, after: str, size: int, live: bool) -> list[str]:
        cond = ""
        args: list[object] = [self.instance, after, utcnow()]
        if self.styles:
            anyof = " OR ".join("(',' || st.styles || ',') LIKE ?" for _ in self.styles)
            cond += (
                " AND EXISTS (SELECT 1 FROM asset_styles st WHERE st.instance = a.instance"  # noqa: S608
                f" AND st.asset_id = a.asset_id AND st.router = ? AND ({anyof}))"
            )
            args += [self.router, *(f"%,{s},%" for s in self.styles)]
        # Assets left to you, or already read by this model, are skipped.
        cond += (
            " AND NOT EXISTS (SELECT 1 FROM describe_state d WHERE d.instance = a.instance"
            " AND d.asset_id = a.asset_id AND d.kind = 'ocr' AND (d.released = 1"
        )
        if live:
            cond += " OR d.model = ?"
            args.append(self.model_key)
        cond += "))"
        if live:
            cond += (
                " AND NOT EXISTS (SELECT 1 FROM safety_holds h WHERE h.instance = a.instance"
                " AND h.asset_id = a.asset_id)"
            )
        args.append(size)
        rows = self.conn.execute(
            "SELECT a.asset_id FROM assets a WHERE a.instance = ? AND a.type = 'image'"  # noqa: S608
            " AND a.asset_id > ? AND a.status != 'parked'"
            " AND (a.status != 'failed' OR a.next_retry IS NULL OR a.next_retry <= ?)"
            f"{cond} ORDER BY a.asset_id LIMIT ?",
            args,
        )
        return [r["asset_id"] for r in rows]

    def read(self, asset_id: str, report: Report) -> list[str]:
        img = decode(self.client.preview(asset_id), target=self.cfg.ocr.preview_px)
        lines = self.reader.read(img)
        report.add("lines_read", len(lines))
        return lines


def note_immich_ocr(conn: sqlite3.Connection, instance: str, client: ImmichClient) -> None:
    """Remember whether the server has its own text search on, for the page."""
    from ..db import kv_set, tx
    from ..failures import SiftarError

    try:
        on = client.server_ocr()
    except SiftarError:
        return  # an older server, or not reachable now: the page says "not known"
    with tx(conn):
        kv_set(conn, IMMICH_OCR_KV + instance, "1" if on else "0")


def run_ocr_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    live: bool = False,
    job_id: int | None = None,
    reader_factory: Callable[..., Any] | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    p = OcrProducer(conn, cfg, instance, client, reader_factory=reader_factory)
    note_immich_ocr(conn, instance, client)
    return run_describe_job(
        conn, cfg, instance, client, p, live=live, job_id=job_id, sleep=sleep, clock=clock
    )
