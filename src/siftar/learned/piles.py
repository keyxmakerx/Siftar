"""Piles of look-alike photos without tags ("What am I missing?").

A search (find.py, the worker's side) groups the photos that no tag covers.
The operator looks at a few of a pile's photos on the marking screen (a round
of answers.py) and gives the pile a name. That makes an ordinary own tag, with
the pile's photos as its examples. Nothing here writes to Immich, and the tag
is only written after the usual dry run.

Photos the child-safety check stopped or hasn't cleared, and those on the
leave-alone list, are left out before anything is grouped (check/gate.py), and
again at every later step.

Piles are ids and numbers in this database only: they are never in logs,
reports, job params, audit rows or what AI apps get. A search and its piles
are kept for ``KEEP`` or until the next one. Piles marked as not useful are
remembered, so that the same ones aren't offered again, until ``forget``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sqlite3
from typing import Any

from ..check import gate
from ..config import Config
from ..db import kv_get, kv_set, tx
from ..instances import ensure_row
from ..jobs import JobKind, JobMode, JobState, create_job
from ..leave import store as leave
from ..tagging.vocab import load_mapping
from . import answers, embed
from . import store as lstore
from .answers import AnswersRefused

KEEP = _dt.timedelta(days=30)
FIND = "find"  # the job's step that searches. The other one fills a round.
MOST = (0, 2)  # tags a photo may have: none at all, or at most two
_ACTIVE = "('pending', 'running', 'paused')"
_TIDIED = "piles.tidied"  # the last finished library check that was gone by


# -- searching ----------------------------------------------------------------------


def basis(conn: sqlite3.Connection, cfg: Config, instance: str, most: int) -> str:
    """What a search goes by. It is only continued if this is unchanged: the tag
    rules, the models, Immich's picture model and the leave-alone list."""
    from ..tagging.job import tag_rules_version

    path = cfg.tagging.mapping
    body = [
        tag_rules_version(conn, path, instance),
        gate.fingerprint(conn, load_mapping(path)),
        embed.clip_key(cfg.routing.clip_model),
        leave.version(conn, instance),
        most,
    ]
    return "pls-" + hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]


def start(conn: sqlite3.Connection, cfg: Config, instance: str, most: int) -> int:
    """Queue a search. The piles of the last one stay until it is done."""
    if most not in MOST:
        raise AnswersRefused("invalid")
    if not embed.available(cfg, instance):
        raise AnswersRefused("ml_missing")
    try:
        goes_by = basis(conn, cfg, instance, most)
    except (OSError, ValueError):
        raise AnswersRefused("mapping_missing") from None
    with tx(conn):
        ensure_row(conn, instance)

    def free() -> None:
        if _finding(conn, instance) is not None:
            raise AnswersRefused("piles_busy")
        lstore._audit(conn, "piles.find")

    return create_job(
        conn,
        JobKind.PILES,
        JobMode.DRY_RUN,
        instance=instance,
        rules_version=goes_by,
        params={"step": FIND, "most": most},
        check=free,
    )


def _finding(conn: sqlite3.Connection, instance: str) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT * FROM jobs WHERE kind = ? AND instance = ? AND state IN {_ACTIVE}"  # noqa: S608
        " AND json_extract(params, '$.step') = ? ORDER BY id DESC LIMIT 1",
        (JobKind.PILES.value, instance, FIND),
    ).fetchone()


def _search(conn: sqlite3.Connection, instance: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM pile_searches WHERE instance = ?", (instance,)).fetchone()


def _recent(at: str | None) -> bool:
    return at is not None and _dt.datetime.now(_dt.UTC) - _dt.datetime.fromisoformat(at) < KEEP


def live(conn: sqlite3.Connection, instance: str) -> bool:
    """Whether a search still needs the embeddings: one that is under way, or one
    that finished or was stopped part way in the last 30 days."""
    done = _search(conn, instance)
    return (done is not None and _recent(done["at"])) or _begun(conn, instance)


def _begun(conn: sqlite3.Connection, instance: str) -> bool:
    """A search is under way, or was stopped part way in the last 30 days."""
    if _finding(conn, instance) is not None:
        return True
    begun = conn.execute(
        "SELECT 1 FROM pile_candidates WHERE instance = ? LIMIT 1", (instance,)
    ).fetchone()
    if begun is None:
        return False
    last = conn.execute(
        "SELECT MAX(updated_at) FROM jobs WHERE kind = ? AND instance = ?"
        " AND json_extract(params, '$.step') = ?",
        (JobKind.PILES.value, instance, FIND),
    ).fetchone()[0]
    return _recent(last)


def current(conn: sqlite3.Connection, cfg: Config, instance: str) -> bool:
    """False once the models, Immich's picture model or the leave-alone list
    changed since the search: its piles are then no longer shown."""
    s = _search(conn, instance)
    if s is None or leave.unread(conn, instance) or s["list"] != leave.version(conn, instance):
        return False
    try:
        now = gate.fingerprint(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        return False
    return s["models"] == now and s["clip"] == embed.clip_key(cfg.routing.clip_model)


# -- one pile -------------------------------------------------------------------------


def pile_row(conn: sqlite3.Connection, pile_id: int) -> sqlite3.Row:
    r = conn.execute("SELECT * FROM piles WHERE id = ?", (pile_id,)).fetchone()
    if r is None:
        raise KeyError("no such pile")
    return r


def _size(conn: sqlite3.Connection, pile: sqlite3.Row) -> int:
    """Its photos, without those held or listed since it was found."""
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM pile_items i WHERE i.pile_id = ? AND i.close = 0"
            " AND NOT EXISTS (SELECT 1 FROM leave_alone_items l"
            "   WHERE l.instance = ? AND l.asset_id = i.asset_id)"
            " AND NOT EXISTS (SELECT 1 FROM under_18 u"
            "   WHERE u.instance = ? AND u.asset_id = i.asset_id)"
            " AND NOT EXISTS (SELECT 1 FROM safety_holds h"
            "   WHERE h.instance = ? AND h.asset_id = i.asset_id)",
            (pile["id"], *[pile["instance"]] * 3),
        ).fetchone()[0]
    )


def about(conn: sqlite3.Connection, pile_id: int) -> dict[str, Any]:
    p = pile_row(conn, pile_id)
    said = {
        r["answer"]: int(r["n"])
        for r in conn.execute(
            "SELECT answer, COUNT(*) AS n FROM pile_items WHERE pile_id = ?"
            " AND answer IS NOT NULL GROUP BY answer",
            (pile_id,),
        )
    }
    return {
        "id": p["id"],
        "number": p["number"],
        "photos": _size(conn, p),
        "yes": said.get("yes", 0),
        "no": said.get("no", 0),
        "unsure": said.get("unsure", 0),
    }


def _usable(conn: sqlite3.Connection, cfg: Config, pile_id: int) -> sqlite3.Row:
    p = pile_row(conn, pile_id)
    if p["hidden"]:
        raise KeyError("no such pile")
    if not current(conn, cfg, p["instance"]):
        raise AnswersRefused("piles_old")
    return p


def look(conn: sqlite3.Connection, cfg: Config, pile_id: int) -> tuple[int, int]:
    """A round about a pile, and the worker job that fills it. Returns (round, job)."""
    answers._folder(cfg)
    p = _usable(conn, cfg, pile_id)
    answers.tidy(conn, cfg)
    with tx(conn):
        if answers.open_round(conn) is not None:
            raise AnswersRefused("teach_open")
        rid = answers.new_round(conn, p["instance"], pile_id=pile_id)
    return rid, answers._queue(conn, rid, None, p["instance"], "piles.look")


def _open_round(conn: sqlite3.Connection, pile_id: int) -> sqlite3.Row | None:
    rnd = answers.open_round(conn)
    return rnd if rnd is not None and rnd["pile_id"] == pile_id else None


def _not_filling(conn: sqlite3.Connection, pile_id: int) -> None:
    rnd = _open_round(conn, pile_id)
    if rnd is not None and rnd["state"] != "ready":
        raise AnswersRefused("check_working")


def name(
    conn: sqlite3.Connection, cfg: Config, pile_id: int, raw: str, phrase: str | None
) -> tuple[int, int]:
    """Make the pile an own tag and start learning it. Returns (tag, job).

    Its photos become the examples, without those the operator said no to or
    wasn't sure about. The answers become answers about the tag."""
    from . import job as ljob

    tag = lstore.clean_name(raw)
    words = lstore.clean_phrase(phrase)
    p = _usable(conn, cfg, pile_id)
    inst = p["instance"]
    if not embed.available(cfg, inst):
        raise AnswersRefused("ml_missing")
    with tx(conn):
        _not_filling(conn, pile_id)
        lid = lstore.insert(conn, inst, tag, lstore.SourceKind.PILE, "", words)
        conn.execute(
            "INSERT INTO learned_examples(learned_id, asset_id, close)"
            " SELECT ?, asset_id, close OR (answer IS NOT NULL AND answer != 'yes')"
            " FROM pile_items WHERE pile_id = ?",
            (lid, pile_id),
        )
        for r in conn.execute(
            "SELECT asset_id, answer FROM pile_items WHERE pile_id = ? AND answer IS NOT NULL",
            (pile_id,),
        ).fetchall():
            answers.save(conn, lid, inst, r["asset_id"], r["answer"])
        if not ljob.enough_of_pile(conn, lid, inst):
            raise AnswersRefused("pile_too_few")  # nothing above is kept
        conn.execute(
            "UPDATE learned_tags SET check_state = 'passed', source_id = ?, check_count ="
            " (SELECT COUNT(*) FROM learned_examples WHERE learned_id = ? AND close = 0)"
            " WHERE id = ?",
            (ljob.PILE_ID, lid, lid),
        )
        _delete(conn, [pile_id])
    answers.sweep(conn, cfg)
    return lid, ljob.queue(conn, lid, "train")


def hide(conn: sqlite3.Connection, cfg: Config, pile_id: int) -> None:
    """Not useful: gone from the page, and not offered again."""
    pile_row(conn, pile_id)
    with tx(conn):
        _not_filling(conn, pile_id)
        _delete_rounds(conn, [pile_id])
        conn.execute("UPDATE piles SET hidden = 1 WHERE id = ?", (pile_id,))
        lstore._audit(conn, "piles.hide")
    answers.sweep(conn, cfg)


def forget(conn: sqlite3.Connection, cfg: Config, instance: str) -> None:
    """Delete the search, every pile (those marked as not useful too), and the
    embeddings if no own tag needs them."""
    with tx(conn):
        if _finding(conn, instance) is not None:
            raise AnswersRefused("piles_busy")
        every = _piles(conn, instance)
        for pid in every:
            _not_filling(conn, pid)
        _delete(conn, every)
        _delete_search(conn, instance)
        embed.drop_unused(conn, instance)
        lstore._audit(conn, "piles.forget")
    answers.sweep(conn, cfg)


# -- deleting. All of these are called inside a transaction. -----------------------------


def _piles(conn: sqlite3.Connection, instance: str, *, hidden: bool = True) -> list[int]:
    return [
        int(r["id"])
        for r in conn.execute(
            "SELECT id FROM piles WHERE instance = ? AND hidden <= ?", (instance, int(hidden))
        )
    ]


def _delete_rounds(conn: sqlite3.Connection, ids: list[int]) -> None:
    for pid in ids:
        conn.execute(
            "DELETE FROM teach_items WHERE round_id IN"
            " (SELECT id FROM teach_rounds WHERE pile_id = ?)",
            (pid,),
        )
        conn.execute("DELETE FROM teach_rounds WHERE pile_id = ?", (pid,))


def _delete(conn: sqlite3.Connection, ids: list[int]) -> None:
    _delete_rounds(conn, ids)
    for pid in ids:
        conn.execute("DELETE FROM pile_items WHERE pile_id = ?", (pid,))
        conn.execute("DELETE FROM piles WHERE id = ?", (pid,))


def _delete_begun(conn: sqlite3.Connection, instance: str) -> None:
    conn.execute("DELETE FROM pile_candidates WHERE instance = ?", (instance,))


def _delete_search(conn: sqlite3.Connection, instance: str) -> None:
    _delete_begun(conn, instance)
    conn.execute("DELETE FROM pile_searches WHERE instance = ?", (instance,))


def tidy(conn: sqlite3.Connection, cfg: Config) -> None:
    """The worker, between jobs: searches older than 30 days go, and so do
    photos that left Immich. Each goes by its own date: a newer search that is
    under way or was stopped doesn't keep the piles of the last one."""
    rows = conn.execute(
        "SELECT instance FROM pile_searches UNION SELECT DISTINCT instance FROM pile_candidates"
    ).fetchall()
    for r in rows:
        inst = r["instance"]
        done = _search(conn, inst)
        old = done is not None and not _recent(done["at"])
        begun = _begun(conn, inst)
        if not old and (begun or done is not None):
            continue
        with tx(conn):
            if old:
                _delete(conn, _piles(conn, inst, hidden=False))
                conn.execute("DELETE FROM pile_searches WHERE instance = ?", (inst,))
            if not begun:
                _delete_begun(conn, inst)
            embed.drop_unused(conn, inst)
        answers.sweep(conn, cfg)
    _drop_gone(conn)


def _drop_gone(conn: sqlite3.Connection) -> None:
    """The same rule as embed.tidy: the last finished library check didn't see
    them. Only looked at once after each check."""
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
    with tx(conn):
        for inst, (_, since) in last.items():
            for table, of in (
                ("pile_items", "pile_id IN (SELECT id FROM piles WHERE instance = ?)"),
                (
                    "learned_examples",
                    "learned_id IN (SELECT id FROM learned_tags WHERE instance = ?)",
                ),
                ("pile_candidates", "instance = ?"),
            ):
                conn.execute(
                    f"DELETE FROM {table} WHERE {of} AND NOT EXISTS (SELECT 1 FROM assets a"  # noqa: S608
                    f" WHERE a.instance = ? AND a.asset_id = {table}.asset_id AND a.seen_at >= ?)",
                    (inst, inst, since),
                )
        kv_set(conn, _TIDIED, done)


# -- what the page shows ------------------------------------------------------------------


def view(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """The last search of one server and its piles, as numbers."""
    job = _finding(conn, instance)
    out: dict[str, Any] = {
        "job": None
        if job is None
        else {"id": job["id"], "state": job["state"], "reason": job["pause_reason"]},
        "search": None,
        "piles": [],
        "hidden": len(_piles(conn, instance)) - len(_piles(conn, instance, hidden=False)),
        "kept": live(conn, instance),
        "current": current(conn, cfg, instance),
    }
    s = _search(conn, instance)
    if s is None:
        return out
    out["search"] = {k: s[k] for k in ("at", "code", "most", "photos", "compared", "waiting")}
    for r in conn.execute(
        "SELECT id FROM piles WHERE instance = ? AND hidden = 0 ORDER BY number", (instance,)
    ).fetchall():
        one = about(conn, r["id"])
        last = conn.execute(
            "SELECT * FROM teach_rounds WHERE pile_id = ? ORDER BY id DESC LIMIT 1", (r["id"],)
        ).fetchone()
        one["open"] = answers.open_view(conn, last)
        one["last_code"] = last["code"] if last is not None and last["state"] == "closed" else None
        out["piles"].append(one)
    return out
