"""Rounds, items and answers of the accuracy check, in Siftar's database.

One round is open at a time. States of a round: ``sampling`` (the worker picks
pictures), ``fetching`` (it fetches them), ``ready`` (they can be answered)
and ``closed``. A closed round keeps its answers; its pictures are gone.

An answer belongs to a picture and a tag, not to a model. A later round that
draws the same pair takes the answer over instead of asking again. ``parts``
keeps that honest when tags are merged: a yes for part of a merged tag is a
yes for the whole, a no counts only once every part got one.
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..jobs import JobKind, JobMode, JobState, create_job
from ..judge import state as judge_state
from ..learned import is_learned
from ..leave import store as leave
from ..rails import PauseReason
from ..tagging import layer as tag_layer
from ..tagging.plan import Resolver, judge_may_add
from ..tagging.vocab import Mapping, load_mapping
from . import gate, pictures
from .sample import MARGIN, TARGET, Advice, advise, rate

KEEP_H = 24  # pictures not looked at by then are deleted
FEW = 20  # with fewer answers than this a figure is marked as a rough one
MAX_PROPOSED = 12
QUICK = "quick"
TAG = "tag"
OPEN = ("sampling", "fetching", "ready")
ANSWERS = ("yes", "no", "unsure")


class CheckRefused(Exception):  # noqa: N818 - reads better at the call site
    """Something the check won't do now. ``code`` is fixed text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _audit(conn: sqlite3.Connection, action: str, job_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, ?)",
        (utcnow(), action, job_id),
    )


def round_row(conn: sqlite3.Connection, round_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM check_rounds WHERE id = ?", (round_id,)).fetchone()
    if row is None:
        raise KeyError("no such round")
    return row


def item_row(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM check_items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise KeyError("no such item")
    return row


def open_round(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM check_rounds WHERE state != 'closed' ORDER BY id DESC LIMIT 1"
    ).fetchone()


# -- starting ---------------------------------------------------------------------


def start(
    conn: sqlite3.Connection, cfg: Config, instance: str, kind: str, tag: str | None = None
) -> tuple[int, int]:
    """A new round and the worker job that fills it. Returns (round, job)."""
    trouble = pictures.problem(cfg.check.pictures_dir)
    if trouble is not None:
        raise CheckRefused(trouble)
    if not cfg.tagging.mapping.exists():
        raise CheckRefused("mapping_missing")
    if (kind == TAG) != (tag is not None):
        raise CheckRefused("invalid")
    if tag is not None:
        tag = tag_layer.load(conn).tag(tag)
        if tag not in _tags(conn, instance):
            raise CheckRefused("tag_unknown")
    tidy(conn, cfg)
    with tx(conn):
        if open_round(conn) is not None:
            raise CheckRefused("check_open")
        rid = int(
            conn.execute(
                "INSERT INTO check_rounds(instance, kind, tag, state, created_at)"
                " VALUES (?, ?, ?, 'sampling', ?)",
                (instance, kind, tag, utcnow()),
            ).lastrowid
            or 0
        )
    return rid, _queue(conn, rid, instance, "check.start")


def _queue(conn: sqlite3.Connection, rid: int, instance: str, action: str) -> int:
    jid = create_job(conn, JobKind.CHECK, JobMode.DRY_RUN, instance=instance, params={"round": rid})
    with tx(conn):
        conn.execute("UPDATE check_rounds SET job_id = ? WHERE id = ?", (jid, rid))
        _audit(conn, action, jid)
    return jid


def fetch_again(conn: sqlite3.Connection, cfg: Config, round_id: int) -> int:
    """The pictures went (24 h, a restart): fetch those still to answer."""
    trouble = pictures.problem(cfg.check.pictures_dir)
    if trouble is not None:
        raise CheckRefused(trouble)
    rnd = round_row(conn, round_id)
    if rnd["state"] != "ready":
        raise CheckRefused("check_not_open")
    if not gate.round_current(conn, cfg, rnd):
        close(conn, cfg, round_id, "models_changed")
        raise CheckRefused("models_changed")
    with tx(conn):
        for it in _items(conn, round_id, "ready"):
            if it["token"] is None or not pictures.has(cfg.check.pictures_dir, it["token"]):
                conn.execute(
                    "UPDATE check_items SET state = 'wait', token = NULL WHERE id = ?", (it["id"],)
                )
        conn.execute("UPDATE check_rounds SET state = 'fetching' WHERE id = ?", (round_id,))
    return _queue(conn, round_id, rnd["instance"], "check.pictures")


# -- answering --------------------------------------------------------------------


def _items(conn: sqlite3.Connection, round_id: int, *states: str) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(states))
    return conn.execute(
        f"SELECT * FROM check_items WHERE round_id = ? AND state IN ({marks})"  # noqa: S608
        " ORDER BY ord",
        (round_id, *states),
    ).fetchall()


def _drop_item(conn: sqlite3.Connection, cfg: Config, item: sqlite3.Row) -> None:
    if item["token"] is not None:
        pictures.drop(cfg.check.pictures_dir, item["token"])
    with tx(conn):
        conn.execute(
            "UPDATE check_items SET state = 'dropped', token = NULL, answer = NULL WHERE id = ?",
            (item["id"],),
        )


def expired(rnd: sqlite3.Row) -> bool:
    if rnd["ready_at"] is None:
        return True
    return _older(rnd["ready_at"], hours=KEEP_H)


def _older(iso: str, **than: int) -> bool:
    return _dt.datetime.now(_dt.UTC) - _dt.datetime.fromisoformat(iso) > _dt.timedelta(**than)


def progress(conn: sqlite3.Connection, round_id: int) -> dict[str, int]:
    """Of the pictures asked about in this round; taken-over answers apart."""
    r = conn.execute(
        "SELECT SUM(state = 'done' AND carried = 0) AS answered,"
        " SUM(state = 'done' AND carried = 1) AS carried,"
        " SUM(state IN ('wait', 'ready')) AS left_"
        " FROM check_items WHERE round_id = ?",
        (round_id,),
    ).fetchone()
    answered, left = int(r["answered"] or 0), int(r["left_"] or 0)
    return {"answered": answered, "total": answered + left, "carried": int(r["carried"] or 0)}


def next_item(conn: sqlite3.Connection, cfg: Config, round_id: int) -> dict[str, Any]:
    """The next picture to ask about. ``state``: ask, waiting, needs_pictures, closed."""
    tidy(conn, cfg)
    rnd = round_row(conn, round_id)
    out: dict[str, Any] = {"round": round_id, "kind": rnd["kind"], "tag": rnd["tag"]}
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
                "ask": it["tag"],
                "can_undo": _last(conn, cfg, round_id) is not None,
            }
        close(conn, cfg, round_id, None)
        rnd = round_row(conn, round_id)
    out |= progress(conn, round_id)
    if rnd["state"] == "closed":
        return {**out, "state": "closed", "code": rnd["code"]}
    return {**out, "state": "waiting"}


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
        raise CheckRefused("invalid")
    it = item_row(conn, item_id)
    if round_row(conn, it["round_id"])["state"] != "ready" or it["state"] != "ready":
        raise CheckRefused("check_not_open")
    before = _kept(conn, it["round_id"])
    with tx(conn):
        conn.execute(
            "UPDATE check_items SET state = 'done', answer = ?, answered_at = ? WHERE id = ?",
            (value, utcnow(), item_id),
        )
        # Only the last answered picture stays, so that answer can be undone.
        conn.executemany(
            "UPDATE check_items SET token = NULL WHERE id = ?", [(b["id"],) for b in before]
        )
    for b in before:
        pictures.drop(cfg.check.pictures_dir, b["token"])


def _kept(conn: sqlite3.Connection, round_id: int) -> list[sqlite3.Row]:
    return [r for r in _items(conn, round_id, "done") if r["token"] is not None]


def _last(conn: sqlite3.Connection, cfg: Config, round_id: int) -> sqlite3.Row | None:
    for it in _kept(conn, round_id):
        if pictures.has(cfg.check.pictures_dir, it["token"]):
            return it
    return None


def back(conn: sqlite3.Connection, cfg: Config, round_id: int) -> None:
    """Take the last answer back and ask about that picture again."""
    if round_row(conn, round_id)["state"] != "ready":
        raise CheckRefused("check_not_open")
    it = _last(conn, cfg, round_id)
    if it is None:
        raise CheckRefused("no_last_answer")
    with tx(conn):
        conn.execute(
            "UPDATE check_items SET state = 'ready', answer = NULL, answered_at = NULL"
            " WHERE id = ?",
            (it["id"],),
        )


def close(conn: sqlite3.Connection, cfg: Config, round_id: int, code: str | None) -> None:
    """End a round: answers stay, every picture goes."""
    with tx(conn):
        tokens = [
            r["token"]
            for r in conn.execute(
                "SELECT token FROM check_items WHERE round_id = ? AND token IS NOT NULL",
                (round_id,),
            )
        ]
        conn.execute(
            "UPDATE check_items SET state = CASE state WHEN 'done' THEN 'done' ELSE 'dropped' END,"
            " token = NULL WHERE round_id = ?",
            (round_id,),
        )
        conn.execute(
            "UPDATE check_rounds SET state = 'closed', code = ?, closed_at = ?"
            " WHERE id = ? AND state != 'closed'",
            (code, utcnow(), round_id),
        )
    for t in tokens:
        pictures.drop(cfg.check.pictures_dir, t)


def end(conn: sqlite3.Connection, cfg: Config, round_id: int) -> None:
    """The operator ends a round early. What was answered still counts."""
    rnd = round_row(conn, round_id)
    if rnd["state"] == "closed":
        return
    if rnd["state"] != "ready":
        raise CheckRefused("check_working")  # its job is stopped from the Jobs page
    close(conn, cfg, round_id, "ended")
    with tx(conn):
        _audit(conn, "check.end")


def forget(conn: sqlite3.Connection, cfg: Config) -> None:
    """Delete every round and every answer."""
    rnd = open_round(conn)
    if rnd is not None and rnd["state"] != "ready":
        raise CheckRefused("check_working")
    with tx(conn):
        conn.execute("DELETE FROM check_items")
        conn.execute("DELETE FROM check_rounds")
        _audit(conn, "check.forget")
    pictures.sweep(cfg.check.pictures_dir, lambda: wanted(conn))


# -- answers from before -------------------------------------------------------------


def known_answer(
    conn: sqlite3.Connection, instance: str, asset_id: str, parts: Iterable[str]
) -> tuple[str, str] | None:
    """(answer, when) from an earlier round for this picture and tag, or None."""
    now = set(parts)
    yes: list[str] = []
    no: list[str] = []
    refused: set[str] = set()
    for r in conn.execute(
        "SELECT parts, answer, answered_at FROM check_items WHERE instance = ? AND asset_id = ?"
        " AND state = 'done' AND answer IN ('yes', 'no')",
        (instance, asset_id),
    ):
        had = set(json.loads(r["parts"]))
        if r["answer"] == "yes" and had <= now:
            yes.append(r["answered_at"])
        elif r["answer"] == "no" and had & now:
            refused |= had
            no.append(r["answered_at"])
    all_no = bool(no) and refused >= now
    if yes and all_no:
        return None  # they disagree: ask again
    if yes:
        return "yes", max(yes)
    return ("no", max(no)) if all_no else None


# -- housekeeping ----------------------------------------------------------------------


def tidy(conn: sqlite3.Connection, cfg: Config, *, between_jobs: bool = False) -> None:
    """Pictures nobody needs go; rounds whose job ended badly are closed; answers
    about pictures that left Immich are deleted. Safe to run at any time, from
    the worker and the web service. ``between_jobs``: the worker calls, and no
    job is running, so a round whose job is done but isn't ready was cut off."""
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
                        "UPDATE check_items SET state = 'ready'"
                        " WHERE round_id = ? AND state = 'wait'",
                        (rnd["id"],),
                    )
                    conn.execute(
                        "UPDATE check_rounds SET state = 'ready' WHERE id = ?", (rnd["id"],)
                    )
            else:
                asked = job is not None and job["pause_reason"] == PauseReason.OPERATOR.value
                close(conn, cfg, rnd["id"], "stopped" if asked else "failed")
    _drop_gone(conn)
    pictures.sweep(cfg.check.pictures_dir, lambda: wanted(conn))


def wanted(conn: sqlite3.Connection) -> set[str]:
    """Every picture in the RAM disk that is still needed: this check's, those of
    a yes or no round about an own tag (learned/answers.py), and those of the
    open Photos page (photos/pics.py)."""
    from ..learned.answers import tokens
    from ..photos.pics import tokens as photo_tokens

    return _tokens(conn) | tokens(conn) | photo_tokens(conn)


def _tokens(conn: sqlite3.Connection) -> set[str]:
    rnd = open_round(conn)
    if rnd is None or (rnd["state"] == "ready" and expired(rnd)):
        return set()
    return {
        r["token"]
        for r in conn.execute(
            "SELECT token FROM check_items WHERE round_id = ? AND token IS NOT NULL", (rnd["id"],)
        )
    }


def _drop_gone(conn: sqlite3.Connection) -> None:
    """Answers about pictures the last finished library check no longer saw
    (the same rule as learned/embed.py)."""
    for r in conn.execute("SELECT DISTINCT instance FROM check_items").fetchall():
        inst = r["instance"]
        last = conn.execute(
            "SELECT created_at FROM jobs WHERE kind = ? AND instance = ? AND state = ?"
            " ORDER BY id DESC LIMIT 1",
            (JobKind.INVENTORY.value, inst, JobState.DONE.value),
        ).fetchone()
        gone = conn.execute(
            "SELECT id FROM check_items i WHERE instance = ? AND NOT EXISTS"
            " (SELECT 1 FROM assets a WHERE a.instance = i.instance"
            " AND a.asset_id = i.asset_id AND a.seen_at >= ?)",
            (inst, last["created_at"] if last else ""),
        ).fetchall()
        if gone:
            with tx(conn):
                conn.executemany("DELETE FROM check_items WHERE id = ?", [(g["id"],) for g in gone])


# -- the figures -------------------------------------------------------------------------


def _answered(conn: sqlite3.Connection, round_id: int) -> list[sqlite3.Row]:
    """The yes and no answers that make a fair sample.

    Items are in random order and asked in that order, so the ones before the
    first unanswered item are a fair sample however far the operator got.
    Later ones (answers taken over from before) wait for their turn."""
    out = []
    for it in _items(conn, round_id, "wait", "ready", "done"):
        if it["state"] != "done":
            break
        if it["answer"] in ("yes", "no"):
            out.append(it)
    return out


def _latest(conn: sqlite3.Connection, instance: str, kind: str) -> list[sqlite3.Row]:
    """Rounds with answers, the newest first."""
    return conn.execute(
        "SELECT * FROM check_rounds r WHERE instance = ? AND kind = ? AND EXISTS"
        " (SELECT 1 FROM check_items i WHERE i.round_id = r.id AND i.answer IN ('yes', 'no'))"
        " ORDER BY id DESC",
        (instance, kind),
    ).fetchall()


def _best(
    conn: sqlite3.Connection, rounds: Iterable[sqlite3.Row]
) -> tuple[sqlite3.Row, list[sqlite3.Row]] | None:
    """The round to show, with its answers: the newest that was finished or has
    enough of them, so a check just begun doesn't hide the figures of the one
    before it. Without such a round, the newest with any answer."""
    first = None
    for rnd in rounds:
        rows = _answered(conn, rnd["id"])
        if not rows:
            continue
        if len(rows) >= FEW or (rnd["state"] == "closed" and rnd["code"] is None):
            return rnd, rows
        first = first or (rnd, rows)
    return first


def _figure(answers: list[tuple[bool, float]]) -> dict[str, Any] | None:
    got = rate(answers)
    return None if got is None else {**got.view(), "few": got.answered < FEW}


def _quick(conn: sqlite3.Connection, instance: str) -> tuple[dict[str, Any] | None, dict[str, int]]:
    """The latest quick round's figures, and how many answers were "no" per tag."""
    if (best := _best(conn, _latest(conn, instance, QUICK))) is not None:
        rnd, rows = best
        models: dict[str, list[tuple[bool, float]]] = {}
        wrong: dict[str, int] = {}
        for it in rows:
            ok = it["answer"] == "yes"
            for m in json.loads(it["by_model"]):
                models.setdefault(m, []).append((ok, 1.0))
            if not ok:
                wrong[it["tag"]] = wrong.get(it["tag"], 0) + 1
        info = json.loads(rnd["info"])
        judges = set(info.get("judges", ())) | set(judge_state.active(conn))
        return {
            "round": rnd["id"],
            "at": rnd["closed_at"] or rnd["ready_at"],
            "overall": _figure([(it["answer"] == "yes", 1.0) for it in rows]),
            "models": [
                {"model": m, "second_opinion": m in judges, **(_figure(a) or {})}
                for m, a in sorted(models.items())
            ],
            "tags_planned": info.get("pairs", 0),
        }, wrong
    return None, {}


def _tag_rounds(
    conn: sqlite3.Connection, instance: str, mapping: Mapping | None, layer: tag_layer.Layer
) -> list[dict[str, Any]]:
    resolver = Resolver(mapping, layer) if mapping is not None else None
    out: list[dict[str, Any]] = []
    by_tag: dict[str, list[sqlite3.Row]] = {}
    for rnd in _latest(conn, instance, TAG):
        by_tag.setdefault(rnd["tag"], []).append(rnd)
    for tag, rounds in by_tag.items():
        best = None if tag in layer.merges else _best(conn, rounds)
        if best is None:
            continue
        rnd, rows = best
        info = json.loads(rnd["info"])
        cut = {}
        for i, s in enumerate(info["sources"]):
            now = resolver.threshold(s["model"], s["label"]) if resolver else None
            cut[i] = now if now is not None else s["at"]
        need = (
            layer.sources_needed(tag, tag.split("/", 1)[0], mapping) if mapping is not None else 1
        )
        parts = [tag, *(old for old, into in layer.merges.items() if into == tag)]
        alone = mapping is not None and any(judge_may_add(mapping, tag, p) for p in parts)
        per: dict[int, list[tuple[bool, float]]] = {i: [] for i in cut}
        scored: dict[int, list[tuple[float, bool, float]]] = {i: [] for i in cut}
        whole: list[tuple[bool, float]] = []
        for it in rows:
            got = {int(k): float(v) for k, v in json.loads(it["by_model"]).items()}
            pair = (it["answer"] == "yes", float(it["weight"]))
            for i, v in got.items():
                scored[i].append((v, *pair))
            over = [i for i, v in got.items() if v >= cut[i]]
            for i in over:
                per[i].append(pair)
            by = {info["sources"][i]["model"] for i in over}
            # Second opinions alone don't make the tag, unless the mapping lets them.
            backed = alone or any(not info["sources"][i].get("judge") for i in over)
            if backed and len(by) >= need:
                whole.append(pair)
        together = _figure(whole)
        # Where several models must agree, what counts is how right they are
        # together: a model that is often wrong alone may be fine here.
        agreed = need > 1 and together is not None and together["share"] >= TARGET
        advice = {
            i: Advice("good")
            if agreed and together is not None and not together["few"]
            else advise(scored[i], cut[i])
            # Set much lower since the draw: the pictures there weren't sampled.
            if cut[i] >= s["at"] - MARGIN
            else Advice("few")
            for i, s in enumerate(info["sources"])
            if not s.get("judge")  # a yes or no, not a score: there is no cutoff to move
        }
        out.append(
            {
                "tag": tag,
                "round": rnd["id"],
                "at": rnd["closed_at"] or rnd["ready_at"],
                "overall": together,
                "sources": [
                    {
                        "model": s["model"],
                        # A second opinion's label is a keyed hash: it means
                        # nothing to a person and never leaves the database.
                        "label": None if s.get("judge") else s["label"],
                        "second_opinion": bool(s.get("judge")),
                        "cutoff": round(cut[i], 2),
                        "pictures": s["above"],
                        "figure": _figure(per[i]),
                        "advice": _advice(advice[i], s, cut[i], scored[i]) if i in advice else None,
                    }
                    for i, s in enumerate(info["sources"])
                ],
            }
        )
    return out


def _advice(
    a: Advice, src: dict[str, Any], cut: float, scored: list[tuple[float, bool, float]]
) -> dict[str, Any]:
    if a.state != "raise":
        return {"state": a.state}
    # How many pictures the draw counted, brought to the cutoff in use now.
    drawn = sum(w for s, _, w in scored if s >= src["at"])
    now = src["above"] * (sum(w for s, _, w in scored if s >= cut) / drawn if drawn else 1.0)
    return {
        "state": "raise",
        "at": a.at,
        "right": a.right,
        "of": a.of,
        "pictures_now": round(now),
        "pictures_then": round(now * a.pictures),
        "kept": round(a.kept, 4),
        # A tag taught by example has a strictness of its own.
        "own_tag": is_learned(src["model"]),
    }


# -- using a suggested cutoff --------------------------------------------------------


USED_KV = "check.cutoffs_save"  # the last save of the saved mapping layer made from here


def use_cutoffs(
    conn: sqlite3.Connection, cfg: Config, instance: str, wanted: list[tuple[str, str, float]]
) -> int:
    """Save suggested cutoffs in the layer over the mapping. Only ones that are
    suggested right now are taken, so what is saved is what the page showed.
    Returns the save's id."""
    base = tag_layer.version(tag_layer.load(conn))
    offered = {
        (s["model"], s["label"], s["advice"]["at"])
        for t in view(conn, cfg, instance)["checked"]
        for s in t["sources"]
        if s["advice"] and s["advice"]["state"] == "raise" and not s["advice"]["own_tag"]
    }
    if not wanted or not set(wanted) <= offered:
        raise CheckRefused("suggestion_changed")
    changes = [
        {"op": "cutoff", "model": m, "label": lb, "at": at} for m, lb, at in sorted(set(wanted))
    ]
    sid = tag_layer.save(conn, cfg, {"base": base, "changes": changes})
    with tx(conn):
        kv_set(conn, USED_KV, str(sid))
    return sid


def used_save(conn: sqlite3.Connection) -> int | None:
    """The cutoffs last used, while they can still be put back."""
    sid = kv_get(conn, USED_KV)
    if sid is None:
        return None
    return next(
        (s["id"] for s in tag_layer.saves(conn) if s["can_undo"] and s["id"] == int(sid)), None
    )


def switch_back(conn: sqlite3.Connection) -> int:
    sid = used_save(conn)
    if sid is None:
        raise CheckRefused("changed_since")
    new = tag_layer.undo(conn, sid)
    with tx(conn):
        kv_set(conn, USED_KV, None)
    return new


def _tags(conn: sqlite3.Connection, instance: str) -> dict[str, int]:
    """Tag -> pictures it would go on, as the last quick round counted them."""
    row = conn.execute(
        "SELECT info FROM check_rounds WHERE instance = ? AND kind = ? AND ready_at IS NOT NULL"
        " ORDER BY id DESC LIMIT 1",
        (instance, QUICK),
    ).fetchone()
    if row is None:
        return {}
    layer = tag_layer.load(conn)
    out: dict[str, int] = {}
    for t, n in json.loads(row["info"]).get("tags", {}).items():
        now = layer.tag(t)
        out[now] = max(out.get(now, 0), int(n))
    return out


def view(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """Everything the Accuracy page shows. Tag names are for the signed-in page."""
    tidy(conn, cfg)
    try:
        mapping = load_mapping(cfg.tagging.mapping)
    except (OSError, ValueError):
        mapping = None
    layer = tag_layer.load(conn)
    quick, wrong = _quick(conn, instance)
    checked = _tag_rounds(conn, instance, mapping, layer)
    done = {c["tag"] for c in checked}
    counts = _tags(conn, instance)
    now_wrong: dict[str, int] = {}
    for t, n in wrong.items():
        now_wrong[layer.tag(t)] = now_wrong.get(layer.tag(t), 0) + n
    first = sorted(
        (t for t in counts if t not in done), key=lambda t: (-now_wrong.get(t, 0), -counts[t], t)
    )
    rnd = open_round(conn)
    if rnd is not None:
        job = conn.execute("SELECT state FROM jobs WHERE id = ?", (rnd["job_id"],)).fetchone()
        current: dict[str, Any] | None = {
            "id": rnd["id"],
            "instance": rnd["instance"],
            "kind": rnd["kind"],
            "tag": rnd["tag"],
            "state": rnd["state"],
            "job": rnd["job_id"],
            "job_state": job["state"] if job else None,
            "list_unread": leave.unread(conn, rnd["instance"]),
            **progress(conn, rnd["id"]),
        }
    else:
        current = None
    last = conn.execute(
        "SELECT id, code FROM check_rounds WHERE instance = ? ORDER BY id DESC LIMIT 1", (instance,)
    ).fetchone()
    n = conn.execute("SELECT COUNT(*) FROM check_items WHERE answer IS NOT NULL AND carried = 0")
    return {
        "instance": instance,
        "open": current,
        "last_code": last["code"] if last else None,
        "pictures": pictures.problem(cfg.check.pictures_dir),
        "mapping": mapping is not None,
        "quick": quick,
        "checked": checked,
        "proposed": [
            {"tag": t, "pictures": counts[t], "wrong": now_wrong.get(t, 0)}
            for t in first[:MAX_PROPOSED]
        ],
        "tags": sorted(counts),
        "answers": int(n.fetchone()[0]),
        "can_switch_back": used_save(conn) is not None,
        "keep_hours": KEEP_H,
    }
