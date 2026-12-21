"""The captions job: describe pictures into a Siftar block of each one's
description. See ``siftar.describe`` for the write rules and the job itself.

Live runs happen only in the night window. Before the first picture the job
gives the captioner service a lease (until the night ends; an hour at a time
for a dry run) and waits for it to say "ready". When the night ends the job
pauses with ``night_window`` and drops the lease, so the model stops; the
"every night" switch picks it up again the next night.
"""

from __future__ import annotations

import datetime as dt
import io
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..describe.blocks import Kind
from ..describe.job import run_describe_job, version_of
from ..failures import ErrorCode
from ..immich.client import ImmichClient
from ..jobs import JobKind, JobResult
from ..models import store as mstore
from ..models.store import ModelError
from ..rails import PauseReason, RailTripped
from ..safelog import Report
from ..scoring.imaging import decode
from ..scoring.scorer import pick_backend
from . import window
from .client import CaptionClient, CaptionError
from .lease import Lease, drop_lease, read_status, write_lease

NIGHTLY_KV = "describe.nightly.caption"
STATUS_KV = "captioner.status"  # the captioner's last state, for the page
DRY_RUN_LEASE_S = 3600.0
BAD_ANSWERS = 5  # unusable answers in a row
PROMPT_VERSION = 1  # bump when client.PROMPT changes: it changes what runs write


def nightly(conn: sqlite3.Connection) -> bool:
    return kv_get(conn, NIGHTLY_KV) == "1"


def set_nightly(conn: sqlite3.Connection, on: bool) -> None:
    with tx(conn):
        kv_set(conn, NIGHTLY_KV, "1" if on else None)


def settings(conn: sqlite3.Connection, cfg: Config) -> tuple[str, dict[str, object]]:
    """The model in use and every setting that changes what a run writes."""
    version = mstore.active_version(conn, cfg.captions.model)
    if version is None:
        raise ModelError(ErrorCode.INVARIANT)
    c = cfg.captions
    return f"{c.model}@{version}", {
        "max_chars": c.max_chars,
        "max_tokens": c.max_tokens,
        "preview_px": c.preview_px,
        "prompt": PROMPT_VERSION,
    }


def version(conn: sqlite3.Connection, cfg: Config) -> str:
    key, s = settings(conn, cfg)
    return version_of(Kind.CAPTION, key, s)


def jpeg(data: bytes, px: int) -> bytes:
    """A preview, decoded and re-encoded small: only plain pixels go to the model."""
    img = decode(data, target=px)
    img.thumbnail((px, px))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=88)
    return buf.getvalue()


class CaptionProducer:
    kind = Kind.CAPTION
    job_kind = JobKind.CAPTION

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        *,
        live: bool,
        caption_client: Any | None = None,
        now: Callable[[], dt.datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.conn = conn
        self.cfg = cfg
        self.instance = instance
        self.client = client
        self.live = live
        name = cfg.captions.model
        version = mstore.active_version(conn, name)
        if version is None:
            raise ModelError(ErrorCode.INVARIANT)
        self.lease = Lease(name, version, pick_backend(conn, cfg, name).value, 0.0)
        self.model_key, self.settings = settings(conn, cfg)
        self.max_chars = cfg.captions.max_chars
        self.sample = cfg.captions.dry_run_sample
        self.max_age_h = cfg.captions.dry_run_max_age_h
        self.run_dir = cfg.captions.run_dir
        self._now = now or (lambda: dt.datetime.now(dt.UTC))
        self._sleep = sleep
        self._night: window.Night | None = None
        self._last_lease = 0.0
        self._bad = 0
        self._captions = caption_client or CaptionClient(
            self.run_dir,
            timeout_s=cfg.captions.request_timeout_s,
            max_tokens=cfg.captions.max_tokens,
        )

    # -- which pictures ------------------------------------------------------

    def todo(self, after: str, size: int, live: bool) -> list[str]:
        cond = (
            " AND NOT EXISTS (SELECT 1 FROM describe_state d WHERE d.instance = a.instance"
            " AND d.asset_id = a.asset_id AND d.kind = 'caption' AND (d.released = 1"
        )
        args: list[object] = [self.instance, after, utcnow()]
        if live:
            cond += " OR d.model = ?"
            args.append(self.model_key)
        cond += "))"
        # Held pictures are skipped before the model runs, in every mode.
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
        data = jpeg(self.client.preview(asset_id), self.cfg.captions.preview_px)
        try:
            text = self._captions.caption(data)
        except CaptionError:
            self._bad += 1
            if self._bad >= BAD_ANSWERS:
                raise RailTripped(PauseReason.CAPTION_ANSWERS) from None
            raise
        self._bad = 0
        report.add("pictures_described")
        return [text]

    # -- the session: lease, window, captioner ready -------------------------

    def _until(self) -> float:
        if self.live and self._night is not None:
            return self._night.end.timestamp()
        return self._now().timestamp() + DRY_RUN_LEASE_S

    def _renew(self) -> None:
        now = self._now().timestamp()
        if now - self._last_lease < 60:
            return
        self._last_lease = now
        write_lease(
            self.run_dir,
            Lease(self.lease.model, self.lease.version, self.lease.backend, self._until()),
        )

    def begin(self, report: Report) -> PauseReason | None:
        c = self.cfg.captions
        videos = self.conn.execute(
            "SELECT COUNT(*) FROM assets WHERE instance = ? AND type = 'video'", (self.instance,)
        ).fetchone()[0]
        if videos:
            report.add("videos_skipped", int(videos))  # pictures only
        if self.live:
            self._night = window.current(self._now(), c.window, c.timezone)
            if self._night is None:
                return PauseReason.NIGHT_WINDOW
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._last_lease = 0.0
        self._renew()
        deadline = time.monotonic() + c.start_timeout_s
        while True:
            st = read_status(self.run_dir)
            if st is not None:
                with tx(self.conn):
                    kv_set(self.conn, STATUS_KV, f"{st.state}:{st.backend}:{st.code}")
            if st is not None and st.state == "ready" and st.model == self.lease.key:
                return None
            if st is not None and st.state == "failed" and st.model == self.lease.key:
                report.add(f"captioner.{st.code or 'failed'}")
                return PauseReason.CAPTIONER_NOT_READY
            if time.monotonic() >= deadline:
                return PauseReason.CAPTIONER_NOT_READY
            self._sleep(2.0)

    def check(self) -> None:
        from ..describe.job import is_on

        if not is_on(self.conn, Kind.CAPTION):
            raise RailTripped(PauseReason.OPERATOR)  # switched off on the page
        if self.live and (self._night is None or not self._night.contains(self._now())):
            raise RailTripped(PauseReason.NIGHT_WINDOW)
        self._renew()

    def finish(self) -> None:
        drop_lease(self.run_dir)
        close = getattr(self._captions, "close", None)
        if close is not None:
            close()


def run_caption_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    live: bool = False,
    job_id: int | None = None,
    caption_client: Any | None = None,
    now: Callable[[], dt.datetime] | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    kw: dict[str, Any] = {}
    if sleep is not None:
        kw["sleep"] = sleep
    p = CaptionProducer(
        conn, cfg, instance, client, live=live, caption_client=caption_client, now=now, **kw
    )
    return run_describe_job(
        conn, cfg, instance, client, p, live=live, job_id=job_id, sleep=sleep, clock=clock
    )
