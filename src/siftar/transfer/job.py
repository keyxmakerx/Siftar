"""The transfer job: copy picked items from a source Immich to a target Immich.

A copy changes nothing on the source. A move does the same, then sends each
original to the source's trash once its copy on the target checks out (not
for live photos, whose moving part isn't copied), at most
``rails.destructive_cap`` a run. For each item:

1. Ask the target whether it already holds the same file (by checksum). If
   it does, the item is "already there" and is not copied again.
2. Download the original into one temporary file and check its SHA-1 against
   the checksum the source reports.
3. Upload it to the target with the same dates and favourite, then read the
   new asset's checksum back. A copy that doesn't match goes to the target's
   trash and the item fails.
4. Carry archive and star rating, and add the copy to the chosen
   Siftar-owned album on the target.
5. If asked to, put the original's Siftar tags on the copy (transfer/tags.py).
   Running the transfer again brings those tags up to date.

Locked-folder items, hidden items and files over the size limit are left
out and counted. Undo brings moved originals back from the source's trash,
then moves Siftar's copies to the target's trash.

A live run needs a recent dry run of the same transfer. It pauses before
the target's free space drops below ``min_free_bytes``, and after copying
``batch_bytes`` so the operator can look before it goes on.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

from ..config import Config
from ..db import tx, utcnow
from ..failures import AssetFault, ErrorCode, SiftarError
from ..health import CircuitBreaker
from ..immich.client import ImmichClient, SourceFile, UploadCheck
from ..instances import ensure_row, verify
from ..jobs import (
    JobKind,
    JobMode,
    JobResult,
    JobRunner,
    RunnerLimits,
    create_job,
    recent_dry_run,
)
from ..leave import guard as leave_guard
from ..ledger import Action, Change, record
from ..rails import KillSwitch, PauseReason, RailTripped, WriteBudget, WriteLimits
from .spec import TransferSpec, check_roles, under
from .tags import OLD, TagCarrier

MB = 1024 * 1024
ALBUM_KEY = "~transfer/"  # album_ids keys; "~" can never start a rule album title


class DryRunRequired(SiftarError):
    code = ErrorCode.DRY_RUN_REQUIRED


class _Both:
    """The runner waits on whichever server's breaker is open."""

    def __init__(self, a: CircuitBreaker, b: CircuitBreaker) -> None:
        self.a, self.b = a, b

    def ready(self) -> bool:
        return self.a.ready() and self.b.ready()

    def seconds_until_probe(self) -> float:
        return max(self.a.seconds_until_probe(), self.b.seconds_until_probe())


def _earlier(conn: sqlite3.Connection, job_id: int, asset_id: str) -> tuple[str, str] | None:
    """(state, target asset) if an earlier run of this job got as far as a checked copy."""
    row = conn.execute(
        "SELECT state, target_asset FROM transfers WHERE job_id = ? AND source_asset = ?",
        (job_id, asset_id),
    ).fetchone()
    if row is None or row["state"] not in ("copied", "linked", "moved"):
        return None
    return row["state"], row["target_asset"]


def _note(
    conn: sqlite3.Connection,
    job_id: int,
    spec: TransferSpec,
    asset_id: str,
    target_asset: str | None,
    state: str,
    checksum: str | None,
) -> None:
    conn.execute(
        "INSERT INTO transfers(job_id, source_instance, source_asset, target_instance,"
        " target_asset, state, checksum, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(job_id, source_asset) DO UPDATE SET target_asset = excluded.target_asset,"
        " state = excluded.state, checksum = excluded.checksum, updated_at = excluded.updated_at",
        (job_id, spec.source, asset_id, spec.target, target_asset, state, checksum, utcnow()),
    )


def run_transfer_job(
    conn: sqlite3.Connection,
    cfg: Config,
    spec: TransferSpec,
    source: ImmichClient,
    target: ImmichClient,
    *,
    live: bool = False,
    job_id: int | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    check_roles(cfg, spec)
    tc = cfg.transfer
    version = spec.version()
    with tx(conn):
        ensure_row(conn, spec.source)
        ensure_row(conn, spec.target)
    if job_id is None:
        if live and not recent_dry_run(
            conn,
            JobKind.TRANSFER,
            spec.target,
            version,
            tc.dry_run_max_age_h,
            also=(spec.source,),
        ):
            raise DryRunRequired()
        job_id = create_job(
            conn,
            JobKind.TRANSFER,
            JobMode.LIVE if live else JobMode.DRY_RUN,
            instance=spec.target,
            rules_version=version,
            params=spec.params(),
        )

    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    space = {"free": 0, "copied": 0}

    def before_batch() -> None:
        verify(conn, spec.source, source)
        verify(conn, spec.target, target)
        space["free"] = target.free_bytes()

    def probe() -> None:
        source.ping()
        target.ping()

    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=_Both(source.breaker, target.breaker),  # type: ignore[arg-type]
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=before_batch,
        probe=probe,
        **kwargs,
    )
    budget = WriteBudget(
        WriteLimits(
            per_minute=cfg.rails.writes_per_minute,
            per_run=cfg.rails.max_writes_per_run,
            tags_per_asset=cfg.rails.max_tags_per_asset,
        ),
        **kwargs,
    )
    rep = runner.report

    for name, one in ((spec.source, source), (spec.target, target)):
        # Each item is looked at before it is copied (source_file asks).
        reason = leave_guard.begin(conn, name, one, runner, whole=False, shown=live)
        if reason is not None:
            return job_id, runner.pause(reason)

    tag_ids: list[str] = []
    parent = cfg.siftar.parent_tag
    known: dict[str, str] = {}
    carrier: TagCarrier | None = None
    if spec.tags or spec.carry:
        try:
            known = runner.guard(lambda: source.tags_under(parent))
            if spec.carry:
                carrier = TagCarrier(
                    conn, spec, source, target, parent, known, job_id, live, rep, budget
                )
                runner.guard(carrier.begin)
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)
    if spec.tags:
        for t in spec.tags:
            tid = known.get(f"{parent}/{t}")
            if tid is None:
                rep.add("tags_not_on_source")
            else:
                tag_ids.append(tid)
        if not tag_ids or (spec.match == "all" and len(tag_ids) < len(spec.tags)):
            # Nothing can match.
            return job_id, runner.run(lambda c: ([], None), lambda a, b: None)

    if not live:
        try:
            free = runner.guard(target.free_bytes)
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)
        rep.add("target_free_megabytes", free // MB)

    checks: dict[str, UploadCheck] = {}
    size = cfg.siftar.batch_size

    def wanted(items: list) -> list:  # noqa: ANN001
        pick = [a for a in items if a.type.lower() in ("image", "video") and a.checksum]
        rep.add("other_types_skipped", len(items) - len(pick))
        return pick

    # One search finds what has all of its tags. For any of them there is one
    # search per tag, one after the other, and an item counts in the first that
    # finds it. The cursor starts with the search's number.
    searches: list[list[str] | None] = [tag_ids or None]
    if spec.match == "any" and tag_ids:
        searches = [[t] for t in tag_ids]
    names = {i: path for path, i in known.items()}
    turn: dict[str, int] = {}

    def found_before(asset_id: str) -> bool:
        n = turn.get(asset_id, 0)
        if n == 0:
            return False
        on = [names[t] for t in source.asset_tags(asset_id)[1] if t in names]
        return any(under(tag, names[t]) for t in tag_ids[:n] for tag in on)

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        n, start = 0, cursor
        if len(searches) > 1 and cursor:
            head, _, rest = cursor.partition(":")
            n, start = int(head), rest or None
        pages = source.iter_assets(
            page_size=size, start=start, album_id=spec.album, tag_ids=searches[n]
        )
        items, token = next(pages)
        if len(searches) > 1:
            if token is not None:
                token = f"{n}:{token}"
            elif n + 1 < len(searches):
                token = f"{n + 1}:"
        pick = wanted(items)
        turn.clear()
        turn.update({a.id: n for a in pick})
        checks.clear()
        checks.update(target.upload_check([(a.id, a.checksum or "") for a in pick]))
        return [a.id for a in pick], token

    def snapshot() -> None:
        """Move mode: write down every picked item before trashing any of them.

        Trashing originals shifts the source's search pages, so a live move
        works from this fixed list instead. It is written in one go, so a
        failed listing leaves nothing behind and the next start lists again.
        """
        have = conn.execute("SELECT 1 FROM transfers WHERE job_id = ? LIMIT 1", (job_id,))
        if have.fetchone():
            return
        picked = {}
        for tags in searches:
            for items, _ in source.iter_assets(page_size=size, album_id=spec.album, tag_ids=tags):
                picked.update({a.id: a for a in wanted(items)})
        with tx(conn):
            for a in picked.values():
                _note(conn, job_id, spec, a.id, None, "picked", a.checksum)

    def fetch_listed(cursor: str | None) -> tuple[list[str], str | None]:
        rows = conn.execute(
            "SELECT source_asset, checksum FROM transfers WHERE job_id = ?"
            " AND source_asset > ? ORDER BY source_asset LIMIT ?",
            (job_id, cursor or "", size),
        ).fetchall()
        checks.clear()
        ask = [(r[0], r[1]) for r in rows if r[1]]
        if ask:
            checks.update(target.upload_check(ask))
        ids = [r[0] for r in rows]
        return ids, (ids[-1] if len(ids) == size else None)

    def album_id(batch: int) -> str | None:
        if spec.into is None:
            return None
        key = ALBUM_KEY + spec.into
        row = conn.execute(
            "SELECT album_id FROM album_ids WHERE instance = ? AND value = ?", (spec.target, key)
        ).fetchone()
        if row is not None and row["album_id"] in target.album_ids():
            return row["album_id"]
        aid = target.create_album(spec.into)
        now = utcnow()
        with tx(conn):
            conn.execute(
                "INSERT INTO album_ids(instance, value, album_id, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(instance, value) DO UPDATE SET album_id = excluded.album_id",
                (spec.target, key, aid, now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO owned(instance, kind, object_id, job_id, created_at)"
                " VALUES (?, 'album', ?, ?, ?)",
                (spec.target, aid, job_id, now),
            )
            record(conn, job_id, batch, Change(spec.target, None, Action.ALBUM_CREATE, aid))
        rep.add("albums_created")
        return aid

    album: dict[str, str | None] = {}

    def into_album(asset_id: str, copy_id: str, batch: int) -> None:
        if spec.into is None:
            return
        if "id" not in album:
            album["id"] = album_id(batch)
        aid = album["id"] or ""
        if aid in target.album_ids(copy_id):
            return
        with tx(conn):
            target.add_to_album(aid, copy_id)
            record(
                conn,
                job_id,
                batch,
                Change(spec.target, copy_id, Action.ALBUM_ADD, aid, before=False, after=True),
            )
        rep.add("album_adds")

    moving = spec.mode == "move"
    retired = {"n": 0}

    def retire(asset_id: str, copy_id: str, src: SourceFile, batch: int) -> None:
        """Move mode: the original goes to the source's trash, once its copy checks out."""
        if not moving:
            return
        if src.has_motion_part:
            rep.add("kept_on_source_motion")  # its moving part wasn't copied
            return
        if not live:
            rep.add("to_move")
            return
        copy = target.asset(copy_id)
        if copy.isTrashed or copy.checksum != src.checksum:
            rep.add("kept_on_source_unchecked")
            return
        with tx(conn):
            source.trash([asset_id])
            record(
                conn,
                job_id,
                batch,
                Change(spec.source, asset_id, Action.ASSET_RETIRE, copy_id),
            )
            _note(conn, job_id, spec, asset_id, copy_id, "moved", src.checksum)
        retired["n"] += 1
        rep.add("moved")

    def carry(asset_id: str, copy_id: str | None, batch: int) -> None:
        if carrier is not None:
            carrier.bring(asset_id, copy_id, batch)

    def work(asset_id: str, batch: int) -> None:
        if found_before(asset_id):
            return
        rep.add("picked")
        if live and moving and retired["n"] >= cfg.rails.destructive_cap:
            raise RailTripped(PauseReason.DESTRUCTIVE_CAP)
        before = _earlier(conn, job_id, asset_id) if live else None
        if before is not None:
            state, copy_id = before
            if state == "moved" or not moving:
                rep.add("done_before")
                return
            # Copied in an earlier run that paused before the original was moved.
            retire(asset_id, copy_id, source.source_file(asset_id), batch)
            return
        src = source.source_file(asset_id)
        if src.visibility == "locked":
            rep.add("locked_skipped")  # locked-folder items never leave the source
            return
        if src.visibility == "hidden":
            rep.add("hidden_skipped")
            return
        chk = checks.get(asset_id)
        if chk is not None and not chk.accept:
            if chk.trashed or not chk.existing:
                rep.add("in_target_trash")
                return
            rep.add("already_there")
            if live:
                with tx(conn):
                    _note(conn, job_id, spec, asset_id, chk.existing, "linked", None)
                into_album(asset_id, chk.existing, batch)
            carry(asset_id, chk.existing, batch)
            retire(asset_id, chk.existing, src, batch)
            return
        if src.size is not None and src.size > tc.max_file_bytes:
            rep.add("too_large_skipped")
            return
        if src.has_motion_part:
            rep.add("motion_parts_not_carried")
        need = src.size or 0
        rep.add("to_copy")
        rep.add("megabytes_to_copy", -(-need // MB))
        if not live:
            carry(asset_id, None, batch)
            retire(asset_id, "", src, batch)
            return

        if space["free"] - need < tc.min_free_bytes:
            raise RailTripped(PauseReason.TARGET_SPACE)
        if space["copied"] and space["copied"] + need > tc.batch_bytes:
            raise RailTripped(PauseReason.RUN_CAP)
        budget.acquire()
        tmp_dir = tc.tmp_dir or Path(cfg.siftar.data_dir) / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(dir=tmp_dir, prefix="xfer-")
        os.close(fd)
        tmp = Path(name)
        try:
            got, digest = source.original_to(asset_id, tmp, max_bytes=tc.max_file_bytes)
            if digest != src.checksum:
                raise AssetFault(ErrorCode.CHECKSUM)
            copy_id, duplicate = target.upload(src, tmp)
        finally:
            tmp.unlink(missing_ok=True)

        if duplicate:
            # Someone uploaded the same file since the check; it's theirs, not a copy.
            rep.add("already_there")
            with tx(conn):
                _note(conn, job_id, spec, asset_id, copy_id, "linked", None)
            into_album(asset_id, copy_id, batch)
            carry(asset_id, copy_id, batch)
            retire(asset_id, copy_id, src, batch)
            return
        with tx(conn):
            record(
                conn,
                job_id,
                batch,
                Change(
                    spec.target,
                    copy_id,
                    Action.ASSET_UPLOAD,
                    asset_id,
                    before=None,
                    after={"source": spec.source},
                ),
            )
            _note(conn, job_id, spec, asset_id, copy_id, "checking", src.checksum)
        if target.asset(copy_id).checksum != src.checksum:
            with tx(conn):
                target.trash([copy_id])
                record(
                    conn, job_id, batch, Change(spec.target, copy_id, Action.ASSET_TRASH, asset_id)
                )
                _note(conn, job_id, spec, asset_id, None, "mismatch", src.checksum)
            raise AssetFault(ErrorCode.CHECKSUM)
        space["free"] -= got
        space["copied"] += got

        carried = 0
        if src.visibility == "archive":
            target.update_asset(copy_id, visibility="archive")
            carried += 1
        if src.rating:
            target.update_asset(copy_id, rating=src.rating)
            carried += 1
        into_album(asset_id, copy_id, batch)
        carry(asset_id, copy_id, batch)
        with tx(conn):
            _note(conn, job_id, spec, asset_id, copy_id, "copied", src.checksum)
        rep.add("copied")
        rep.add("megabytes_copied", -(-got // MB))
        rep.add("details_carried", carried + (1 if src.favorite else 0))
        retire(asset_id, copy_id, src, batch)

    if live and spec.mode == "move":
        try:
            runner.guard(snapshot)
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)

        def left(c: str | None) -> int:
            if (c or "").startswith(OLD):
                return 0
            row = conn.execute(
                "SELECT COUNT(*) FROM transfers WHERE job_id = ? AND source_asset > ?",
                (job_id, c or ""),
            ).fetchone()
            return int(row[0])

        if carrier is not None:
            return job_id, runner.run(
                carrier.after(fetch_listed, size), carrier.or_old(work), remaining=left
            )
        return job_id, runner.run(fetch_listed, work, remaining=left)
    if carrier is not None:
        return job_id, runner.run(carrier.after(fetch, size), carrier.or_old(work))
    return job_id, runner.run(fetch, work)
