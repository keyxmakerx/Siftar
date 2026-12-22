"""Learned tags in the database: create, check, versions, switch, remove.

The tag name and the example source's name are the operator's own settings,
like their rules. They are returned to the signed-in page and used to make
the tag path, and nothing else: logs, reports, audit rows and errors carry
the learned tag's number and codes only.

The words that describe a tag (its phrase, optional) are the same kind of
setting: they are sent only to the server's own Immich machine-learning
service, to make a starting point for learning.

A name or phrase that suggests a minor is refused, for the tag, its words and
its examples. That check is fixed in code with no setting, like the tag
filter it reuses.
"""

from __future__ import annotations

import enum
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from ..db import tx, utcnow
from ..failures import ErrorCode, SiftarError
from ..jobs import JobKind, JobMode, JobState
from ..ledger import Action, Change, record
from ..tagging.safety import indicates_minor
from ..tagging.vocab import _SEG
from . import LEARNED_FAMILY, model_name

MAX_PER_SERVER = 50
SOURCE_MAX = 200
PHRASE_MAX = 120


class Refused(enum.StrEnum):
    NAME = "name_invalid"
    NAME_SAFETY = "name_safety"  # the name suggests a minor: never allowed
    NAME_TAKEN = "learned_name_taken"
    PHRASE = "phrase_invalid"
    PHRASE_SAFETY = "phrase_safety"  # the words suggest a minor: never allowed
    SOURCE = "source_invalid"
    SOURCE_SAFETY = "source_safety"
    SOURCE_SIFTAR = "source_is_siftar"  # Siftar's own tags can't be examples
    TOO_MANY = "learned_too_many"
    NOT_CHECKED = "learned_not_checked"
    NO_VERSION = "no_such_version"
    BUSY = "learned_busy"
    CHANGED = "learned_same_version"
    NOTHING = "nothing_to_undo"
    STEP = "threshold_step"


class LearnedRefused(SiftarError):
    code = ErrorCode.INVARIANT

    def __init__(self, reason: Refused) -> None:
        super().__init__()
        self.reason = reason


class CheckCode(enum.StrEnum):
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"  # two albums with that name
    TOO_FEW = "too_few"


class SourceKind(enum.StrEnum):
    TAG = "tag"
    ALBUM = "album"
    # A pile of look-alike photos Siftar found (see piles.py). Its photos are in
    # learned_examples: there is no such tag or album in Immich, and the source
    # has no name.
    PILE = "pile"


@dataclass(frozen=True)
class Active:
    """A learned tag that is on: what the tag plan needs to know."""

    id: int
    instance: str
    name: str
    version: int
    weights: int
    threshold: float

    @property
    def model(self) -> str:
        return model_name(self.id)

    @property
    def weights_version(self) -> str:
        return f"w{self.weights}"

    @property
    def tag(self) -> str:
        """The path under the parent tag."""
        return f"{LEARNED_FAMILY}/{self.name}"


_SEG_RE = re.compile(rf"^{_SEG}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def clean_name(raw: str) -> str:
    name = " ".join(str(raw).split())
    if not _SEG_RE.match(name):
        raise LearnedRefused(Refused.NAME)
    if indicates_minor(name):
        raise LearnedRefused(Refused.NAME_SAFETY)
    return name


def clean_phrase(raw: str | None) -> str | None:
    """The operator's words for a tag, tidied; None (or blank) means no words."""
    if raw is None:
        return None
    phrase = " ".join(str(raw).split())
    if not phrase:
        return None
    if len(phrase) > PHRASE_MAX or _CTRL.search(phrase):
        raise LearnedRefused(Refused.PHRASE)
    if indicates_minor(phrase):
        raise LearnedRefused(Refused.PHRASE_SAFETY)
    return phrase


def phrase_mark(phrase: str | None) -> str | None:
    """What a version keeps of the words that seeded it: a short hash, to tell
    whether they have changed since. NULL when no words were used."""
    if not phrase:
        return None
    return hashlib.sha256(phrase.encode()).hexdigest()[:16]


def clean_source(kind: str, raw: str, parent: str) -> tuple[SourceKind, str]:
    try:
        k = SourceKind(kind)
    except ValueError:
        raise LearnedRefused(Refused.SOURCE) from None
    if k is SourceKind.PILE:
        raise LearnedRefused(Refused.SOURCE)  # only made by naming a pile
    name = str(raw).strip()
    if k is SourceKind.TAG:
        name = name.strip("/")
    if not name or len(name) > SOURCE_MAX or _CTRL.search(name):
        raise LearnedRefused(Refused.SOURCE)
    if indicates_minor(name):
        raise LearnedRefused(Refused.SOURCE_SAFETY)
    if k is SourceKind.TAG and (name == parent or name.startswith(parent + "/")):
        raise LearnedRefused(Refused.SOURCE_SIFTAR)
    return k, name


def _busy(conn: sqlite3.Connection, learned_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE kind = ? AND state IN ('pending', 'running', 'paused')"
        " AND json_extract(params, '$.learned') = ?",
        (JobKind.LEARN.value, learned_id),
    ).fetchone()
    return row is not None


def create(
    conn: sqlite3.Connection,
    instance: str,
    name: str,
    kind: str,
    source: str,
    parent: str,
    phrase: str | None = None,
) -> int:
    """A new learned tag, off, with its example check waiting for the worker."""
    name = clean_name(name)
    k, src = clean_source(kind, source, parent)
    words = clean_phrase(phrase)
    with tx(conn):
        return insert(conn, instance, name, k, src, words)


def insert(
    conn: sqlite3.Connection,
    instance: str,
    name: str,
    kind: SourceKind,
    source: str,
    words: str | None,
) -> int:
    """The row of a new learned tag, from checked values. Call inside a transaction."""
    now = utcnow()
    n = conn.execute(
        "SELECT COUNT(*) FROM learned_tags WHERE instance = ?", (instance,)
    ).fetchone()[0]
    if n >= MAX_PER_SERVER:
        raise LearnedRefused(Refused.TOO_MANY)
    taken = conn.execute(
        "SELECT 1 FROM learned_tags WHERE instance = ? AND lower(name) = lower(?)",
        (instance, name),
    ).fetchone()
    if taken:
        raise LearnedRefused(Refused.NAME_TAKEN)
    cur = conn.execute(
        "INSERT INTO learned_tags(instance, name, source_kind, source_name, phrase,"
        " check_state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
        (instance, name, kind.value, source, words, now, now),
    )
    _audit(conn, "learned.create")
    return int(cur.lastrowid or 0)


def change_source(
    conn: sqlite3.Connection, learned_id: int, kind: str, source: str, parent: str
) -> None:
    """Point a learned tag at other examples. It needs a new check."""
    k, src = clean_source(kind, source, parent)
    with tx(conn):
        row(conn, learned_id)
        if _busy(conn, learned_id):
            raise LearnedRefused(Refused.BUSY)
        conn.execute(
            "UPDATE learned_tags SET source_kind = ?, source_name = ?, source_id = NULL,"
            " check_state = 'pending', check_code = NULL, check_count = NULL, updated_at = ?"
            " WHERE id = ?",
            (k.value, src, utcnow(), learned_id),
        )
        conn.execute("DELETE FROM learned_examples WHERE learned_id = ?", (learned_id,))
        _audit(conn, "learned.source")


def set_phrase(conn: sqlite3.Connection, learned_id: int, phrase: str | None) -> bool:
    """Change (or clear, with None) the words. What is on does not change: the
    next learn uses them and makes a new version, which needs switching on and
    a new dry run like any other. Returns True if the words changed."""
    words = clean_phrase(phrase)
    with tx(conn):
        t = row(conn, learned_id)
        if _busy(conn, learned_id):
            raise LearnedRefused(Refused.BUSY)
        if t["phrase"] == words:
            return False
        conn.execute(
            "UPDATE learned_tags SET phrase = ?, updated_at = ? WHERE id = ?",
            (words, utcnow(), learned_id),
        )
        _audit(conn, "learned.phrase")
    return True


def recheck(conn: sqlite3.Connection, learned_id: int) -> None:
    with tx(conn):
        row(conn, learned_id)
        conn.execute(
            "UPDATE learned_tags SET check_state = 'pending', check_code = NULL,"
            " updated_at = ? WHERE id = ? AND check_state != 'running'",
            (utcnow(), learned_id),
        )


def row(conn: sqlite3.Connection, learned_id: int) -> sqlite3.Row:
    r = conn.execute("SELECT * FROM learned_tags WHERE id = ?", (learned_id,)).fetchone()
    if r is None:
        raise KeyError("learned")
    return r


def version_row(conn: sqlite3.Connection, learned_id: int, version: int) -> sqlite3.Row:
    r = conn.execute(
        "SELECT * FROM learned_versions WHERE learned_id = ? AND version = ?",
        (learned_id, version),
    ).fetchone()
    if r is None:
        raise LearnedRefused(Refused.NO_VERSION)
    return r


def next_version(conn: sqlite3.Connection, learned_id: int) -> int:
    r = conn.execute(
        "SELECT COALESCE(MAX(version), 0) FROM learned_versions WHERE learned_id = ?",
        (learned_id,),
    ).fetchone()
    return int(r[0]) + 1


def active(conn: sqlite3.Connection, instance: str) -> list[Active]:
    rows = conn.execute(
        "SELECT t.id, t.instance, t.name, v.version, v.weights, v.threshold"
        " FROM learned_tags t JOIN learned_versions v"
        " ON v.learned_id = t.id AND v.version = t.active_version"
        " WHERE t.instance = ? ORDER BY t.id",
        (instance,),
    )
    return [
        Active(
            id=int(r["id"]),
            instance=r["instance"],
            name=r["name"],
            version=int(r["version"]),
            weights=int(r["weights"]),
            threshold=float(r["threshold"]),
        )
        for r in rows
    ]


def fingerprint(conn: sqlite3.Connection, instance: str) -> str | None:
    """A hash of the learned tags that are on for ``instance`` (None if none).

    Joins the tag job's rules version, so a live run needs a dry run of the
    same learned versions, and tag new uploads waits after a change.
    """
    items = [[a.id, a.version, a.name] for a in active(conn, instance)]
    if not items:
        return None
    body = json.dumps(items, separators=(",", ":")).encode()
    return "lrn-" + hashlib.sha256(body).hexdigest()[:16]


def nudge(conn: sqlite3.Connection, learned_id: int, threshold: float, *, actor: str) -> int:
    """A new version with the same weights and another threshold (one of the
    curve's steps). Returns the new version number. It is not switched on."""
    with tx(conn):
        t = row(conn, learned_id)
        base_v = t["active_version"] or _latest(conn, learned_id)
        if base_v is None:
            raise LearnedRefused(Refused.NO_VERSION)
        base = version_row(conn, learned_id, int(base_v))
        steps = [float(s["at"]) for s in json.loads(base["curve"])["steps"]]
        if not any(abs(threshold - s) < 1e-9 for s in steps):
            raise LearnedRefused(Refused.STEP)
        v = next_version(conn, learned_id)
        conn.execute(
            "INSERT INTO learned_versions(learned_id, version, weights, job_id, clip, probe,"
            " threshold, curve, examples, others, seeded, created_at)"
            " SELECT learned_id, ?, weights, job_id, clip, probe, ?, curve, examples, others,"
            " seeded, ?"
            " FROM learned_versions WHERE learned_id = ? AND version = ?",
            (v, threshold, utcnow(), learned_id, int(base_v)),
        )
        _audit(conn, "learned.nudge", actor=actor)
    return v


def _latest(conn: sqlite3.Connection, learned_id: int) -> int | None:
    r = conn.execute(
        "SELECT MAX(version) FROM learned_versions WHERE learned_id = ?", (learned_id,)
    ).fetchone()
    return None if r[0] is None else int(r[0])


def switch(conn: sqlite3.Connection, learned_id: int, version: int | None, *, actor: str) -> int:
    """Turn a version on (or the learned tag off, with None). Database only.

    Recorded in the ledger like a model switch, so History shows it and it
    can be switched back. The tag plan changes with it, so the next live tag
    run needs a new dry run and tag new uploads waits for one.
    """
    with tx(conn):
        t = row(conn, learned_id)
        if version is not None:
            version_row(conn, learned_id, version)
        if _busy(conn, learned_id):
            raise LearnedRefused(Refused.BUSY)
        before = t["active_version"]
        if before == version:
            raise LearnedRefused(Refused.CHANGED)
        jid = _job(conn, t["instance"], {"learned": learned_id, "step": "switch"})
        conn.execute(
            "UPDATE learned_tags SET active_version = ?, updated_at = ? WHERE id = ?",
            (version, utcnow(), learned_id),
        )
        record(
            conn,
            jid,
            0,
            Change(
                instance=t["instance"],
                asset_id=None,
                action=Action.LEARNED_SWITCH,
                target=model_name(learned_id),
                before=before,
                after=version,
            ),
        )
        _audit(conn, "learned.switch", jid, actor=actor)
    return jid


def undo_switch(conn: sqlite3.Connection, job_id: int, *, live: bool, actor: str) -> dict[str, Any]:
    """Switch back to the version that was on before ``job_id``. Dry run unless live."""
    r = conn.execute(
        "SELECT * FROM ledger WHERE job_id = ? AND action = ? AND undone_by IS NULL"
        " ORDER BY id DESC LIMIT 1",
        (job_id, Action.LEARNED_SWITCH.value),
    ).fetchone()
    if r is None:
        raise LearnedRefused(Refused.NOTHING)
    lid = int(str(r["target"]).split("-", 1)[1])
    before = json.loads(r["before"]) if r["before"] is not None else None
    after = json.loads(r["after"]) if r["after"] is not None else None
    t = row(conn, lid)
    if t["active_version"] != after:
        raise LearnedRefused(Refused.CHANGED)
    out: dict[str, Any] = {"learned": lid, "from": after, "to": before, "live": live}
    if not live:
        return out
    with tx(conn):
        if _busy(conn, lid):
            raise LearnedRefused(Refused.BUSY)
        ujid = _job(conn, t["instance"], {"learned": lid, "step": "undo", "target": job_id})
        conn.execute(
            "UPDATE learned_tags SET active_version = ?, updated_at = ? WHERE id = ?",
            (before, utcnow(), lid),
        )
        conn.execute("UPDATE ledger SET undone_by = ? WHERE id = ?", (ujid, r["id"]))
        _audit(conn, "learned.switch.undo", ujid, actor=actor)
    out["job"] = ujid
    return out


def remove(conn: sqlite3.Connection, learned_id: int, *, actor: str) -> None:
    """Delete a learned tag that is off. Its versions, scores and answers go too;
    tags it wrote stay until a tag run removes them (it is no longer planned) or undo."""
    from . import answers
    from .embed import drop_unused

    with tx(conn):
        t = row(conn, learned_id)
        if t["active_version"] is not None:
            raise LearnedRefused(Refused.BUSY)
        if _busy(conn, learned_id):
            raise LearnedRefused(Refused.BUSY)
        answers.delete(conn, learned_id)
        conn.execute("DELETE FROM learned_examples WHERE learned_id = ?", (learned_id,))
        conn.execute("DELETE FROM learned_versions WHERE learned_id = ?", (learned_id,))
        conn.execute(
            "DELETE FROM scores WHERE instance = ? AND model = ?",
            (t["instance"], model_name(learned_id)),
        )
        conn.execute("DELETE FROM learned_tags WHERE id = ?", (learned_id,))
        drop_unused(conn, t["instance"])
        _audit(conn, "learned.remove", actor=actor)


def _job(conn: sqlite3.Connection, instance: str, params: dict[str, Any]) -> int:
    """A finished database-only job row (switches), inside the caller's transaction."""
    now = utcnow()
    cur = conn.execute(
        "INSERT INTO jobs(kind, instance, mode, state, counters, params, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, '{}', ?, ?, ?)",
        (
            JobKind.LEARN.value,
            instance,
            JobMode.LIVE.value,
            JobState.DONE.value,
            json.dumps(params, sort_keys=True),
            now,
            now,
        ),
    )
    return int(cur.lastrowid or 0)


def _audit(
    conn: sqlite3.Connection, action: str, job_id: int | None = None, *, actor: str = "api"
) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, ?, ?, ?)",
        (utcnow(), actor, action, job_id),
    )


# -- what the page shows ------------------------------------------------------------


def _version_view(r: sqlite3.Row, phrase: str | None) -> dict[str, Any]:
    curve = json.loads(r["curve"])
    return {
        "seeded": r["seeded"] is not None,
        "words_changed": r["seeded"] != phrase_mark(phrase),
        "version": int(r["version"]),
        "weights": int(r["weights"]),
        "threshold": float(r["threshold"]),
        "examples": int(r["examples"]),
        "others": int(r["others"]),
        "created_at": r["created_at"],
        "job": r["job_id"],
        "curve": curve,
    }


def listing(conn: sqlite3.Connection, instance: str | None = None) -> list[dict[str, Any]]:
    """Learned tags for the signed-in page: names (the operator's own), states, counts."""
    where, args = ("WHERE instance = ?", [instance]) if instance else ("", [])
    out = []
    for t in conn.execute(
        f"SELECT * FROM learned_tags {where} ORDER BY instance, id",  # noqa: S608
        args,
    ):
        versions = [
            _version_view(v, t["phrase"])
            for v in conn.execute(
                "SELECT * FROM learned_versions WHERE learned_id = ? ORDER BY version",
                (t["id"],),
            )
        ]
        job = conn.execute(
            "SELECT id, state, pause_reason, counters FROM jobs WHERE kind = ? AND mode = ?"
            " AND json_extract(params, '$.learned') = ?"
            " AND json_extract(params, '$.step') != 'ask' ORDER BY id DESC LIMIT 1",
            (JobKind.LEARN.value, JobMode.DRY_RUN.value, t["id"]),
        ).fetchone()
        scored = conn.execute(
            "SELECT COUNT(*) FROM scores s JOIN learned_versions v ON v.learned_id = ?"
            " AND v.version = ? WHERE s.instance = ? AND s.model = ?"
            " AND s.model_version = 'w' || v.weights",
            (
                t["id"],
                t["active_version"] or _latest(conn, t["id"]) or 0,
                t["instance"],
                model_name(t["id"]),
            ),
        ).fetchone()[0]
        out.append(
            {
                "id": int(t["id"]),
                "instance": t["instance"],
                "name": t["name"],
                "phrase": t["phrase"],
                "family": LEARNED_FAMILY,
                "source": {"kind": t["source_kind"], "name": t["source_name"]},
                "check": {
                    "state": t["check_state"],
                    "code": t["check_code"],
                    "items": t["check_count"],
                },
                "active_version": t["active_version"],
                "versions": versions,
                "items_scored": int(scored),
                "job": None
                if job is None
                else {
                    "id": int(job["id"]),
                    "state": job["state"],
                    "reason": job["pause_reason"],
                    "counts": json.loads(job["counters"] or "{}"),
                },
            }
        )
    return out
