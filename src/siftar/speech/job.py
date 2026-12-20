"""The speech job: write down what is said in videos into a Siftar block of
each one's description. See ``siftar.describe`` for the write rules.

Live runs happen only in the night window (``[speech] window``); a run still
going when the night ends pauses, and "every night" picks it up again.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..captions import window
from ..captions.nightly import Nightly, tend_kind
from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..describe.blocks import Kind
from ..describe.job import is_on, run_describe_job, version_of
from ..failures import ErrorCode
from ..immich.client import ImmichClient
from ..jobs import JobKind, JobResult
from ..models import store as mstore
from ..models.store import ModelError, ModelStore
from ..rails import PauseReason, RailTripped
from ..safelog import Report
from . import audio, whisper

NIGHTLY_KV = "describe.nightly.speech"


def nightly(conn: sqlite3.Connection) -> bool:
    return kv_get(conn, NIGHTLY_KV) == "1"


def set_nightly(conn: sqlite3.Connection, on: bool) -> None:
    with tx(conn):
        kv_set(conn, NIGHTLY_KV, "1" if on else None)


def settings(conn: sqlite3.Connection, cfg: Config) -> tuple[str, dict[str, object]]:
    version = mstore.active_version(conn, cfg.speech.model)
    if version is None:
        raise ModelError(ErrorCode.INVARIANT)
    s = cfg.speech
    return f"{s.model}@{version}", {
        "language": s.language,
        "max_seconds": s.max_seconds,
        "max_chars": s.max_chars,
        "min_loudness": s.min_loudness,
    }


def version(conn: sqlite3.Connection, cfg: Config) -> str:
    key, s = settings(conn, cfg)
    return version_of(Kind.SPEECH, key, s)


class SpeechProducer:
    kind = Kind.SPEECH
    job_kind = JobKind.SPEECH

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        *,
        live: bool,
        transcribe: Callable[[bytes], list[str]] | None = None,
        to_wav: Callable[[str], bytes] | None = None,
        now: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self.conn = conn
        self.cfg = cfg
        self.instance = instance
        self.client = client
        self.live = live
        s = cfg.speech
        name = s.model
        ver = mstore.active_version(conn, name)
        if ver is None:
            raise ModelError(ErrorCode.INVARIANT)
        store = ModelStore(cfg.models.dir)
        self.manifest = store.get_manifest(name, ver)
        self.model_path = store.model_path(self.manifest)
        self.model_key, self.settings = settings(conn, cfg)
        self.max_chars = s.max_chars
        self.sample = s.dry_run_sample
        self.max_age_h = s.dry_run_max_age_h
        self._transcribe = transcribe
        self._to_wav = to_wav
        self._now = now or (lambda: dt.datetime.now(dt.UTC))
        self._night: window.Night | None = None
        self._ffmpeg = audio.ffmpeg_path()

    # -- which videos --------------------------------------------------------

    def todo(self, after: str, size: int, live: bool) -> list[str]:
        cond = (
            " AND NOT EXISTS (SELECT 1 FROM describe_state d WHERE d.instance = a.instance"
            " AND d.asset_id = a.asset_id AND d.kind = 'speech' AND (d.released = 1"
        )
        args: list[object] = [self.instance, after, utcnow()]
        if live:
            cond += " OR d.model = ?"
            args.append(self.model_key)
        cond += "))"
        # Held items are skipped before anything is downloaded, in every mode.
        cond += (
            " AND NOT EXISTS (SELECT 1 FROM safety_holds h WHERE h.instance = a.instance"
            " AND h.asset_id = a.asset_id)"
        )
        args.append(size)
        rows = self.conn.execute(
            "SELECT a.asset_id FROM assets a WHERE a.instance = ? AND a.type = 'video'"  # noqa: S608
            " AND a.asset_id > ? AND a.status != 'parked'"
            " AND (a.status != 'failed' OR a.next_retry IS NULL OR a.next_retry <= ?)"
            f"{cond} ORDER BY a.asset_id LIMIT ?",
            args,
        )
        return [r["asset_id"] for r in rows]

    def wav(self, asset_id: str) -> bytes:
        """Stream the playback video into ffmpeg; its sound comes back in memory."""
        if self._to_wav is not None:
            return self._to_wav(asset_id)
        s = self.cfg.speech
        assert self._ffmpeg is not None
        code, out = audio.run_piped(
            audio.ffmpeg_args(self._ffmpeg, s.max_seconds),
            lambda write: self.client.video_chunks(asset_id, max_bytes=s.max_bytes, sink=write),
            timeout=s.timeout_s,
            max_out=audio.MAX_WAV,
        )
        if code != 0 or not audio.pcm(out):
            # No sound track, or one ffmpeg can't read from a stream. Retrying
            # would give the same answer, so it counts as "no sound".
            return b""
        return out

    def read(self, asset_id: str, report: Report) -> list[str]:
        s = self.cfg.speech
        wav = self.wav(asset_id)
        if not audio.pcm(wav):
            report.add("videos_no_sound")
            return []
        report.add("videos_listened")
        if audio.loudness(wav) < s.min_loudness:
            report.add("videos_silent")
            return []
        if self._transcribe is not None:
            return self._transcribe(wav)
        return whisper.transcribe(
            s.whisper_cli,
            self.model_path,
            wav,
            language=s.language,
            threads=s.threads,
            timeout=s.timeout_s,
        )

    # -- the session: tools present, night window -----------------------------

    def begin(self, report: Report) -> PauseReason | None:
        s = self.cfg.speech
        pictures = self.conn.execute(
            "SELECT COUNT(*) FROM assets WHERE instance = ? AND type = 'image'", (self.instance,)
        ).fetchone()[0]
        if pictures:
            report.add("pictures_skipped", int(pictures))  # videos only
        if self._transcribe is None and not Path(s.whisper_cli).is_file():
            return PauseReason.WHISPER_MISSING
        if self._to_wav is None and self._ffmpeg is None:
            return PauseReason.WHISPER_MISSING
        if self.live:
            self._night = window.current(self._now(), s.window, s.timezone)
            if self._night is None:
                return PauseReason.NIGHT_WINDOW
        return None

    def check(self) -> None:
        if not is_on(self.conn, Kind.SPEECH):
            raise RailTripped(PauseReason.OPERATOR)
        if self.live and (self._night is None or not self._night.contains(self._now())):
            raise RailTripped(PauseReason.NIGHT_WINDOW)

    def finish(self) -> None:
        pass


SPEECH = Nightly(
    job_kind=JobKind.SPEECH,
    kind=Kind.SPEECH,
    nightly_key=NIGHTLY_KV,
    window=lambda c: (c.speech.window, c.speech.timezone, c.speech.dry_run_max_age_h),
    version=version,
    model_key=lambda conn, c: settings(conn, c)[0],
)


def tend(
    conn: sqlite3.Connection, cfg: Config, *, now: Callable[[], dt.datetime] | None = None
) -> int | None:
    from ..server_settings import effective

    return tend_kind(conn, effective(cfg, conn), SPEECH, now=now)


def run_speech_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    live: bool = False,
    job_id: int | None = None,
    transcribe: Callable[[bytes], list[str]] | None = None,
    to_wav: Callable[[str], bytes] | None = None,
    now: Callable[[], dt.datetime] | None = None,
    sleep: Any = None,
    clock: Any = None,
) -> tuple[int, JobResult]:
    p = SpeechProducer(
        conn, cfg, instance, client, live=live, transcribe=transcribe, to_wav=to_wav, now=now
    )
    return run_describe_job(
        conn, cfg, instance, client, p, live=live, job_id=job_id, sleep=sleep, clock=clock
    )
