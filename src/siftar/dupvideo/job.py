"""The worker's side of duplicate videos. It writes nothing to Immich.

Step ``list`` goes through Immich's list of videos, which gives their length
and size without touching a file. A video is taken if it passes the child-safety
check of the accuracy check (check/gate.py), isn't on the leave-alone list, and
some other one's length fits. It ends with how many videos would be read.

Step ``read`` streams each of those from Immich into the RAM disk that scoring
uses too, one at a time, makes its fingerprint (prints.py) and deletes it. Then
it compares them (compare.py) and saves the groups. Fingerprints are kept, so
a search that was stopped goes on with the rest, and a later one only reads
what is new.

Params and report hold numbers only.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path

from ..check import gate
from ..config import Config
from ..db import tx, utcnow
from ..failures import AssetFault, AuthFault, ErrorCode, SiftarError
from ..immich.client import ImmichClient, VideoFacts
from ..instances import verify
from ..jobs import JobResult, JobRunner, RunnerLimits, job_row
from ..leave import guard as leave_guard
from ..rails import KillSwitch, PauseReason
from ..scoring.video import _one_video, duration, ffmpeg_paths
from ..tagging import safety
from ..tagging.job import model_versions
from ..tagging.vocab import load_mapping
from . import compare, prints, store

PAGE = 250
LISTED = "l:"  # the cursor once the whole list was read
COMPARE = "c:"  # ... and once every video was read
PREFIX = "siftar-dup-"  # of the folder a video is held in


def run_dup_videos_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    *,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    kw = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
    row = job_row(conn, job_id)
    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
        probe=client.ping,
        **kw,
    )
    reason = leave_guard.begin(conn, instance, client, runner)
    if reason is not None:
        return job_id, runner.pause(reason)
    try:
        now = store.basis(conn, cfg, instance)
        versions = model_versions(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        raise SiftarError(ErrorCode.MAPPING) from None
    if now != row["rules_version"]:
        return job_id, runner.pause(PauseReason.RULES_CHANGED)
    need = gate.safety_set(cfg, versions)
    step = json.loads(row["params"] or "{}").get("step")
    cls = _List if step == store.LIST else _Read
    part = cls(conn, cfg, instance, client, runner, job_id, need, now)
    return job_id, runner.run(part.fetch, part.work, remaining=part.remaining)


class _Part:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        runner: JobRunner,
        job_id: int,
        need: dict[str, str] | None,
        basis: str,
    ) -> None:
        self.conn, self.cfg, self.instance = conn, cfg, instance
        self.client, self.runner, self.job_id = client, runner, job_id
        self.need, self.basis = need, basis

    def _clear(self, asset_id: str) -> bool:
        return gate.clear(self.conn, self.instance, asset_id, self.need or {})

    def _may_read(self, asset_id: str) -> bool:
        """The child-safety check and the leave-alone list, and counted if not."""
        if self._clear(asset_id):
            return True
        left = safety.left_alone(self.conn, self.instance, asset_id)
        self.runner.report.add("assets_left_alone" if left else "videos_kept_back_for_safety")
        return False

    def _looked(self, asset_id: str) -> bool:
        """Every child-safety model has looked at it."""
        have = {
            (r["model"], r["model_version"])
            for r in self.conn.execute(
                "SELECT model, model_version FROM scores WHERE instance = ? AND asset_id = ?",
                (self.instance, asset_id),
            )
        }
        return set((self.need or {}).items()) <= have


class _List(_Part):
    page: dict[str, VideoFacts]

    def remaining(self, cursor: str | None) -> int | None:
        return None  # Immich doesn't say how many there are

    def fetch(self, cursor: str | None) -> tuple[list[str], str | None]:
        if self.need is None:
            self._save(code="no_safety_model")
            return [], None
        if cursor == LISTED:
            self._finish()
            return [], None
        found, after = self.client.videos(page_size=PAGE, start=cursor)
        self.page = {v.id: v for v in found}
        return list(self.page), after or LISTED

    def work(self, asset_id: str, batch: int) -> None:
        v = self.page[asset_id]
        add = self.runner.report.add
        if v.trashed or not v.shown:
            add("videos_passed_over")  # locked, or the moving part of a live photo
            return
        known = self.conn.execute(
            "SELECT 1 FROM assets WHERE instance = ? AND asset_id = ?", (self.instance, asset_id)
        ).fetchone()
        if known is None:
            add("videos_not_known_yet")
            return
        if not self._looked(asset_id):
            add("videos_waiting_for_a_look")
            return
        if not self._may_read(asset_id):
            return
        if v.length is None:
            add("videos_without_length")
            return
        if v.length < prints.MIN_S:
            add("videos_too_short")
            return
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO dup_videos(instance, asset_id, file, length, size, width, height,"
                " seen_job) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(instance, asset_id) DO UPDATE SET"
                "   print = CASE WHEN dup_videos.file = excluded.file THEN print END,"
                "   file = excluded.file, length = excluded.length, size = excluded.size,"
                "   width = excluded.width, height = excluded.height, seen_job = excluded.seen_job",
                (
                    self.instance,
                    v.id,
                    v.file,
                    v.length,
                    v.size,
                    v.width,
                    v.height,
                    self.job_id,
                ),
            )
            store.changed_file(self.conn, self.instance, v.id, v.file)
        add("videos_listed")

    def _finish(self) -> None:
        with tx(self.conn):
            self.conn.execute(
                "DELETE FROM dup_videos WHERE instance = ? AND seen_job != ?",
                (self.instance, self.job_id),
            )
            # Made by a Siftar that made them another way: read again.
            self.conn.execute(
                "UPDATE dup_videos SET print = NULL"
                " WHERE instance = ? AND substr(print, 1, 1) != ?",
                (self.instance, bytes([prints.VERSION])),
            )
            rows = self.conn.execute(
                "SELECT asset_id, length FROM dup_videos WHERE instance = ? ORDER BY asset_id",
                (self.instance,),
            ).fetchall()
            fits = compare.partners([r["length"] for r in rows])
            self.conn.executemany(
                "UPDATE dup_videos SET take = ? WHERE instance = ? AND asset_id = ?",
                [
                    (int(yes), self.instance, r["asset_id"])
                    for r, yes in zip(rows, fits, strict=True)
                ],
            )
        self.runner.report.add("videos_of_no_fitting_length", len(rows) - sum(fits))
        self._save()

    def _save(self, code: str | None = None) -> None:
        n = self.conn.execute(
            "SELECT COUNT(*) AS videos, SUM(print IS NULL) AS fetch,"
            " SUM(CASE WHEN print IS NULL THEN COALESCE(size, 0) END) AS bytes,"
            " SUM(print IS NULL AND size IS NULL) AS unsized"
            " FROM dup_videos WHERE instance = ? AND take = 1",
            (self.instance,),
        ).fetchone()
        with tx(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO dup_searches(instance, job_id, state, code, basis,"
                " safety, videos, fetch, bytes, unsized, at)"
                " VALUES (?, ?, 'listed', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.instance,
                    self.job_id,
                    code,
                    self.basis,
                    json.dumps(self.need or {}, sort_keys=True),
                    n["videos"],
                    n["fetch"] or 0,
                    n["bytes"] or 0,
                    n["unsized"] or 0,
                    utcnow(),
                ),
            )
        if code is None:
            self.runner.report.add("videos_to_read", n["fetch"] or 0)


class _Read(_Part):
    def _left(self, after: str, size: int) -> list[str]:
        return [
            r["asset_id"]
            for r in self.conn.execute(
                "SELECT asset_id FROM dup_videos WHERE instance = ? AND take = 1"
                " AND print IS NULL AND asset_id > ? ORDER BY asset_id LIMIT ?",
                (self.instance, after, size),
            )
        ]

    def remaining(self, cursor: str | None) -> int:
        if cursor == COMPARE:
            return 0
        return len(self._left(cursor or "", -1))

    def fetch(self, cursor: str | None) -> tuple[list[str], str | None]:
        if cursor is None:
            clear_folder(self.cfg)
        if cursor == COMPARE:
            self._compare()
            return [], None
        size = self.cfg.siftar.batch_size
        ids = self._left(cursor or "", size)
        return ids, (ids[-1] if len(ids) == size else COMPARE)

    def work(self, asset_id: str, batch: int) -> None:
        add = self.runner.report.add
        row = self.conn.execute(
            "SELECT * FROM dup_videos WHERE instance = ? AND asset_id = ?",
            (self.instance, asset_id),
        ).fetchone()
        if row is None:
            return
        leave_guard.look(self.client, asset_id)  # noted, so the next line sees it
        if not self._may_read(asset_id):
            return
        now = self.client.video_facts(asset_id)
        if now.trashed or not now.shown or now.file != row["file"]:
            add("videos_changed_since")
            return
        try:
            length, got = self._print(asset_id)
        except AssetFault as exc:
            add("videos_too_big" if exc.code is ErrorCode.TOO_LARGE else "videos_unreadable")
            return
        with tx(self.conn):
            self.conn.execute(
                "UPDATE dup_videos SET print = ?, length = ? WHERE instance = ? AND asset_id = ?",
                (got.pack(), length, self.instance, asset_id),
            )
        add("videos_read")

    def _print(self, asset_id: str) -> tuple[float, prints.Print]:
        tools = ffmpeg_paths()
        if tools is None:
            raise FileNotFoundError("ffmpeg")
        ffmpeg, ffprobe = tools
        limit = self.cfg.timeouts.video_extract_s
        with _held(self.cfg) as path:
            self.client.video_to(asset_id, path, max_bytes=self.cfg.video.max_bytes)
            length = duration(ffprobe, path, limit)
            if length > self.cfg.video.max_duration_s:
                raise AssetFault(ErrorCode.TOO_LARGE)
            return length, prints.read(
                ffmpeg, path, length, timeout=limit, between=self.runner.check
            )

    # -- comparing ---------------------------------------------------------------------

    def _compare(self) -> None:
        add = self.runner.report.add
        with self.runner.paced() as between:
            rows = []
            videos = []
            for n, r in enumerate(
                self.conn.execute(
                    "SELECT * FROM dup_videos WHERE instance = ? AND take = 1"
                    " AND print IS NOT NULL ORDER BY asset_id",
                    (self.instance,),
                ).fetchall()
            ):
                if n % 200 == 0:
                    between()
                # A lot can have happened since it was read.
                if self._clear(r["asset_id"]):
                    rows.append(r)
                    videos.append(compare.Video(r["length"], prints.unpack(r["print"])))
            found, loops = compare.pairs(videos, between=between)
            found = self._still(rows, found, between)
        apart = store.apart_pairs(self.conn, self.instance)
        ids = [r["asset_id"] for r in rows]
        made = compare.groups(
            [r["length"] for r in rows],
            found,
            lambda a, b: frozenset((ids[a], ids[b])) in apart,
        )
        with tx(self.conn):
            for g in store.group_ids(self.conn, self.instance, store.OPEN):
                store.delete_group(self.conn, g)
            same = [
                {r["asset_id"] for r in store.items(self.conn, g)}
                for g in store.group_ids(self.conn, self.instance, store.SAME)
            ]
            new = [g for g in made if not any({ids[i] for i in g} <= s for s in same)]
            for g in new:
                store.add_group(self.conn, self.instance, store.OPEN, [rows[i] for i in g])
            self.conn.execute(
                "UPDATE dup_searches SET state = 'done', job_id = ?, at = ? WHERE instance = ?",
                (self.job_id, utcnow(), self.instance),
            )
        add("videos_compared", len(rows))
        add("videos_that_repeat", len(loops))
        add("dup_video_groups", len(new))

    def _still(self, rows, found, between) -> list[tuple[int, int]]:  # noqa: ANN001
        """The pairs without those Immich lists as duplicates itself, those in one
        stack already, and videos that changed or went."""
        facts: dict[int, VideoFacts | None] = {}
        for i in sorted({i for pair in found for i in pair}):
            between()
            facts[i] = now(self.client, rows[i]["asset_id"], rows[i]["file"])
        lists: dict[str, set[int]] = {}
        if found:
            try:
                for n, g in enumerate(self.client.duplicates()):
                    for a in g:
                        lists.setdefault(a, set()).add(n)
            except AuthFault:
                self.runner.report.add("immich_list_not_allowed")
        out = []
        for a, b in found:
            x, y = facts[a], facts[b]
            if x is None or y is None:
                continue
            if lists.get(x.id, set()) & lists.get(y.id, set()):
                self.runner.report.add("dup_pairs_immich_has")
            elif x.stack is not None and x.stack == y.stack:
                self.runner.report.add("dup_pairs_stacked")
            else:
                out.append((a, b))
        return out


def now(client: ImmichClient, asset_id: str, file: str | None) -> VideoFacts | None:
    """What Immich says about a video, or None if it went or is another file."""
    try:
        f = client.video_facts(asset_id)
    except AssetFault:
        return None
    return None if f.trashed or not f.shown or f.file != file else f


# -- the RAM disk ------------------------------------------------------------------------


def _root(cfg: Config) -> Path:
    return Path(cfg.video.tmp_dir or tempfile.gettempdir())


@contextlib.contextmanager
def _held(cfg: Config) -> Iterator[Path]:
    """A place for one video. It is deleted on the way out, whatever happened."""
    with (
        _one_video,
        tempfile.TemporaryDirectory(prefix=PREFIX, dir=cfg.video.tmp_dir) as tmp,
    ):
        os.chmod(tmp, 0o700)
        yield Path(tmp) / "v"


def clear_folder(cfg: Config) -> None:
    """A worker that was killed can't clean up: do it before the next video."""
    for left in _root(cfg).glob(PREFIX + "*"):
        shutil.rmtree(left, ignore_errors=True)
