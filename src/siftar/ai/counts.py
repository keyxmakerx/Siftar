"""Items per tag, for AI apps. Counted by the worker, served by the web page.

Only the worker can ask Immich which items carry a hidden tag, so it does the
counting, when an app asked and the last count is too old. An item counts only
if

* the last library check still saw it,
* the child-safety check has cleared it (check/gate.py), and
* it carries no tag whose items are hidden, by Siftar's ledger and by asking
  Immich, which also knows the tags the operator put on by hand.

A count is stored with the version of everything it depends on. The web page
serves it only while that version is still true: hide one more tag and the old
count is gone at once. If anything fails there is no count.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable

from .. import safelog
from ..check import gate
from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..immich.client import ImmichClient
from ..instances import verify
from ..inventory import seen_since
from ..ledger import Action
from ..safelog import Event, Ref
from ..tagging import registry
from ..tagging.job import model_versions
from ..tagging.vocab import load_mapping
from . import names
from .hidden import Hidden, load

COUNTED = Event("ai.counted")
MAX_AGE = _dt.timedelta(hours=1)
WANTED_KV = "ai.counts_wanted:"


def want(conn: sqlite3.Connection, instance: str) -> None:
    """Ask the worker for a new count. Call in a transaction."""
    kv_set(conn, WANTED_KV + instance, utcnow())


def version(conn: sqlite3.Connection, cfg: Config, h: Hidden, instance: str) -> str | None:
    """What a count depends on. None: the mapping can't be read, so no count."""
    try:
        models = gate.fingerprint(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        return None
    held = conn.execute(
        "SELECT COUNT(*) FROM safety_holds WHERE instance = ?", (instance,)
    ).fetchone()[0]
    return hashlib.sha256(
        json.dumps([h.version(), models, held, seen_since(conn, instance)]).encode()
    ).hexdigest()[:16]


def stored(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, int] | None:
    """The last count, if it is recent and nothing it depends on changed."""
    row = conn.execute("SELECT * FROM ai_counts WHERE instance = ?", (instance,)).fetchone()
    if row is None:
        return None
    h = names.filters(conn, cfg)
    now = version(conn, cfg, h, instance)
    age = _dt.datetime.now(_dt.UTC) - _dt.datetime.fromisoformat(row["at"])
    if now is None or row["version"] != now or age > MAX_AGE:
        return None
    # Names go through the one filter again on their way out.
    seen = set(names.tags(conn, cfg, instance))
    return {t: int(n) for t, n in json.loads(row["body"]).items() if t in seen}


def tend(
    conn: sqlite3.Connection, cfg: Config, client_factory: Callable[[Config, str], ImmichClient]
) -> int:
    """Worker side: make the counts asked for. Returns how many servers were counted."""
    from . import store

    done = 0
    for inst in cfg.instances:
        key = WANTED_KV + inst.name
        if kv_get(conn, key) is None:
            continue
        with tx(conn):  # taken first: a count that fails is not tried for ever
            kv_set(conn, key, None)
        if not store.enabled(conn):
            continue
        with client_factory(cfg, inst.name) as client:
            verify(conn, inst.name, client)
            n = count(conn, cfg, inst.name, client)
        safelog.emit(COUNTED, instance=Ref(inst.name), items=n)
        done += 1
    return done


def count(conn: sqlite3.Connection, cfg: Config, instance: str, client: ImmichClient) -> int:
    """Count and store. Returns how many items counted."""
    from ..tagging import layer as tag_layer

    h = load(conn, cfg.siftar.parent_tag, tag_layer.load(conn))
    now = version(conn, cfg, h, instance)
    try:
        need = gate.safety_set(cfg, model_versions(conn, load_mapping(cfg.tagging.mapping)))
    except (OSError, ValueError):
        need = None
    out: Counter[str] = Counter()
    cleared = 0
    if now is not None and need:
        away = _hidden_items(conn, h, client)
        by_id = registry.reverse(conn, instance)
        for asset_id, tag_ids in _written(conn, instance).items():
            # An id with no name any more can't be compared with the hidden tags.
            if asset_id in away or any(t not in by_id or h.items(by_id[t]) for t in tag_ids):
                continue
            if not gate.clear(conn, instance, asset_id, need):
                continue
            cleared += 1
            out.update(by_id[t] for t in tag_ids if not h.name(by_id[t]))
    with tx(conn):
        # The version is the one read before counting: a tag hidden meanwhile
        # makes this count out of date already.
        conn.execute(
            "INSERT INTO ai_counts(instance, version, at, body) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(instance) DO UPDATE SET version = excluded.version,"
            " at = excluded.at, body = excluded.body",
            (instance, now or "", utcnow(), json.dumps(dict(out), sort_keys=True)),
        )
    return cleared


def _written(conn: sqlite3.Connection, instance: str) -> dict[str, set[str]]:
    """Item -> ids of the tags Siftar has on it, for items the last library check
    still saw."""
    out: dict[str, set[str]] = defaultdict(set)
    for r in conn.execute(
        "SELECT l.asset_id, l.action, l.target FROM ledger l JOIN assets a"
        " ON a.instance = l.instance AND a.asset_id = l.asset_id AND a.seen_at >= ?"
        " WHERE l.instance = ? AND l.undone_by IS NULL AND l.target IS NOT NULL"
        " AND l.action IN (?, ?) ORDER BY l.id",
        (seen_since(conn, instance), instance, Action.TAG_ADD.value, Action.TAG_REMOVE.value),
    ):
        if r["action"] == Action.TAG_ADD.value:
            out[r["asset_id"]].add(r["target"])
        else:
            out[r["asset_id"]].discard(r["target"])
    return {a: t for a, t in out.items() if t}


def _hidden_items(conn: sqlite3.Connection, h: Hidden, client: ImmichClient) -> set[str]:
    """Ids of the items that carry a tag whose items are hidden, from Immich."""
    if not h.rows:
        return set()
    found = client.tags_matching(h.name)
    with tx(conn):
        for key, scope in h.rows:
            one = Hidden(((key, scope),), h.parent, ())
            conn.execute(
                "UPDATE ai_hidden SET matched = ? WHERE tag_key = ?",
                (sum(1 for t in found if one.name(t)), key),
            )
    tops = {t: i for t, i in found.items() if h.items(t)}
    out: set[str] = set()
    for tag, tag_id in tops.items():
        # Immich counts a tag below another as that one: ask for the top one only.
        if any(tag.startswith(other + "/") for other in tops):
            continue
        for page, _ in client.iter_assets(tag_ids=[tag_id]):
            out.update(a.id for a in page)
    return out
