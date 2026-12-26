"""Tags that would go on nearly every item, and what the operator said about them.

One tag on nearly everything often means that a model or the mapping is off,
so a real run stops there (rails.SameTagStop). It can also be right. A dry run
writes nothing, so it goes on and notes every such tag; the page then asks:

* **right**: the tag is not counted for that check any more, on that server.
  What is written stays the same, so the dry run stays valid.
* **out**: the tag isn't planned on that server. That changes what is written,
  so it is part of the tag rules version and needs a new dry run. Siftar's own
  copies of the tag come off with the next real run, as for any other tag that
  is no longer planned.

A dry run with a tag nobody answered for does not allow a real run. A real run
still stops at a tag that has no answer, whatever its dry run said.

An answer is about the tag as it was: once other tags are merged into it or
split from it, or an own tag that feeds it gets another version, it no longer
counts. That is what ``basis`` is for.

Tag paths are the operator's own settings. They are kept in the database and
shown to the signed-in page, and are never logged, counted, audited or given
to AI apps. The child-safety check comes before all of this: a name or an item
it stops never gets here.
"""

from __future__ import annotations

import enum
import hashlib
import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..db import tx, utcnow
from . import layer as tag_layer
from . import scores
from .safety import held, indicates_minor, left_alone

if TYPE_CHECKING:
    from ..rails import SameTagStop
    from .job import _Planner

# In a tag job's params: {"items": n, "tags": [[tag, items, [example ids]], ...]}
KEY = "runaway"
EXAMPLES = 6
LOOK_FOR_EXAMPLES = 1000  # items, at most: a tag this common is found in the first few


class Answer(enum.StrEnum):
    RIGHT = "right"
    OUT = "out"


class AnswerRefused(Exception):  # noqa: N818 - an answer for the page, not a fault
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Said:
    """The answers that count on a server now. Tags are without the parent tag."""

    right: frozenset[str] = frozenset()
    out: frozenset[str] = frozenset()

    def version(self) -> str | None:
        """For the tag rules version: only what changes the plan."""
        if not self.out:
            return None
        body = json.dumps(sorted(self.out)).encode()
        return "out-" + hashlib.sha256(body).hexdigest()[:16]

    def of(self, tag: str) -> str | None:
        if tag in self.right:
            return Answer.RIGHT.value
        return Answer.OUT.value if tag in self.out else None


def _bases(
    conn: sqlite3.Connection, instance: str, tags: Iterable[str], layer: tag_layer.Layer
) -> dict[str, str]:
    """What feeds each tag beside the mapping: merges, and own tags."""
    from ..learned.store import active

    own = active(conn, instance)
    out: dict[str, str] = {}
    for tag in tags:
        body = [
            sorted(old for old, into in layer.merges.items() if into == tag),
            sorted([a.id, a.version] for a in own if layer.tag(a.tag) == tag),
        ]
        out[tag] = hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]
    return out


def load(conn: sqlite3.Connection, instance: str, layer: tag_layer.Layer | None = None) -> Said:
    rows = conn.execute(
        "SELECT tag, answer, basis FROM tag_answers WHERE instance = ?", (instance,)
    ).fetchall()
    if not rows:
        return Said()
    layer = tag_layer.load(conn) if layer is None else layer
    now = _bases(conn, instance, [r["tag"] for r in rows], layer)
    good = [r for r in rows if r["basis"] == now[r["tag"]]]
    return Said(
        right=frozenset(r["tag"] for r in good if r["answer"] == Answer.RIGHT.value),
        out=frozenset(r["tag"] for r in good if r["answer"] == Answer.OUT.value),
    )


# -- what a job found ----------------------------------------------------------------


def note(
    conn: sqlite3.Connection,
    job_id: int,
    instance: str,
    planner: _Planner,
    stop: SameTagStop,
    parent: str,
    ids: list[str] | None = None,
) -> None:
    """Keep the tags that crossed the limit in this job, with a few items that
    get them. ``ids``: only these items, for a batch of new uploads."""
    found: dict[str, list[str]] = {t: [] for t in sorted(stop.over)}
    if found:
        for asset_id in _some(planner, ids):
            if all(len(x) >= EXAMPLES for x in found.values()):
                break
            if left_alone(conn, instance, asset_id):
                continue
            for t in planner.plan(asset_id).tags & found.keys():
                if len(found[t]) < EXAMPLES:
                    found[t].append(asset_id)
    head = len(parent) + 1
    tags = sorted(([t[head:], stop.count(t), x] for t, x in found.items()), key=lambda x: -x[1])
    with tx(conn):
        params = _params(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
        params[KEY] = {"items": stop.assets, "tags": tags}
        conn.execute(
            "UPDATE jobs SET params = ? WHERE id = ?", (json.dumps(params, sort_keys=True), job_id)
        )


def _some(planner: _Planner, ids: list[str] | None) -> Iterator[str]:
    if ids is not None:
        yield from ids[:LOOK_FOR_EXAMPLES]
        return
    yield from scores.page(
        planner.conn, planner.instance, planner.all_versions, None, LOOK_FOR_EXAMPLES
    )


def _params(row: sqlite3.Row) -> dict[str, Any]:
    out = json.loads(row["params"] or "{}")
    return out if isinstance(out, dict) else {}


def found(row: sqlite3.Row) -> dict[str, Any] | None:
    """What a finished dry run, or a real run stopped by the check, has to ask."""
    if row["kind"] != "tag":
        return None
    asked = (
        row["state"] == "done"
        if row["mode"] == "dry_run"
        else row["state"] == "paused" and row["pause_reason"] == "same_tag"
    )
    doc = _params(row).get(KEY) if asked else None
    return doc if doc and doc["tags"] else None


def state(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """Where the questions of a job are: "ask" (a tag waits for an answer),
    "out" (all answered, and a tag it planned is left out since), "right", or
    None if it has none."""
    doc = found(row)
    if doc is None:
        return None
    said = load(conn, row["instance"])
    answers = {said.of(t) for t, _, _ in doc["tags"]}
    if None in answers:
        return "ask"
    return Answer.OUT.value if Answer.OUT.value in answers else Answer.RIGHT.value


def unanswered(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    return state(conn, row) == "ask"


def left_out(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    return state(conn, row) == Answer.OUT.value


def asks(conn: sqlite3.Connection, instance: str, rules_version: str) -> bool:
    """Whether the newest finished tag dry run of these rules waits for an answer.
    A dismissed one counts too: putting it aside is no answer."""
    row = conn.execute(
        "SELECT * FROM jobs WHERE kind = 'tag' AND mode = 'dry_run' AND instance = ?"
        " AND state = 'done' AND rules_version = ?"
        " ORDER BY id DESC LIMIT 1",
        (instance, rules_version),
    ).fetchone()
    return row is not None and unanswered(conn, row)


# -- the page ------------------------------------------------------------------------


def view(conn: sqlite3.Connection, row: sqlite3.Row, ratio: float) -> dict[str, Any] | None:
    """For a tag job's page: the tags it asks about, and the other answers that
    count on its server."""
    if row["kind"] != "tag":
        return None
    doc = found(row) or {"items": 0, "tags": []}
    inst = row["instance"]
    said = load(conn, inst)
    here = {t for t, _, _ in doc["tags"]}
    return {
        "items": doc["items"],
        "ratio": ratio,
        "tags": [
            {
                "tag": t,
                "items": n,
                "answer": said.of(t),
                # Asked again: an item can be stopped or left alone since.
                "examples": [
                    a for a in ids if not held(conn, inst, a) and not left_alone(conn, inst, a)
                ],
            }
            for t, n, ids in doc["tags"]
        ],
        "others": [
            {"tag": t, "answer": said.of(t)} for t in sorted((said.right | said.out) - here)
        ],
    }


def answer(conn: sqlite3.Connection, row: sqlite3.Row, tag: str, say: Answer | None) -> None:
    """Keep an answer about a tag that ``row``'s job asks about. None takes one
    back, from any tag job of that server. Call inside a transaction."""
    inst = row["instance"]
    if row["kind"] != "tag":
        raise AnswerRefused("tag_not_asked")
    if say is None:
        conn.execute("DELETE FROM tag_answers WHERE instance = ? AND tag = ?", (inst, tag))
        return
    doc = found(row)
    if doc is None or tag not in {t for t, _, _ in doc["tags"]} or indicates_minor(tag):
        raise AnswerRefused("tag_not_asked")
    basis = _bases(conn, inst, [tag], tag_layer.load(conn))[tag]
    conn.execute(
        "INSERT INTO tag_answers(instance, tag, answer, basis, at) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(instance, tag) DO UPDATE SET answer = excluded.answer,"
        " basis = excluded.basis, at = excluded.at",
        (inst, tag, say.value, basis, utcnow()),
    )
