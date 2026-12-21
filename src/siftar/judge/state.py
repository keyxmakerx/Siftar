"""Which judges are on, when they may run, and which questions were asked.

All of it is switches, versions and keyed hashes in the ``kv`` table.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable

from ..db import kv_get, kv_set, tx
from ..models import store as mstore
from . import questions as q

ON_PREFIX = "judge.on."
NIGHTLY_KV = "judge.nightly"  # start a run by itself in the night window
ALLDAY_KV = "judge.allday"  # run in the daytime too, giving way to other jobs
TESTED_KV = "judge.tested"  # the model load that last passed the shapes test
SETS_KV = "judge.sets"  # question-set id -> its question labels (keyed hashes)
MAX_SETS = 40

PROMPT_VERSION = 1  # bump when client.py's wording or answer format changes
SURE = 0.9
MAYBE = 0.3
THRESHOLD = 0.5  # what a judge's answer must reach to back a tag: "sure" only


def is_on(conn: sqlite3.Connection, model: str) -> bool:
    return kv_get(conn, ON_PREFIX + model) == "1"


def set_on(conn: sqlite3.Connection, model: str, on: bool) -> None:
    with tx(conn):
        kv_set(conn, ON_PREFIX + model, "1" if on else None)
        if not on and not _on(conn):
            kv_set(conn, NIGHTLY_KV, None)
            kv_set(conn, ALLDAY_KV, None)


def _on(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT key FROM kv WHERE substr(key, 1, ?) = ? AND value = '1' ORDER BY key",
        (len(ON_PREFIX), ON_PREFIX),
    )
    return [r["key"][len(ON_PREFIX) :] for r in rows]


def switched_on(conn: sqlite3.Connection) -> list[str]:
    return _on(conn)


def flag(conn: sqlite3.Connection, key: str) -> bool:
    return kv_get(conn, key) == "1"


def set_flag(conn: sqlite3.Connection, key: str, on: bool) -> None:
    with tx(conn):
        kv_set(conn, key, "1" if on else None)


def answers_version(model_version: str) -> str:
    """The version a judge's scores are kept under: the model's and the prompt's."""
    return f"{model_version}-p{PROMPT_VERSION}"


def active(conn: sqlite3.Connection) -> dict[str, str]:
    """Judges that count for tags now: name -> the version of their answers."""
    out = {}
    for name in _on(conn):
        v = mstore.active_version(conn, name)
        if v is not None:
            out[name] = answers_version(v)
    return out


def fingerprint(conn: sqlite3.Connection) -> str | None:
    """A hash of the judges that are on (None: none). Part of the tag job's
    rules version; the questions are covered by the mapping's own hash."""
    on = active(conn)
    if not on:
        return None
    body = json.dumps(sorted(on.items()), separators=(",", ":")).encode()
    return "jdg-" + hashlib.sha256(body).hexdigest()[:16]


# -- question sets --------------------------------------------------------------
# A picture's stored answers name only the tags that apply, so they also say
# which set of questions was asked. When the mapping changes, only the new
# questions are asked again, which matters when a library takes weeks.


def _sets(conn: sqlite3.Connection) -> dict[str, list[str]]:
    try:
        raw = json.loads(kv_get(conn, SETS_KV) or "{}")
    except ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}


def sets(conn: sqlite3.Connection) -> dict[str, frozenset[str]]:
    return {k: frozenset(v) for k, v in _sets(conn).items()}


def remember_set(conn: sqlite3.Connection, labels: Iterable[str]) -> str:
    """Keep a question set, newest last. Call inside a transaction."""
    labels = sorted(set(labels))
    sid = q.set_id(labels)
    have = _sets(conn)
    if sid not in have:
        have[sid] = labels
        for old in list(have)[:-MAX_SETS]:
            del have[old]  # pictures asked that set are simply asked again
        kv_set(conn, SETS_KV, json.dumps(have, separators=(",", ":")))
    return sid
