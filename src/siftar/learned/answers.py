"""Yes or no: the operator's answers about one of their own tags.

A round asks about the pictures a learned tag is least sure of (ask.py, the
worker's side, picks them and fetches them). The answers become examples the
next time the tag learns. They change nothing before that: no score, no tag
plan, no version.

They have tables of their own. The pictures are picked for being hard, so
these answers say nothing fair about how good a tag is: the accuracy check
never reads them, and this module never reads or writes the accuracy check's.
The two do share the RAM disk (check/pictures.py) and the child-safety check
of every picture (check/gate.py).

A round can also be about a pile of look-alike photos (piles.py) that has no
name yet: does this photo belong with the others? Those answers are kept with
the pile, and become answers about the tag when it gets a name.

One round is open at a time, over all learned tags and piles. Its states are those of
the accuracy check: ``sampling``, ``fetching``, ``ready``, ``closed``.
Answers are per-asset results: they stay in this database, and logs, reports,
job params and audit rows hold round numbers and counts only.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from typing import Any

from ..check import gate, pictures
from ..config import Config
from ..db import tx, utcnow
from ..jobs import JobKind, JobMode, JobState, create_job
from ..leave import store as leave
from ..rails import PauseReason
from ..tagging import scores
from ..tagging.safety import held
from . import LEARNED_FAMILY
from . import store as lstore
from .embed import clip_key

ASK = 30  # questions in a round
DRAW = 45  # drawn, so ones that can't be shown have a stand-in
KEEP_H = 24  # pictures not looked at by then are deleted
ANSWERS = ("yes", "no", "unsure")
STEP = "ask"  # the learn job's step that fills a round


class AnswersRefused(Exception):  # noqa: N818 - reads better at the call site
    """Something that can't be done now. ``code`` is fixed text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def round_row(conn: sqlite3.Connection, round_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM teach_rounds WHERE id = ?", (round_id,)).fetchone()
    if row is None:
        raise KeyError("no such round")
    return row


def item_row(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM teach_items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise KeyError("no such item")
    return row


def open_round(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM teach_rounds WHERE state != 'closed' ORDER BY id DESC LIMIT 1"
    ).fetchone()


# -- starting ---------------------------------------------------------------------


def start(conn: sqlite3.Connection, cfg: Config, learned_id: int) -> tuple[int, int]:
    """A new round, and the worker job that fills it. Returns (round, job)."""
    t = lstore.row(conn, learned_id)
    _folder(cfg)
    if t["check_state"] != "passed" or not t["source_id"]:
        raise lstore.LearnedRefused(lstore.Refused.NOT_CHECKED)
    version = t["active_version"] or lstore._latest(conn, learned_id)
    if version is None:
        raise lstore.LearnedRefused(lstore.Refused.NO_VERSION)
    if lstore.version_row(conn, learned_id, version)["clip"] != clip_key(cfg.routing.clip_model):
        raise AnswersRefused("clip_changed")
    tidy(conn, cfg)
    with tx(conn):
        if open_round(conn) is not None:
            raise AnswersRefused("teach_open")
        if lstore._busy(conn, learned_id):
            raise lstore.LearnedRefused(lstore.Refused.BUSY)
        rid = new_round(conn, t["instance"], learned_id=learned_id, version=version)
    return rid, _queue(conn, rid, learned_id, t["instance"], "learned.ask")


def new_round(
    conn: sqlite3.Connection,
    instance: str,
    *,
    learned_id: int | None = None,
    pile_id: int | None = None,
    version: int | None = None,
) -> int:
    """A round for the worker to fill. Call inside a transaction."""
    return int(
        conn.execute(
            "INSERT INTO teach_rounds(learned_id, pile_id, instance, version, state, created_at)"
            " VALUES (?, ?, ?, ?, 'sampling', ?)",
            (learned_id, pile_id, instance, version, utcnow()),
        ).lastrowid
        or 0
    )


def _folder(cfg: Config) -> None:
    trouble = pictures.problem(cfg.check.pictures_dir)
    if trouble is not None:
        raise AnswersRefused(trouble)


def _queue(conn: sqlite3.Connection, rid: int, lid: int | None, instance: str, action: str) -> int:
    """The job that fills a round, about an own tag or (no ``lid``) a pile."""
    about: dict[str, str | int] = {"step": STEP, "round": rid}
    if lid is not None:
        about["learned"] = lid
    jid = create_job(
        conn,
        JobKind.PILES if lid is None else JobKind.LEARN,
        JobMode.DRY_RUN,
        instance=instance,
        params=about,
    )
    with tx(conn):
        conn.execute("UPDATE teach_rounds SET job_id = ? WHERE id = ?", (jid, rid))
        lstore._audit(conn, action, jid)
    return jid


def fetch_again(conn: sqlite3.Connection, cfg: Config, round_id: int) -> int:
    """The pictures went (24 h, a restart): fetch those still to answer."""
    _folder(cfg)
    rnd = round_row(conn, round_id)
    if rnd["state"] != "ready":
        raise AnswersRefused("check_not_open")
    if not gate.round_current(conn, cfg, rnd):
        close(conn, cfg, round_id, "models_changed")
        raise AnswersRefused("models_changed")
    if rnd["learned_id"] is not None and lstore._busy(conn, rnd["learned_id"]):
        raise lstore.LearnedRefused(lstore.Refused.BUSY)
    with tx(conn):
        for it in _items(conn, round_id, "ready"):
            if it["token"] is None or not pictures.has(cfg.check.pictures_dir, it["token"]):
                conn.execute(
                    "UPDATE teach_items SET state = 'wait', token = NULL WHERE id = ?", (it["id"],)
                )
        conn.execute("UPDATE teach_rounds SET state = 'fetching' WHERE id = ?", (round_id,))
    return _queue(conn, round_id, rnd["learned_id"], rnd["instance"], "learned.ask.pictures")


# -- answering --------------------------------------------------------------------


def _items(conn: sqlite3.Connection, round_id: int, *states: str) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(states))
    return conn.execute(
        f"SELECT * FROM teach_items WHERE round_id = ? AND state IN ({marks})"  # noqa: S608
        " ORDER BY ord",
        (round_id, *states),
    ).fetchall()


def expired(rnd: sqlite3.Row) -> bool:
    if rnd["ready_at"] is None:
        return True
    return _older(rnd["ready_at"], hours=KEEP_H)


def _older(iso: str, **than: int) -> bool:
    return _dt.datetime.now(_dt.UTC) - _dt.datetime.fromisoformat(iso) > _dt.timedelta(**than)


def progress(conn: sqlite3.Connection, round_id: int) -> dict[str, int]:
    r = conn.execute(
        "SELECT SUM(state = 'done') AS answered, SUM(state IN ('wait', 'ready')) AS left_"
        " FROM teach_items WHERE round_id = ?",
        (round_id,),
    ).fetchone()
    answered = int(r["answered"] or 0)
    return {"answered": answered, "total": answered + int(r["left_"] or 0)}


def next_item(conn: sqlite3.Connection, cfg: Config, round_id: int) -> dict[str, Any]:
    """The next picture to ask about. ``state``: ask, waiting, needs_pictures, closed."""
    tidy(conn, cfg)
    rnd = round_row(conn, round_id)
    out: dict[str, Any] = {"round": round_id}
    if rnd["pile_id"] is not None:
        from .piles import about

        out |= {"kind": "pile", "ask": None, "pile": about(conn, rnd["pile_id"])}
    else:
        name = lstore.row(conn, rnd["learned_id"])["name"]
        tag = f"{LEARNED_FAMILY}/{name}"
        out |= {"kind": "teach", "tag": tag, "ask": tag}
    if rnd["state"] == "ready" and not gate.round_current(conn, cfg, rnd):
        close(conn, cfg, round_id, "models_changed")
        rnd = round_row(conn, round_id)
    if rnd["state"] == "ready" and leave.unread(conn, rnd["instance"]):
        # The leave-alone list changed: no picture until the worker has read it.
        return {**out, **progress(conn, round_id), "state": "waiting"}
    if rnd["state"] == "ready":
        for it in _items(conn, round_id, "ready"):
            if not gate.may_show(conn, cfg, rnd, it["asset_id"]):
                _drop_item(conn, cfg, it)
                continue
            out |= progress(conn, round_id)
            if (
                expired(rnd)
                or it["token"] is None
                or not pictures.has(cfg.check.pictures_dir, it["token"])
            ):
                return {**out, "state": "needs_pictures"}
            return {
                **out,
                "state": "ask",
                "item": it["id"],
                "can_undo": _last(conn, cfg, round_id) is not None,
            }
        close(conn, cfg, round_id, None)
        rnd = round_row(conn, round_id)
    out |= progress(conn, round_id)
    if rnd["state"] == "closed":
        return {**out, "state": "closed", "code": rnd["code"]}
    return {**out, "state": "waiting"}


def _drop_item(conn: sqlite3.Connection, cfg: Config, item: sqlite3.Row) -> None:
    if item["token"] is not None:
        pictures.drop(cfg.check.pictures_dir, item["token"])
    with tx(conn):
        conn.execute(
            "UPDATE teach_items SET state = 'dropped', token = NULL WHERE id = ?", (item["id"],)
        )


def picture(conn: sqlite3.Connection, cfg: Config, item_id: int) -> bytes:
    """One picture of the open round, if every check still passes. Anything
    else is "not there" (KeyError), without saying why."""
    it = item_row(conn, item_id)
    rnd = round_row(conn, it["round_id"])
    if rnd["state"] != "ready" or it["state"] != "ready" or it["token"] is None or expired(rnd):
        raise KeyError("picture")
    if not gate.may_show(conn, cfg, rnd, it["asset_id"]):
        raise KeyError("picture")
    data = pictures.get(cfg.check.pictures_dir, it["token"])
    if data is None:
        raise KeyError("picture")
    return data


def answer(conn: sqlite3.Connection, cfg: Config, item_id: int, value: str) -> None:
    if value not in ANSWERS:
        raise AnswersRefused("invalid")
    it = item_row(conn, item_id)
    before = _kept(conn, it["round_id"])
    with tx(conn):
        rnd = round_row(conn, it["round_id"])
        if rnd["state"] != "ready" or item_row(conn, item_id)["state"] != "ready":
            raise AnswersRefused("check_not_open")
        conn.execute("UPDATE teach_items SET state = 'done' WHERE id = ?", (item_id,))
        if rnd["pile_id"] is not None:
            _pile_answer(conn, rnd["pile_id"], it["asset_id"], value)
        else:
            save(conn, rnd["learned_id"], rnd["instance"], it["asset_id"], value)
        # Only the last answered picture stays, so that answer can be undone.
        conn.executemany(
            "UPDATE teach_items SET token = NULL WHERE id = ?", [(b["id"],) for b in before]
        )
    for b in before:
        pictures.drop(cfg.check.pictures_dir, b["token"])


def save(conn: sqlite3.Connection, lid: int, instance: str, asset_id: str, value: str) -> None:
    """Keep an answer about an own tag. Call inside a transaction."""
    conn.execute(
        "INSERT INTO teach_answers(learned_id, instance, asset_id, answer, answered_at)"
        " VALUES (?, ?, ?, ?, ?) ON CONFLICT(learned_id, asset_id) DO UPDATE SET"
        " answer = excluded.answer, answered_at = excluded.answered_at, used_in = NULL",
        (lid, instance, asset_id, value, utcnow()),
    )


def _pile_answer(conn: sqlite3.Connection, pile: int, asset_id: str, value: str | None) -> None:
    conn.execute(
        "UPDATE pile_items SET answer = ? WHERE pile_id = ? AND asset_id = ?",
        (value, pile, asset_id),
    )


def _kept(conn: sqlite3.Connection, round_id: int) -> list[sqlite3.Row]:
    return [r for r in _items(conn, round_id, "done") if r["token"] is not None]


def _last(conn: sqlite3.Connection, cfg: Config, round_id: int) -> sqlite3.Row | None:
    for it in _kept(conn, round_id):
        if pictures.has(cfg.check.pictures_dir, it["token"]):
            return it
    return None


def back(conn: sqlite3.Connection, cfg: Config, round_id: int) -> None:
    """Take the last answer back and ask about that picture again."""
    rnd = round_row(conn, round_id)
    if rnd["state"] != "ready":
        raise AnswersRefused("check_not_open")
    it = _last(conn, cfg, round_id)
    if it is None:
        raise AnswersRefused("no_last_answer")
    with tx(conn):
        conn.execute("UPDATE teach_items SET state = 'ready' WHERE id = ?", (it["id"],))
        if rnd["pile_id"] is not None:
            _pile_answer(conn, rnd["pile_id"], it["asset_id"], None)
        conn.execute(
            "DELETE FROM teach_answers WHERE learned_id = ? AND asset_id = ?",
            (rnd["learned_id"], it["asset_id"]),
        )


def close(conn: sqlite3.Connection, cfg: Config, round_id: int, code: str | None) -> None:
    """End a round: answers stay, every picture goes, and so does the list of
    what was asked."""
    with tx(conn):
        tokens = [
            r["token"]
            for r in conn.execute(
                "SELECT token FROM teach_items WHERE round_id = ? AND token IS NOT NULL",
                (round_id,),
            )
        ]
        done = progress(conn, round_id)["answered"]
        conn.execute("DELETE FROM teach_items WHERE round_id = ?", (round_id,))
        conn.execute(
            "UPDATE teach_rounds SET state = 'closed', code = ?, closed_at = ?, answered = ?"
            " WHERE id = ? AND state != 'closed'",
            (code, utcnow(), done, round_id),
        )
    for t in tokens:
        pictures.drop(cfg.check.pictures_dir, t)


def end(conn: sqlite3.Connection, cfg: Config, round_id: int) -> None:
    """The operator ends a round early. What was answered stays."""
    rnd = round_row(conn, round_id)
    if rnd["state"] == "closed":
        return
    if rnd["state"] != "ready":
        raise AnswersRefused("check_working")  # its job is stopped from the Jobs page
    close(conn, cfg, round_id, "ended")
    with tx(conn):
        lstore._audit(conn, "learned.ask.end")


def close_for(conn: sqlite3.Connection, cfg: Config, learned_id: int) -> None:
    """The tag is about to learn: its open round ends, the answers given count."""
    rnd = open_round(conn)
    if rnd is not None and rnd["learned_id"] == learned_id and rnd["state"] == "ready":
        close(conn, cfg, rnd["id"], "ended")


def forget(conn: sqlite3.Connection, cfg: Config, learned_id: int) -> None:
    """Delete every answer about one tag. Versions that learned from them stay."""
    lstore.row(conn, learned_id)
    if lstore._busy(conn, learned_id):
        raise lstore.LearnedRefused(lstore.Refused.BUSY)
    with tx(conn):
        delete(conn, learned_id)
        lstore._audit(conn, "learned.answers.forget")
    sweep(conn, cfg)


def delete(conn: sqlite3.Connection, learned_id: int) -> None:
    """Rounds and answers of one tag. Call inside a transaction."""
    conn.execute(
        "DELETE FROM teach_items WHERE round_id IN"
        " (SELECT id FROM teach_rounds WHERE learned_id = ?)",
        (learned_id,),
    )
    conn.execute("DELETE FROM teach_rounds WHERE learned_id = ?", (learned_id,))
    conn.execute("DELETE FROM teach_answers WHERE learned_id = ?", (learned_id,))


# -- learning from them ---------------------------------------------------------------


def any_given(conn: sqlite3.Connection, learned_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM teach_answers WHERE learned_id = ? AND answer != 'unsure' LIMIT 1",
            (learned_id,),
        ).fetchone()
        is not None
    )


def allowed(conn: sqlite3.Connection, instance: str, asset_id: str) -> bool:
    """Whether an item may be learned from: not stopped for child safety, and
    not on the leave-alone list."""
    return not (
        held(conn, instance, asset_id)
        or leave.listed(conn, instance, asset_id)
        or scores.safety_flagged(conn, instance, asset_id)
    )


def usable(
    conn: sqlite3.Connection, learned_id: int, *, new: bool = False
) -> tuple[set[str], set[str]]:
    """(yes, no): the items to learn from. Not those Siftar must leave alone or
    that are stopped for child safety since, and not those set aside or not
    known to Siftar. They aren't marked as used either, so they count again if
    that changes. ``new``: only answers that no version has learned from."""
    yes: set[str] = set()
    no: set[str] = set()
    for r in conn.execute(
        "SELECT t.instance, t.asset_id, t.answer FROM teach_answers t"
        " JOIN assets a ON a.instance = t.instance AND a.asset_id = t.asset_id"
        " WHERE t.learned_id = ? AND a.status != 'parked'"
        " AND t.answer IN ('yes', 'no') AND (t.used_in IS NULL OR ? = 0)",
        (learned_id, int(new)),
    ).fetchall():
        a = r["asset_id"]
        if not allowed(conn, r["instance"], a):
            continue
        (yes if r["answer"] == "yes" else no).add(a)
    return yes, no


def mark_used(conn: sqlite3.Connection, learned_id: int, version: int, ids: set[str]) -> None:
    """These answers are part of ``version`` now. Call inside a transaction."""
    conn.executemany(
        "UPDATE teach_answers SET used_in = ? WHERE learned_id = ? AND asset_id = ?",
        [(version, learned_id, a) for a in sorted(ids)],
    )


# -- housekeeping ----------------------------------------------------------------------


def tidy(conn: sqlite3.Connection, cfg: Config, *, between_jobs: bool = False) -> None:
    """Rounds whose job ended badly are closed; answers about pictures that left
    Immich are deleted; pictures nobody needs go. Safe to run at any time, from
    the worker and the web service (see check/store.py, which works the same)."""
    rnd = open_round(conn)
    if rnd is not None and rnd["state"] in ("sampling", "fetching"):
        job = conn.execute(
            "SELECT state, pause_reason FROM jobs WHERE id = ?", (rnd["job_id"],)
        ).fetchone()
        ended = {JobState.FAILED.value} | ({JobState.DONE.value} if between_jobs else set())
        if job["state"] in ended if job is not None else _older(rnd["created_at"], minutes=1):
            if rnd["ready_at"] is not None:
                # Fetching again didn't work out: back to where it was.
                with tx(conn):
                    conn.execute(
                        "UPDATE teach_items SET state = 'ready'"
                        " WHERE round_id = ? AND state = 'wait'",
                        (rnd["id"],),
                    )
                    conn.execute(
                        "UPDATE teach_rounds SET state = 'ready' WHERE id = ?", (rnd["id"],)
                    )
            else:
                asked = job is not None and job["pause_reason"] == PauseReason.OPERATOR.value
                close(conn, cfg, rnd["id"], "stopped" if asked else "failed")
    _drop_gone(conn)
    sweep(conn, cfg)


def sweep(conn: sqlite3.Connection, cfg: Config) -> None:
    from ..check import store as check_store

    pictures.sweep(cfg.check.pictures_dir, lambda: check_store.wanted(conn))


def tokens(conn: sqlite3.Connection) -> set[str]:
    """The pictures the open round still needs (check/store.py asks)."""
    rnd = open_round(conn)
    if rnd is None or (rnd["state"] == "ready" and expired(rnd)):
        return set()
    return {
        r["token"]
        for r in conn.execute(
            "SELECT token FROM teach_items WHERE round_id = ? AND token IS NOT NULL", (rnd["id"],)
        )
    }


def _drop_gone(conn: sqlite3.Connection) -> None:
    """Answers about pictures the last finished library check no longer saw
    (the same rule as embed.tidy)."""
    for r in conn.execute("SELECT DISTINCT instance FROM teach_answers").fetchall():
        inst = r["instance"]
        last = conn.execute(
            "SELECT created_at FROM jobs WHERE kind = ? AND instance = ? AND state = ?"
            " ORDER BY id DESC LIMIT 1",
            (JobKind.INVENTORY.value, inst, JobState.DONE.value),
        ).fetchone()
        gone = conn.execute(
            "SELECT learned_id, asset_id FROM teach_answers t WHERE instance = ? AND NOT EXISTS"
            " (SELECT 1 FROM assets a WHERE a.instance = t.instance"
            " AND a.asset_id = t.asset_id AND a.seen_at >= ?)",
            (inst, last["created_at"] if last else ""),
        ).fetchall()
        if gone:
            with tx(conn):
                conn.executemany(
                    "DELETE FROM teach_answers WHERE learned_id = ? AND asset_id = ?",
                    [(g["learned_id"], g["asset_id"]) for g in gone],
                )


# -- what the page shows -----------------------------------------------------------------


def view(conn: sqlite3.Connection, learned_id: int) -> dict[str, Any]:
    """One tag's answers as counts, its open round, and why the last one ended."""
    n = conn.execute(
        "SELECT COUNT(*) FROM teach_answers WHERE learned_id = ?", (learned_id,)
    ).fetchone()[0]
    yes, no = usable(conn, learned_id, new=True)
    last = conn.execute(
        "SELECT * FROM teach_rounds WHERE learned_id = ? ORDER BY id DESC LIMIT 1", (learned_id,)
    ).fetchone()
    now = open_view(conn, last)
    return {
        "answers": int(n),
        "new_yes": len(yes),
        "new_no": len(no),
        "open": now,
        "last_code": last["code"] if last is not None and now is None else None,
    }


def open_view(conn: sqlite3.Connection, rnd: sqlite3.Row | None) -> dict[str, Any] | None:
    """How far a round is, or None if it is closed."""
    if rnd is None or rnd["state"] == "closed":
        return None
    job = conn.execute("SELECT state FROM jobs WHERE id = ?", (rnd["job_id"],)).fetchone()
    return {
        "id": rnd["id"],
        "state": rnd["state"],
        "job": rnd["job_id"],
        "job_state": job["state"] if job else None,
        "list_unread": leave.unread(conn, rnd["instance"]),
        **progress(conn, rnd["id"]),
    }
