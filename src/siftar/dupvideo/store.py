"""Duplicate videos: the searches, the groups found, and what the operator said.

A search has two steps, both started on the Rules page. The first only reads
Immich's list of videos, so the page can say how many videos would be read and
how much that is. The second reads them, compares them and offers groups of
videos that look the same.

"Same video" doesn't change anything in Immich. It adds the group to what the
duplicates rule works on (rules/job.py, through ``for_rules``), so it goes
through that job's dry run, ledger and undo. "Not the same" is remembered for
each two videos and neither offered nor grouped again.

Fingerprints and open groups are kept for ``KEEP`` after the search. "Same" and
"not the same" stay until the operator takes them back. All of it is ids and
numbers in this database, never in logs, reports, job params, audit rows or
what AI apps get.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import itertools
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..check import gate
from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..failures import SiftarError
from ..immich.client import VideoFacts
from ..instances import ensure_row
from ..jobs import JobKind, JobMode, JobState, create_job
from ..leave import store as leave
from ..tagging import safety
from ..tagging.scores import safety_flagged
from ..tagging.vocab import load_mapping
from .prints import VERSION

KEEP = _dt.timedelta(days=30)
LIST, READ = "list", "read"  # the job's two steps
OPEN, SAME = "open", "same"
_ACTIVE = "('pending', 'running', 'paused')"
_TIDIED = "dupvideo.tidied"
FACTS = ("asset_id", "file", "length", "size", "width", "height")


class DupRefused(Exception):  # noqa: N818
    """The page asked for something that can't be done now. ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__()
        self.code = code


# -- searching -----------------------------------------------------------------------


def basis(conn: sqlite3.Connection, cfg: Config, instance: str) -> str:
    """What a search goes by: the models (they clear a video), the leave-alone
    list, and how fingerprints are made."""
    body = [
        gate.fingerprint(conn, load_mapping(cfg.tagging.mapping)),
        leave.version(conn, instance),
        VERSION,
    ]
    return "dup-" + hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]


def start(conn: sqlite3.Connection, cfg: Config, instance: str, step: str) -> int:
    """Queue a step of a search. The groups of the last one stay until it is done."""
    try:
        goes_by = basis(conn, cfg, instance)
    except (OSError, ValueError):
        raise DupRefused("mapping_missing") from None
    with tx(conn):
        ensure_row(conn, instance)

    def free() -> None:
        if active(conn, instance) is not None:
            raise DupRefused("dups_busy")
        if step == READ:
            s = search(conn, instance)
            if s is None or s["code"] is not None or not current(conn, cfg, instance):
                raise DupRefused("dups_old")
        _audit(conn, f"dup_videos.{step}")

    return create_job(
        conn,
        JobKind.DUP_VIDEOS,
        JobMode.DRY_RUN,
        instance=instance,
        rules_version=goes_by,
        params={"step": step},
        check=free,
    )


def active(conn: sqlite3.Connection, instance: str) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT * FROM jobs WHERE kind = ? AND instance = ? AND state IN {_ACTIVE}"  # noqa: S608
        " ORDER BY id DESC LIMIT 1",
        (JobKind.DUP_VIDEOS.value, instance),
    ).fetchone()


def search(conn: sqlite3.Connection, instance: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM dup_searches WHERE instance = ?", (instance,)).fetchone()


def current(conn: sqlite3.Connection, cfg: Config, instance: str) -> bool:
    """False once the models or the leave-alone list changed since the search:
    what it found is then no longer shown."""
    s = search(conn, instance)
    if s is None or leave.unread(conn, instance):
        return False
    try:
        return bool(s["basis"] == basis(conn, cfg, instance))
    except (OSError, ValueError, SiftarError):
        return False


def _audit(conn: sqlite3.Connection, action: str) -> None:
    conn.execute("INSERT INTO audit(at, actor, action) VALUES (?, ?, ?)", (utcnow(), "api", action))


# -- groups --------------------------------------------------------------------------


def group_row(conn: sqlite3.Connection, group_id: int, state: str) -> sqlite3.Row:
    r = conn.execute(
        "SELECT * FROM dup_groups WHERE id = ? AND state = ?", (group_id, state)
    ).fetchone()
    if r is None:
        raise KeyError("no such group")
    return r


def items(conn: sqlite3.Connection, group_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM dup_group_items WHERE group_id = ? ORDER BY ord, asset_id", (group_id,)
    ).fetchall()


def _ids(conn: sqlite3.Connection, group_id: int) -> set[str]:
    return {r["asset_id"] for r in items(conn, group_id)}


def group_ids(conn: sqlite3.Connection, instance: str, state: str) -> list[int]:
    return [
        int(r["id"])
        for r in conn.execute(
            "SELECT id FROM dup_groups WHERE instance = ? AND state = ? ORDER BY id",
            (instance, state),
        )
    ]


def blocked(conn: sqlite3.Connection, instance: str, asset_id: str) -> bool:
    """Whether nothing may happen to this video now."""
    return (
        leave.listed(conn, instance, asset_id)
        or safety.held(conn, instance, asset_id)
        or safety_flagged(conn, instance, asset_id)
    )


def _may_offer(conn: sqlite3.Connection, instance: str, group_id: int, need: Any) -> bool:
    return all(gate.clear(conn, instance, a, need) for a in _ids(conn, group_id))


def apart_pairs(conn: sqlite3.Connection, instance: str) -> set[frozenset[str]]:
    return {
        frozenset((r["a"], r["b"]))
        for r in conn.execute("SELECT a, b FROM dup_apart WHERE instance = ?", (instance,))
    }


def has_apart(ids: Iterable[str], pairs: set[frozenset[str]]) -> bool:
    if not pairs:
        return False
    return any(frozenset(p) in pairs for p in itertools.combinations(sorted(ids), 2))


def add_group(conn: sqlite3.Connection, instance: str, state: str, rows: Iterable[Any]) -> int:
    """Call inside a transaction. ``rows``: the videos, the longest one first."""
    gid = int(
        conn.execute(
            "INSERT INTO dup_groups(instance, state, at) VALUES (?, ?, ?)",
            (instance, state, utcnow()),
        ).lastrowid
        or 0
    )
    conn.executemany(
        "INSERT INTO dup_group_items(group_id, asset_id, file, length, size, width, height, ord)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(gid, *(r[k] for k in FACTS), n) for n, r in enumerate(rows)],
    )
    return gid


def delete_group(conn: sqlite3.Connection, group_id: int) -> None:
    """Call inside a transaction."""
    conn.execute("DELETE FROM dup_group_items WHERE group_id = ?", (group_id,))
    conn.execute("DELETE FROM dup_groups WHERE id = ?", (group_id,))


def _offered(conn: sqlite3.Connection, cfg: Config, group_id: int) -> sqlite3.Row:
    """An open group, if it may still be shown. KeyError if not."""
    g = group_row(conn, group_id, OPEN)
    inst = g["instance"]
    if not current(conn, cfg, inst):
        raise DupRefused("dups_old")
    if not _recent(g["at"]) or not _may_offer(
        conn, inst, group_id, json.loads(search(conn, inst)["safety"])
    ):  # type: ignore[index]
        raise KeyError("no such group")
    return g


def say_same(conn: sqlite3.Connection, cfg: Config, group_id: int) -> str:
    """The duplicates rule may take this group. Returns the server's name."""
    with tx(conn):
        g = _offered(conn, cfg, group_id)
        inst = g["instance"]
        rows = {r["asset_id"]: r for r in items(conn, group_id)}
        for old in group_ids(conn, inst, SAME):
            before = {r["asset_id"]: r for r in items(conn, old)}
            if before.keys() & rows.keys():
                rows = before | rows
                delete_group(conn, old)
        if has_apart(rows, apart_pairs(conn, inst)):
            raise DupRefused("dups_apart")
        delete_group(conn, group_id)
        add_group(conn, inst, SAME, sorted(rows.values(), key=lambda r: -r["length"]))
        _audit(conn, "dup_videos.same")
    return str(inst)


def say_apart(conn: sqlite3.Connection, cfg: Config, group_id: int, only: str | None = None) -> str:
    """Not the same: none of them, or ``only`` this one of three or more."""
    with tx(conn):
        g = _offered(conn, cfg, group_id)
        inst = g["instance"]
        ids = sorted(_ids(conn, group_id))
        if only is not None and only not in ids:
            raise KeyError("no such video")
        alone = only is not None and len(ids) > 2
        now = utcnow()
        for a, b in itertools.combinations(ids, 2):
            if not alone or only in (a, b):
                conn.execute(
                    "INSERT OR IGNORE INTO dup_apart(instance, a, b, at) VALUES (?, ?, ?, ?)",
                    (inst, a, b, now),
                )
        if alone:
            conn.execute(
                "DELETE FROM dup_group_items WHERE group_id = ? AND asset_id = ?", (group_id, only)
            )
        else:
            delete_group(conn, group_id)
        _audit(conn, "dup_videos.apart")
    return str(inst)


def take_back(conn: sqlite3.Connection, group_id: int) -> str:
    """The duplicates rule no longer takes this group. A search finds it again."""
    with tx(conn):
        g = group_row(conn, group_id, SAME)
        delete_group(conn, group_id)
        _audit(conn, "dup_videos.back")
    return str(g["instance"])


def forget_apart(conn: sqlite3.Connection, instance: str) -> None:
    with tx(conn):
        conn.execute("DELETE FROM dup_apart WHERE instance = ?", (instance,))
        _audit(conn, "dup_videos.forget_apart")


def forget(conn: sqlite3.Connection, instance: str) -> None:
    """Delete the search, the fingerprints and the open groups."""
    with tx(conn):
        if active(conn, instance) is not None:
            raise DupRefused("dups_busy")
        _delete_search(conn, instance)
        _audit(conn, "dup_videos.forget")


def _delete_search(conn: sqlite3.Connection, instance: str) -> None:
    for gid in group_ids(conn, instance, OPEN):
        delete_group(conn, gid)
    conn.execute("DELETE FROM dup_videos WHERE instance = ?", (instance,))
    conn.execute("DELETE FROM dup_searches WHERE instance = ?", (instance,))


def changed_file(conn: sqlite3.Connection, instance: str, asset_id: str, file: str | None) -> None:
    """If its file isn't the one that was compared any more, what was found or
    said about it goes. Call inside a transaction."""
    for r in conn.execute(
        "SELECT g.id, i.file FROM dup_groups g JOIN dup_group_items i ON i.group_id = g.id"
        " WHERE g.instance = ? AND i.asset_id = ?",
        (instance, asset_id),
    ).fetchall():
        if r["file"] != file:
            delete_group(conn, r["id"])


# -- for the duplicates rule ------------------------------------------------------------


@dataclass
class Said:
    """What the operator said about a server's videos, as it was at one moment."""

    same: list[list[sqlite3.Row]]
    apart: set[frozenset[str]]

    def version(self) -> str | None:
        """Stands for it. None if there is no group for the rule."""
        if not self.same:
            return None
        same = sorted(sorted(r["asset_id"] for r in g) for g in self.same)
        apart = sorted(sorted(p) for p in self.apart)
        return hashlib.sha256(json.dumps([same, apart]).encode()).hexdigest()[:16]


def said(conn: sqlite3.Connection, instance: str) -> Said:
    # One reading: an answer given meanwhile is in all of it or in none.
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        return Said(
            [items(conn, g) for g in group_ids(conn, instance, SAME)],
            apart_pairs(conn, instance),
        )
    finally:
        if own:
            conn.execute("COMMIT")


def rule_version(conn: sqlite3.Connection, instance: str) -> str | None:
    return said(conn, instance).version()


@dataclass
class ForRules:
    """All duplicate groups the rules job goes by."""

    groups: list[list[str]]
    # Items of groups with one of the operator's in it -> place in a stack: a
    # favourite first, else the largest picture, then the largest file.
    rank: dict[str, int] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)
    version: str | None = None  # what the operator said that these groups stand for


def for_rules(
    conn: sqlite3.Connection,
    instance: str,
    immichs: list[list[str]],
    known: Iterable[str],
    look: Callable[[str], VideoFacts | None],
) -> ForRules:
    """Immich's duplicate groups, with the operator's added. Groups that share an
    item become one. Two videos that are not the same never end up in one: the
    operator's group is then left out, and so is one of Immich's that has both.

    ``look`` asks Immich about a video now (None: it is gone). Its answers can
    take a while, so what the operator says from now on isn't part of it."""
    out = ForRules([])
    now = said(conn, instance)
    apart = now.apart
    known = set(known)
    kept = [set(g) for g in immichs if not has_apart(g, apart)]
    out.counts["dup_said_apart"] = len(immichs) - len(kept)
    yours: list[set[str]] = []
    facts: dict[str, VideoFacts] = {}
    unchanged = []
    for rows in now.same:
        ids = set()
        for r in rows:
            f = look(r["asset_id"])
            if f is None or f.trashed or not f.shown or f.id not in known:
                continue
            if f.file != r["file"]:
                with tx(conn):
                    changed_file(conn, instance, f.id, f.file)
                out.counts["dup_video_changed"] += 1
                break
            facts[f.id] = f
            ids.add(f.id)
        else:
            unchanged.append(rows)
            if len(ids) >= 2:
                yours.append(ids)
    # Without the groups whose file changed: the operator's word was about another.
    out.version = Said(unchanged, apart).version()
    for g in yours:
        met = [k for k in kept if k & g]
        whole = g.union(*met)
        if has_apart(whole, apart):
            out.counts["dup_yours_left_out"] += 1
            continue
        kept = [k for k in kept if not k & g] + [whole]
        out.counts["dup_yours"] += 1
    for k in kept:
        ids = sorted(k)
        out.groups.append(ids)
        if any(k & g for g in yours):
            for a in ids:
                if a not in facts and (f := look(a)) is not None:
                    facts[a] = f
            best = sorted(ids, key=lambda a: _best_first(facts.get(a), a))
            out.rank.update({a: n for n, a in enumerate(best)})
    return out


def _best_first(f: VideoFacts | None, asset_id: str) -> tuple[Any, ...]:
    if f is None:
        return (1, 0, 0, 0, asset_id)
    return (0, not f.favorite, -(f.width or 0) * (f.height or 0), -(f.size or 0), asset_id)


# -- keeping ----------------------------------------------------------------------------


def _recent(at: str | None) -> bool:
    return at is not None and _dt.datetime.now(_dt.UTC) - _dt.datetime.fromisoformat(at) < KEEP


def tidy(conn: sqlite3.Connection) -> None:
    """The worker, between jobs: searches older than 30 days go, and so do videos
    that left Immich. An open group goes by its own age, so a newer search that
    didn't get to comparing doesn't keep it."""
    with tx(conn):
        for r in conn.execute("SELECT id, at FROM dup_groups WHERE state = ?", (OPEN,)).fetchall():
            if not _recent(r["at"]):
                delete_group(conn, r["id"])
    for r in conn.execute(
        "SELECT instance FROM dup_searches UNION SELECT DISTINCT instance FROM dup_videos"
        " UNION SELECT DISTINCT instance FROM dup_groups WHERE state = 'open'"
    ).fetchall():
        inst = r["instance"]
        done = search(conn, inst)
        last = conn.execute(
            "SELECT MAX(updated_at) FROM jobs WHERE kind = ? AND instance = ?",
            (JobKind.DUP_VIDEOS.value, inst),
        ).fetchone()[0]
        if active(conn, inst) is None and not (
            _recent(last) or (done is not None and _recent(done["at"]))
        ):
            with tx(conn):
                _delete_search(conn, inst)
    _drop_gone(conn)


def _drop_gone(conn: sqlite3.Connection) -> None:
    """The last finished library check didn't see them. Looked at once after each."""
    last = {
        r["instance"]: (int(r["id"]), r["created_at"])
        for r in conn.execute(
            "SELECT instance, MAX(id) AS id, created_at FROM jobs WHERE kind = ? AND state = ?"
            " GROUP BY instance",
            (JobKind.INVENTORY.value, JobState.DONE.value),
        )
    }
    done = json.dumps({k: v[0] for k, v in sorted(last.items())})
    if kv_get(conn, _TIDIED) == done:
        return
    gone = (
        "NOT EXISTS (SELECT 1 FROM assets x WHERE x.instance = ? AND x.asset_id = {}"
        " AND x.seen_at >= ?)"
    )
    # Named with their table: a bare asset_id would mean the one in assets.
    listed = gone.format("dup_videos.asset_id")
    grouped = gone.format("dup_group_items.asset_id")
    with tx(conn):
        for inst, (_, since) in last.items():
            conn.execute(
                f"DELETE FROM dup_videos WHERE instance = ? AND {listed}",  # noqa: S608
                (inst, inst, since),
            )
            conn.execute(
                "DELETE FROM dup_group_items WHERE group_id IN"  # noqa: S608
                f" (SELECT id FROM dup_groups WHERE instance = ?) AND {grouped}",
                (inst, inst, since),
            )
            conn.execute(
                "DELETE FROM dup_apart WHERE instance = ? AND"  # noqa: S608
                f" ({gone.format('a')} OR {gone.format('b')})",
                (inst, inst, since, inst, since),
            )
            for r in conn.execute(
                "SELECT id FROM dup_groups g WHERE instance = ? AND"
                " (SELECT COUNT(*) FROM dup_group_items WHERE group_id = g.id) < 2",
                (inst,),
            ).fetchall():
                delete_group(conn, r["id"])
        kv_set(conn, _TIDIED, done)


# -- what the page shows ------------------------------------------------------------------


def view(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    job = active(conn, instance)
    s = search(conn, instance)
    now = current(conn, cfg, instance)
    out: dict[str, Any] = {
        "instance": instance,
        "job": None
        if job is None
        else {
            "id": job["id"],
            "state": job["state"],
            "step": json.loads(job["params"] or "{}").get("step"),
        },
        "search": None,
        "current": now,
        "open": [],
        "same": [],
        "apart": int(
            conn.execute(
                "SELECT COUNT(*) FROM dup_apart WHERE instance = ?", (instance,)
            ).fetchone()[0]
        ),
    }
    if s is not None:
        out["search"] = {
            k: s[k] for k in ("at", "state", "code", "videos", "fetch", "bytes", "unsized")
        }
    if now and s is not None:
        need = json.loads(s["safety"])
        out["open"] = [
            _group(conn, g)
            for g in group_ids(conn, instance, OPEN)
            if _recent(group_row(conn, g, OPEN)["at"]) and _may_offer(conn, instance, g, need)
        ]
    for g in group_ids(conn, instance, SAME):
        if any(blocked(conn, instance, a) for a in _ids(conn, g)) or leave.unread(conn, instance):
            # The rule leaves it out whole. Why isn't said, and neither is which.
            out["same"].append({"id": g, "videos": [], "skipped": True})
        else:
            out["same"].append(_group(conn, g))
    return out


def _group(conn: sqlite3.Connection, group_id: int) -> dict[str, Any]:
    return {
        "id": group_id,
        "skipped": False,
        "videos": [
            {"id": r["asset_id"], **{k: r[k] for k in ("length", "size", "width", "height")}}
            for r in items(conn, group_id)
        ],
    }
