"""Correcting tags from the Photos page: take wrong ones off, add missing ones.

The preview is worked out by the web service from the database, as a finished
dry run, so it is there at once. The operator writes it for real like any other,
and the worker's job then goes by exactly the items and tags it showed.

* Only Siftar's own tags come off. One the operator gave in Immich is never
  taken off, and is never claimed as Siftar's when a correction names it.
* Only a tag Siftar knows can be added, never one that points at a minor.
* An item needs the same clearance as its picture (check/gate.py): not stopped,
  not on the leave-alone list, and scored by the child-safety models. That is
  checked for the preview and again right before the write.
* An item whose tags changed since the preview is left out.

What was corrected is remembered (photos/marks.py), also where Immich needed no
change.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ..ai import marks as effective_tags
from ..check import gate
from ..config import Config
from ..db import tx, utcnow
from ..failures import ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import verify
from ..inventory import seen_since
from ..jobs import (
    JobKind,
    JobMode,
    JobResult,
    JobRunner,
    JobState,
    RunnerLimits,
    create_job,
    dismiss,
    job_row,
)
from ..leave import guard as leave_guard
from ..leave import store as leave
from ..ledger import Action, Change, Entry, entries, record
from ..rails import KillSwitch, PauseReason, RailTripped, WriteBudget, WriteLimits
from ..tagging import layer as tag_layer
from ..tagging import registry, safety
from ..tagging.scores import safety_flagged
from ..tagging.vocab import load_mapping
from ..undo import ONLY
from . import index, marks

MAX_ITEMS = 1000  # in one run
MAX_TAGS = 20  # named in one correction


class FixRefused(Exception):  # noqa: N818 - an answer for the page, not a fault
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def known(conn: sqlite3.Connection, cfg: Config, instance: str) -> set[str]:
    """Tags that can be added, without the parent tag."""
    layer = tag_layer.load(conn)
    head = cfg.siftar.parent_tag + "/"
    out = {p[len(head) :] for p in registry.cached(conn, instance) if p.startswith(head)}
    try:
        out |= {r.tag for r in load_mapping(cfg.tagging.mapping).labels}
    except (OSError, ValueError):
        pass
    # A tag that is part of another one is written as that one, and the parts of
    # a path (Immich lists "Scene" beside "Scene/Beach") aren't tags of an item.
    out = {layer.tag(t) for t in out}
    return {t for t in out if "/" in t and not safety.indicates_minor(t)}


# -- the preview (web service) ---------------------------------------------------------


def _why_not(conn: sqlite3.Connection, instance: str, asset_id: str, need: Any) -> str | None:
    """Why an item can't be corrected, as the count it goes in."""
    if safety.held(conn, instance, asset_id):
        return "assets_safety_skipped"
    if leave.listed(conn, instance, asset_id):
        return "assets_left_alone"
    ok = gate.by_scores(conn, instance, asset_id, need)
    if ok is None:
        return "left_out_not_checked"
    return None if ok else "assets_safety_skipped"


def preview(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    changes: Mapping[str, tuple[Iterable[str], Iterable[str]]],
) -> dict[str, Any]:
    """Work out what corrections would do. ``changes``: item -> tags to put on,
    tags to take off. Returns the finished dry run and its counts."""
    if len(changes) > MAX_ITEMS:
        raise FixRefused("fix_too_many")
    need = index.current(conn, cfg, instance)
    if need is None or leave.unread(conn, instance):
        raise FixRefused("fix_not_now")
    may = known(conn, cfg, instance)
    ids = registry.cached(conn, instance)
    head = cfg.siftar.parent_tag + "/"
    since = seen_since(conn, instance)
    counts: Counter[str] = Counter()
    rows = []
    for asset_id in sorted(changes):
        add, remove = (set(x) for x in changes[asset_id])
        if add & remove or len(add | remove) > MAX_TAGS or not add <= may:
            raise FixRefused("fix_tag_unknown")
        here = conn.execute(
            "SELECT 1 FROM assets WHERE instance = ? AND asset_id = ? AND seen_at >= ?",
            (instance, asset_id, since),
        ).fetchone()
        why = "left_out_changed_since" if here is None else None
        why = why or _why_not(conn, instance, asset_id, need)
        if why is not None:
            counts[why] += 1
            continue
        have = effective_tags.effective(conn, instance, asset_id).get(asset_id, set())
        off = {t for t in remove if ids.get(head + t) in have}
        new = {t for t in add if ids.get(head + t) not in have}
        if len(have) - len(off) + len(new) > cfg.rails.max_tags_per_asset:
            counts["tags_dropped_by_limit"] += len(new)
            new = set()
        if not off and not new:
            counts["assets_unchanged"] += 1
            continue
        counts["assets_changed"] += 1
        counts["tags_added"] += len(new)
        counts["tags_removed"] += len(off)
        body = {"on": sorted(head + t for t in new), "off": sorted(head + t for t in off)}
        rows.append((asset_id, json.dumps(body), json.dumps(sorted(have))))
    if not rows:
        raise FixRefused("fix_nothing")
    now = utcnow()
    with tx(conn):
        # The preview before, if it was never written, is of no use any more.
        for r in conn.execute(
            "SELECT id FROM jobs d WHERE kind = ? AND mode = ? AND instance = ?"
            " AND dismissed_at IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM jobs w WHERE w.from_job = d.id)",
            (JobKind.FIX.value, JobMode.DRY_RUN.value, instance),
        ).fetchall():
            dismiss(conn, r["id"], True)
        cur = conn.execute(
            "INSERT INTO jobs(kind, instance, mode, state, counters, params, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, '{}', ?, ?)",
            (
                JobKind.FIX.value,
                instance,
                JobMode.DRY_RUN.value,
                JobState.DONE.value,
                json.dumps(counts, sort_keys=True),
                now,
                now,
            ),
        )
        job_id = int(cur.lastrowid or 0)
        conn.executemany(
            "INSERT INTO photo_fix_items(job_id, asset_id, changes, had) VALUES (?, ?, ?, ?)",
            [(job_id, *r) for r in rows],
        )
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', 'create.fix', ?)",
            (now, job_id),
        )
    return {"job": job_id, "counts": dict(counts)}


# -- the real run (worker) -----------------------------------------------------------------


def run_fix_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    live: bool,
    job_id: int,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    source = job_row(conn, job_id)["from_job"]
    if not live or source is None:
        raise SiftarError(ErrorCode.INVARIANT)  # the web service makes the previews
    kwargs = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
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
    reason = leave_guard.begin(conn, instance, client, runner, whole=False, shown=True)
    if reason is not None:
        return job_id, runner.pause(reason)
    if index.current(conn, cfg, instance) is None:
        # Another model or mapping: who may be corrected isn't known for a moment.
        return job_id, runner.pause(PauseReason.RULES_CHANGED)
    if job_row(conn, job_id)["batch"] == 0:
        parent = cfg.siftar.parent_tag
        try:
            runner.guard(lambda: registry.sync(conn, client, instance, parent))
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)
    budget = WriteBudget(
        WriteLimits(
            per_minute=cfg.rails.writes_per_minute,
            per_run=cfg.rails.max_writes_per_run,
            tags_per_asset=cfg.rails.max_tags_per_asset,
        ),
        **kwargs,
    )
    size = cfg.siftar.batch_size
    rep = runner.report

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        ids = [
            r["asset_id"]
            for r in conn.execute(
                "SELECT asset_id FROM photo_fix_items WHERE job_id = ? AND asset_id > ?"
                " ORDER BY asset_id LIMIT ?",
                (source, cursor or "", size),
            )
        ]
        return ids, (ids[-1] if len(ids) == size else None)

    def remaining(cursor: str | None) -> int:
        row = conn.execute(
            "SELECT COUNT(*) FROM photo_fix_items WHERE job_id = ? AND asset_id > ?",
            (source, cursor or ""),
        ).fetchone()
        return int(row[0])

    def put(asset_id: str, batch: int, tag: str, on: bool, there: bool) -> None:
        action = Action.YOU_TAG_ADD if on else Action.YOU_TAG_REMOVE
        record(conn, job_id, batch, Change(instance, asset_id, action, tag, there, on))

    def work(asset_id: str, batch: int) -> None:
        row = conn.execute(
            "SELECT changes, had FROM photo_fix_items WHERE job_id = ? AND asset_id = ?",
            (source, asset_id),
        ).fetchone()
        change = json.loads(row["changes"])
        # A fresh look: who is on it, and whether it is on the list by now.
        leave_guard.look(client, asset_id)
        need = index.current(conn, cfg, instance)
        if need is None:
            raise RailTripped(PauseReason.RULES_CHANGED)
        why = _why_not(conn, instance, asset_id, need)
        if why is not None:
            rep.add(why)
            return
        have = effective_tags.effective(conn, instance, asset_id).get(asset_id, set())
        begun = conn.execute(
            "SELECT 1 FROM ledger WHERE job_id = ? AND asset_id = ? LIMIT 1", (job_id, asset_id)
        ).fetchone()
        if begun is None and sorted(have) != json.loads(row["had"]):
            rep.add("left_out_changed_since")
            return
        budget.acquire()
        ids, made = registry.ensure(
            conn, client, instance, change["on"], job_id=job_id, batch=batch
        )
        rep.add("tags_created", made)
        cached = registry.cached(conn, instance)
        _, present = client.asset_tags(asset_id)
        new = sorted(set(ids.values()) - have)
        # There already, and not from Siftar: the operator's own. Not claimed.
        rep.add("tags_already_present", len(set(new) & present))
        new = [t for t in new if t not in present]
        off = sorted({cached[p] for p in change["off"] if p in cached} & have)
        if new:
            with tx(conn):
                client.add_tags(asset_id, new)
                for t in new:
                    put(asset_id, batch, t, True, False)
            rep.add("tags_added", len(new))
        for t in off:
            there = t in present
            with tx(conn):
                if there:
                    client.remove_tag(asset_id, t)
                put(asset_id, batch, t, False, there)
            rep.add("tags_removed" if there else "tags_gone_already")
        rep.add("assets_changed" if new or off or begun else "assets_unchanged")

    return job_id, runner.run(fetch, work, remaining=remaining)


# -- what was corrected, and undoing one -----------------------------------------------------


def standing(conn: sqlite3.Connection, instance: str) -> list[dict[str, Any]]:
    """The corrections that hold now, newest first: ledger id, item, tag id, on."""
    last: dict[tuple[str, str], dict[str, Any]] = {}
    hold = marks.read(conn, instance)
    for r in conn.execute(
        "SELECT l.id, l.job_id, l.asset_id, l.target, l.action, l.at FROM ledger l"
        " JOIN jobs j ON j.id = l.job_id WHERE l.instance = ? AND l.undone_by IS NULL"
        " AND j.kind != 'undo' AND l.action IN (?, ?) ORDER BY l.id",
        (instance, *(a.value for a in marks.ACTIONS)),
    ):
        last[(r["asset_id"], r["target"])] = dict(r)
    out = [
        {
            "id": r["id"],
            "job": r["job_id"],
            "asset": a,
            "tag": t,
            "on": r["action"] == Action.YOU_TAG_ADD.value,
            "at": r["at"],
        }
        for (a, t), r in last.items()
        if t in hold.get(a, {})
    ]
    return sorted(out, key=lambda x: -int(x["id"]))


def _entry(conn: sqlite3.Connection, instance: str, entry_id: int) -> Entry:
    row = conn.execute(
        "SELECT job_id FROM ledger WHERE id = ? AND instance = ? AND undone_by IS NULL",
        (entry_id, instance),
    ).fetchone()
    found = [e for e in entries(conn, row["job_id"]) if e.id == entry_id] if row else []
    if not found or found[0].action not in marks.ACTIONS:
        raise FixRefused("fix_gone")
    return found[0]


def undo_one(
    conn: sqlite3.Connection, instance: str, entry_id: int, *, live: bool
) -> dict[str, Any]:
    """Undo one correction. Without ``live`` only say what would happen: the tag
    comes "back", comes "off", or "stays" as it is in Immich."""
    e = _entry(conn, instance, entry_id)
    if not any(x["id"] == entry_id for x in standing(conn, instance)):
        raise FixRefused("fix_gone")  # corrected again since
    asset_id, tag = e.asset_id or "", e.target or ""
    back = tag in marks.tags_without(conn, instance, asset_id, {entry_id})
    added = e.action is Action.YOU_TAG_ADD
    says = "stays" if e.before == e.after or back == added else "back" if back else "off"
    if says == "back" and (
        safety.held(conn, instance, asset_id) or safety_flagged(conn, instance, asset_id)
    ):
        raise FixRefused("fix_gone")
    if not live:
        return {"says": says}
    waiting = defaultdict(set)
    for r in conn.execute(
        "SELECT params FROM jobs WHERE kind = ? AND state IN (?, ?)",
        (JobKind.UNDO.value, JobState.PENDING.value, JobState.RUNNING.value),
    ):
        p = json.loads(r["params"] or "{}")
        waiting[p.get("target")].add(p.get(ONLY))
    if str(entry_id) in waiting[e.job_id]:
        raise FixRefused("fix_under_way")
    job = create_job(
        conn,
        JobKind.UNDO,
        JobMode.LIVE,
        instance=instance,
        params={"target": e.job_id, ONLY: str(entry_id)},
    )
    with tx(conn):
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', 'undo.live', ?)",
            (utcnow(), job),
        )
    return {"says": says, "job": job}
