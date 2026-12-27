"""What the signed-in Photos page gets: items with their tags, and failures.

Everything here is about single items, so it goes to the page and nowhere
else. An item the child-safety check stops, or one on the leave-alone list, is
only ever part of a count: no id, no link, no tags.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .. import steps
from ..ai.marks import effective
from ..check import gate
from ..config import Config
from ..db import tx, utcnow
from ..inventory import seen_since
from ..jobs import AssetStatus, JobKind, JobMode, JobState, create_job
from ..leave import store as leave
from ..models import store as mstore
from ..tagging import registry, safety
from . import fix, index, marks, pics
from .index import State, over

PAGE = 48
FAILED_PAGE = 8  # of each reason
LOW, FAIR = 0.25, 0.65  # up to this far above its cutoff: not very sure, fairly sure
NO_TAGS = "none"
KINDS = ("image", "video")
MAX_RETRY = 5000


class PhotosRefused(Exception):  # noqa: N818 - an answer for the page, not a fault
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class _Item:
    id: str
    type: str
    taken_at: str
    state: State


class Shelf:
    """Which tags each item has, for one web service. Reading the whole record
    of changes takes a moment, so it is kept until something was added to it."""

    def __init__(self) -> None:
        self._had: dict[tuple[str, str], tuple[tuple[Any, ...], dict[str, set[str]]]] = {}

    def tags(self, conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, set[str]]:
        """Item -> ids of the tags Siftar has on it."""
        last = conn.execute("SELECT MAX(id) FROM ledger").fetchone()[0]
        undone = conn.execute("SELECT COUNT(*) FROM ledger WHERE undone_by IS NOT NULL").fetchone()[
            0
        ]
        now = (last, undone, seen_since(conn, instance))
        key = (str(cfg.db_path), instance)
        had = self._had.get(key)
        if had is None or had[0] != now:
            had = (now, effective(conn, instance))
            self._had[key] = had
        return had[1]


def _items(conn: sqlite3.Connection, instance: str) -> tuple[dict[str, _Item], dict[str, int]]:
    """The items that may be listed, and how many of the others there are."""
    out: dict[str, _Item] = {}
    kept_back = alone = 0
    for r in conn.execute(
        "SELECT p.asset_id, p.state, a.type, a.taken_at,"
        " EXISTS (SELECT 1 FROM safety_holds h WHERE h.instance = p.instance"
        "   AND h.asset_id = p.asset_id) OR EXISTS (SELECT 1 FROM under_18 u"
        "   WHERE u.instance = p.instance AND u.asset_id = p.asset_id) AS held,"
        " EXISTS (SELECT 1 FROM leave_alone_items l WHERE l.instance = p.instance"
        "   AND l.asset_id = p.asset_id) AS listed"
        " FROM photo_items p JOIN assets a ON a.instance = p.instance AND a.asset_id = p.asset_id"
        " WHERE p.instance = ? AND a.seen_at >= ?",
        (instance, seen_since(conn, instance)),
    ):
        if r["held"] or r["state"] == State.STOPPED.value:
            kept_back += 1
        elif r["listed"]:
            alone += 1
        else:
            out[r["asset_id"]] = _Item(
                r["asset_id"], r["type"], r["taken_at"] or "", State(r["state"])
            )
    return out, {"safety": kept_back, "left_alone": alone}


def _tag_names(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, str]:
    """Tag id -> its path without the parent tag."""
    head = cfg.siftar.parent_tag + "/"
    return {
        i: p[len(head) :] for i, p in registry.reverse(conn, instance).items() if p.startswith(head)
    }


def listing(
    conn: sqlite3.Connection,
    cfg: Config,
    shelf: Shelf,
    instance: str,
    *,
    tag: str | None = None,
    kind: str | None = None,
    sort: str = "unsure",
    page: int = 0,
) -> dict[str, Any]:
    """One page of items. ``tag``: only those with it, ``NO_TAGS`` for those
    without any; None for every item with a tag."""
    out: dict[str, Any] = {
        "page": 0,
        "pages": 0,
        "total": 0,
        "items": [],
        "tags": [],
        "hidden": {"safety": 0, "left_alone": 0},
        "no_tags": 0,
        "tagged": 0,
        "failed": failed_count(conn, cfg, instance),
        "pictures": pics.trouble(conn, cfg, instance),
        "size": PAGE,
        "behind": 0,
        "can_add": [],
        "corrected": len(fix.standing(conn, instance)),
        "busy": writing(conn, instance),
    }
    if leave.unread(conn, instance):
        # The list changed: nothing is shown until the worker has read it.
        return {**out, "state": "leave_unread"}
    if index.basis(conn, instance) is None:
        return {**out, "state": "sorting"}
    out["behind"] = _behind(conn, instance)
    items, out["hidden"] = _items(conn, instance)
    names = _tag_names(conn, cfg, instance)
    out["can_add"] = sorted(fix.known(conn, cfg, instance))
    have = {
        a: {names[t] for t in ids if t in names}
        for a, ids in shelf.tags(conn, cfg, instance).items()
        if a in items
    }
    if kind in KINDS:
        items = {a: i for a, i in items.items() if i.type == kind}
    counts = Counter(t for a in items for t in have.get(a, ()))
    out["tags"] = [{"tag": t, "items": n} for t, n in sorted(counts.items())]
    out["tagged"] = sum(1 for a in items if have.get(a))
    out["no_tags"] = len(items) - out["tagged"]
    if tag == NO_TAGS:
        picked = [a for a in items if not have.get(a)]
    elif tag is not None:
        picked = [a for a in items if tag in have.get(a, ())]
    else:
        picked = [a for a in items if have.get(a)]
    # Newest first, and in the same order every time.
    picked.sort()
    picked.sort(key=lambda a: items[a].taken_at, reverse=True)
    if sort == "unsure" and tag != NO_TAGS:
        least = _least_sure(conn, instance, tag, have)
        picked.sort(key=lambda a: least.get(a, 2.0))  # not known: last
    out["total"] = len(picked)
    out["pages"] = -(-len(picked) // PAGE)
    out["page"] = page = max(0, min(page, out["pages"] - 1))
    need = _need(conn, instance)
    for a in picked[page * PAGE : (page + 1) * PAGE]:
        got = one(conn, instance, items[a].type, a, have.get(a, set()), need)
        if got is not None:
            on, _ = marks.of(conn, instance, a)
            mine = {names[t] for t in on if t in names}
            for t in got["tags"]:
                t["yours"] = t["tag"] in mine
            out["items"].append(got)
    out["state"] = "ok" if items or out["hidden"]["safety"] else "nothing"
    return out


def everything(
    conn: sqlite3.Connection,
    cfg: Config,
    shelf: Shelf,
    instance: str,
    tag: str,
    kind: str | None = None,
    *,
    add: Iterable[str] = (),
    remove: Iterable[str] = (),
) -> list[str]:
    """The listed items with a tag that a correction would change. Newest first."""
    if leave.unread(conn, instance) or index.basis(conn, instance) is None:
        return []
    names = _tag_names(conn, cfg, instance)
    ids = {i for i, p in names.items() if p == tag}
    new, off = set(add), set(remove)
    items, _ = _items(conn, instance)
    out = sorted(
        a
        for a, have in shelf.tags(conn, cfg, instance).items()
        if a in items
        and items[a].state is State.CLEAR
        and have & ids
        and (kind is None or items[a].type == kind)
        and ((on := {names[t] for t in have if t in names}) & off or new - on)
    )
    return sorted(out, key=lambda a: items[a].taken_at, reverse=True)


def corrections(
    conn: sqlite3.Connection, cfg: Config, instance: str, page: int = 0
) -> dict[str, Any]:
    """What the operator corrected and still holds, newest first, and the jobs
    under way. Items that may not be listed are only counted."""
    rows = [] if leave.unread(conn, instance) else fix.standing(conn, instance)
    names = _tag_names(conn, cfg, instance)
    may: dict[str, bool] = {}
    for r in rows:
        if r["asset"] not in may:
            may[r["asset"]] = _may_list(conn, instance, r["asset"])
    shown = [r for r in rows if may[r["asset"]] and r["tag"] in names]
    pages = -(-len(shown) // PAGE)
    page = max(0, min(page, pages - 1))
    out = []
    for r in shown[page * PAGE : (page + 1) * PAGE]:
        a = conn.execute(
            "SELECT type FROM assets WHERE instance = ? AND asset_id = ?", (instance, r["asset"])
        ).fetchone()
        out.append(
            {
                "id": r["id"],
                "item": r["asset"],
                "type": a["type"] if a is not None else "image",
                "tag": names[r["tag"]],
                "on": r["on"],
                "at": r["at"],
            }
        )
    return {
        "page": page,
        "pages": pages,
        "total": len(shown),
        "hidden": len(rows) - len(shown),
        "items": out,
        "size": PAGE,
        "failed": failed_count(conn, cfg, instance),
        "busy": writing(conn, instance),
    }


def writing(conn: sqlite3.Connection, instance: str) -> dict[str, Any] | None:
    """The correction (or the undo of one) that runs or waits, if there is one."""
    r = conn.execute(
        "SELECT id, state FROM jobs WHERE instance = ? AND state IN (?, ?, ?) AND mode = 'live'"
        " AND (kind = ? OR (kind = ? AND json_extract(params, '$.only') IS NOT NULL))"
        " ORDER BY id LIMIT 1",
        (
            instance,
            JobState.PENDING.value,
            JobState.RUNNING.value,
            JobState.PAUSED.value,
            JobKind.FIX.value,
            JobKind.UNDO.value,
        ),
    ).fetchone()
    return None if r is None else {"job": r["id"], "state": r["state"]}


def _behind(conn: sqlite3.Connection, instance: str) -> int:
    """How many scored items the worker still has to sort in."""
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT asset_id FROM scores WHERE instance = ?"
            " EXCEPT SELECT asset_id FROM photo_items WHERE instance = ?)",
            (instance, instance),
        ).fetchone()[0]
    )


def _need(conn: sqlite3.Connection, instance: str) -> dict[str, str]:
    doc = index.basis(conn, instance)
    return dict(doc["need"] or {}) if doc is not None else {}


def one(
    conn: sqlite3.Connection,
    instance: str,
    kind: str,
    asset_id: str,
    tags: set[str],
    need: dict[str, str],
) -> dict[str, Any] | None:
    """An item for the page, checked again right now. None: it may not be listed."""
    if safety.held(conn, instance, asset_id) or leave.listed(conn, instance, asset_id):
        return None
    ok = gate.by_scores(conn, instance, asset_id, need)
    if ok is False:
        return None
    sure = {
        r["tag"]: (r["score"], r["cutoff"])
        for r in conn.execute(
            "SELECT tag, score, cutoff FROM photo_sure WHERE instance = ? AND asset_id = ?",
            (instance, asset_id),
        )
    }
    return {
        "id": asset_id,
        "type": kind,
        "checked": bool(ok),  # by every child-safety model
        "tags": [
            {
                "tag": t,
                "score": round(sure[t][0], 2) if t in sure else None,
                "sure": _level(*sure[t]) if t in sure else None,
            }
            for t in sorted(tags)
        ],
    }


def _level(score: float, cutoff: float) -> str:
    far = over(score, cutoff)
    return "low" if far < LOW else "fair" if far < FAIR else "high"


def _least_sure(
    conn: sqlite3.Connection, instance: str, tag: str | None, have: dict[str, set[str]]
) -> dict[str, float]:
    """Item -> how sure the models are of ``tag``, or of its weakest tag."""
    sql = "SELECT asset_id, tag, score, cutoff FROM photo_sure WHERE instance = ?"
    args = [instance]
    if tag is not None:
        sql += " AND tag = ?"
        args.append(tag)
    out: dict[str, float] = {}
    for r in conn.execute(sql, args):
        a = r["asset_id"]
        if r["tag"] in have.get(a, ()):
            out[a] = min(out.get(a, 2.0), over(r["score"], r["cutoff"]))
    return out


# -- what couldn't be read -----------------------------------------------------------------


def _lookers(conn: sqlite3.Connection, cfg: Config) -> dict[str, tuple[str, bool, bool]]:
    """Models whose look at an item matters here: name -> (version, only hears
    sound, only looks at some styles). From the worker's note (steps.py)."""
    m = steps._mapping(cfg)
    names = dict(steps._versions(conn, m)) if m is not None else {}
    out = {}
    for name, d in steps._noted(conn)["models"].items():
        if d["version"] != mstore.active_version(conn, name):
            continue
        if name in names or d.get("safety"):
            out[name] = (str(d["version"]), bool(d["sound"]), bool(d["styles"]))
    return out


_UNSCORED = (
    "NOT EXISTS (SELECT 1 FROM scores s WHERE s.instance = a.instance AND s.asset_id = a.asset_id"
)


def _failed(conn: sqlite3.Connection, cfg: Config, instance: str) -> tuple[list[sqlite3.Row], int]:
    """Items set aside, or that failed and that a model still hasn't looked at. An
    item keeps "failed" after a later try worked, so the scores say which are
    left. The second value counts those that may not be listed."""
    missing = [f"{_UNSCORED})"]
    args: list[Any] = []
    for name, (version, sound, styles) in sorted(_lookers(conn, cfg).items()):
        if styles:
            continue  # it may not be meant for this one
        only = "a.type = 'video' AND " if sound else ""
        missing.append(f"({only}{_UNSCORED} AND s.model = ? AND s.model_version = ?))")
        args += [name, version]
    rows = conn.execute(
        "SELECT a.* FROM assets a WHERE a.instance = ? AND a.seen_at >= ?"  # noqa: S608
        f" AND (a.status = 'parked' OR (a.status = 'failed' AND ({' OR '.join(missing)})))"
        " ORDER BY a.taken_at DESC, a.asset_id",
        (instance, seen_since(conn, instance), *args),
    ).fetchall()
    unread = leave.unread(conn, instance)
    may = [r for r in rows if not unread and _may_list(conn, instance, r["asset_id"])]
    return may, len(rows) - len(may)


def _may_list(conn: sqlite3.Connection, instance: str, asset_id: str) -> bool:
    return not (
        safety.held(conn, instance, asset_id)
        or leave.listed(conn, instance, asset_id)
        or gate.by_scores(conn, instance, asset_id, {}) is False
    )


def failed_count(conn: sqlite3.Connection, cfg: Config, instance: str) -> int:
    return len(_failed(conn, cfg, instance)[0])


def failures(
    conn: sqlite3.Connection, cfg: Config, instance: str, *, code: str | None = None, page: int = 0
) -> dict[str, Any]:
    """Items that couldn't be read, by reason. ``code``: a page of that reason."""
    rows, hidden = _failed(conn, cfg, instance)
    groups: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        groups[str(r["error_code"] or "unknown")].append(r)
    now = utcnow()
    look = _lookers(conn, cfg)
    left = {r["asset_id"] for r in rows if _todo(conn, instance, r, look)}

    def item(r: sqlite3.Row) -> dict[str, Any]:
        at = r["next_retry"]
        return {
            "id": r["asset_id"],
            "type": r["type"],
            "tries": r["tries"],
            "looked": r["asset_id"] not in left,
            "gave_up": r["status"] == AssetStatus.PARKED.value,
            "next": at if at is not None and at > now else None,
        }

    out = []
    for c, got in sorted(groups.items(), key=lambda g: (-len(g[1]), g[0])):
        at = max(0, min(page, (len(got) - 1) // FAILED_PAGE)) if c == code else 0
        out.append(
            {
                "code": c,
                "items": len(got),
                "page": at,
                "pages": -(-len(got) // FAILED_PAGE),
                "list": [item(r) for r in got[at * FAILED_PAGE : (at + 1) * FAILED_PAGE]],
            }
        )
    return {
        "total": len(rows),
        "unseen": len(left),
        "hidden": hidden,
        "reasons": out,
        "looking": _looking(conn, instance),
        "corrected": len(fix.standing(conn, instance)),
        "size": FAILED_PAGE,
    }


def _looking(conn: sqlite3.Connection, instance: str) -> int:
    """Look jobs that run or wait here."""
    row = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE instance = ? AND kind = ? AND state IN (?, ?)",
        (instance, JobKind.SCORE.value, JobState.PENDING.value, JobState.RUNNING.value),
    ).fetchone()
    return int(row[0])


def retry(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    *,
    asset_ids: list[str] | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    """Look at failed items again: the ones named, those with one reason, or all.
    Items stopped for safety or left alone stay as they are. Nothing is
    written to Immich."""
    rows, _ = _failed(conn, cfg, instance)
    if asset_ids is not None:
        want = set(asset_ids)
        rows = [r for r in rows if r["asset_id"] in want]
    elif code is not None:
        rows = [r for r in rows if str(r["error_code"] or "unknown") == code]
    rows = rows[:MAX_RETRY]
    if not rows:
        raise PhotosRefused("nothing_to_retry")
    look = _lookers(conn, cfg)
    todo = [_todo(conn, instance, r, look) for r in rows]
    models = sorted(set().union(*todo))
    with tx(conn):
        conn.executemany(
            "UPDATE assets SET status = 'new', tries = 0, next_retry = NULL, error_class = NULL,"
            " error_code = NULL WHERE instance = ? AND asset_id = ?",
            [(instance, r["asset_id"]) for r in rows],
        )
        waits = {
            json.loads(r["params"] or "{}").get("model")
            for r in conn.execute(
                "SELECT params FROM jobs WHERE instance = ? AND kind = ? AND state = ?",
                (instance, JobKind.SCORE.value, JobState.PENDING.value),
            )
        }
        conn.execute(
            "INSERT INTO audit(at, actor, action) VALUES (?, 'api', 'photos.retry')", (utcnow(),)
        )
    jobs = [
        create_job(conn, JobKind.SCORE, JobMode.DRY_RUN, instance=instance, params={"model": name})
        for name in models
        if name not in waits
    ]
    # The rest failed in another kind of job, which takes them along when it next runs.
    return {"items": len(rows), "looks": sum(bool(t) for t in todo), "jobs": jobs}


def _todo(
    conn: sqlite3.Connection,
    instance: str,
    row: sqlite3.Row,
    look: dict[str, tuple[str, bool, bool]],
) -> set[str]:
    """The models that still have to look at an item."""
    return {
        name
        for name, (version, sound, _) in look.items()
        if (not sound or row["type"] == "video") and not _has(conn, instance, row, name, version)
    }


def _has(
    conn: sqlite3.Connection, instance: str, row: sqlite3.Row, model: str, version: str
) -> bool:
    got = conn.execute(
        "SELECT 1 FROM scores WHERE instance = ? AND asset_id = ? AND model = ?"
        " AND model_version = ?",
        (instance, row["asset_id"], model, version),
    ).fetchone()
    return got is not None
