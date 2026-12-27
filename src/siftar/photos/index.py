"""What the Photos page sorts by, worked out ahead by the worker.

For each item some model has scored: whether its scores clear it, stop it or
leave that open (check/gate.py), and how sure the models are of each tag. It
reads every score of an item, which takes too long to do for a whole library
when a page is opened. New scores, other models or another mapping make an
item's line stale, and it is worked out again.

Holds, birthdays and the leave-alone list aren't in here: the page asks for
those as they are when it is opened.
"""

from __future__ import annotations

import enum
import hashlib
import json
import sqlite3
from typing import Any

from ..check import gate
from ..config import Config
from ..db import kv_get, kv_set, tx
from ..tagging import scores
from ..tagging.job import _Planner, model_categories, model_versions, tag_rules_version
from ..tagging.plan import Resolver
from ..tagging.vocab import Mapping, load_mapping

MARGIN = 0.15  # a tag's score is kept from this far below its cutoff
SLICE = 25


class State(enum.StrEnum):
    CLEAR = "clear"  # every child-safety model looked, and none stops it
    OPEN = "open"  # one still has to look: no picture, and nothing to correct
    STOPPED = "stopped"  # only ever a count


def _key(instance: str) -> str:
    return f"photos.basis.{instance}"


def basis(conn: sqlite3.Connection, instance: str) -> dict[str, Any] | None:
    """What the worker last went by: ``need``, the child-safety models a picture
    must have been scored by (None: there are none), and ``models``, the
    fingerprint of the models then. Only the worker can read model files."""
    try:
        doc = json.loads(kv_get(conn, _key(instance)) or "null")
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def current(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, str] | None:
    """The models that must have scored a picture, if that is still so.
    None: no picture may be shown now."""
    doc = basis(conn, instance)
    if doc is None or not doc["need"]:
        return None
    try:
        now = gate.fingerprint(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        return None
    return dict(doc["need"]) if doc["models"] == now else None


class Indexer:
    """Works for one server, a slice at a time."""

    def __init__(self, conn: sqlite3.Connection, cfg: Config, instance: str) -> None:
        self.conn, self.cfg, self.instance = conn, cfg, instance
        self.need: dict[str, str] | None = None
        self.versions: dict[str, str] = {}
        self.resolver: Resolver | None = None
        self.categories: dict[str, dict[str, str]] | None = None
        try:
            mapping: Mapping | None = load_mapping(cfg.tagging.mapping)
        except (OSError, ValueError):
            mapping = None
        models = ""
        rules = ""
        if mapping is not None:
            versions = model_versions(conn, mapping)
            self.need = gate.safety_set(cfg, versions)
            if mapping.categories:
                self.categories = model_categories(cfg, versions)
            planner = _Planner(conn, cfg, instance, mapping, versions, self.categories)
            self.versions = planner.all_versions
            self.resolver = Resolver(planner.mapping, planner.layer)
            models = gate.fingerprint(conn, mapping)
            rules = tag_rules_version(conn, cfg.tagging.mapping, instance)
        body = json.dumps([models, rules, self.need], sort_keys=True).encode()
        self.basis = hashlib.sha256(body).hexdigest()[:16]
        doc = json.dumps({"models": models, "need": self.need}, sort_keys=True)
        if kv_get(conn, _key(instance)) != doc:
            with tx(conn):
                kv_set(conn, _key(instance), doc)

    def step(self) -> int:
        """Work out a few stale items. Returns how many; 0 when all is current."""
        rows = self.conn.execute(
            "SELECT s.asset_id, s.at, s.n FROM (SELECT asset_id, MAX(created_at) AS at,"
            " COUNT(*) AS n FROM scores WHERE instance = ? GROUP BY asset_id) s"
            " LEFT JOIN photo_items p ON p.instance = ? AND p.asset_id = s.asset_id"
            " WHERE p.asset_id IS NULL OR p.basis != ? OR p.scored_at != s.at"
            " OR p.scored_by != s.n LIMIT ?",
            (self.instance, self.instance, self.basis, SLICE),
        ).fetchall()
        done = [(r, *self._one(r["asset_id"])) for r in rows]
        with tx(self.conn):
            for r, state, sure in done:
                a = r["asset_id"]
                self.conn.execute(
                    "INSERT OR REPLACE INTO photo_items(instance, asset_id, state, basis,"
                    " scored_at, scored_by) VALUES (?, ?, ?, ?, ?, ?)",
                    (self.instance, a, state.value, self.basis, r["at"], r["n"]),
                )
                self.conn.execute(
                    "DELETE FROM photo_sure WHERE instance = ? AND asset_id = ?",
                    (self.instance, a),
                )
                self.conn.executemany(
                    "INSERT INTO photo_sure(instance, asset_id, tag, score, cutoff)"
                    " VALUES (?, ?, ?, ?, ?)",
                    [(self.instance, a, t, s, c) for t, (s, c) in sure.items()],
                )
        return len(rows)

    def _one(self, asset_id: str) -> tuple[State, dict[str, tuple[float, float]]]:
        ok = gate.by_scores(self.conn, self.instance, asset_id, self.need or {})
        if ok is False:
            return State.STOPPED, {}
        state = State.OPEN if ok is None else State.CLEAR
        sure: dict[str, tuple[float, float]] = {}
        if self.resolver is None:
            return state, sure
        for o in scores.get(self.conn, self.instance, asset_id, self.versions, self.categories):
            if o.judge:
                continue  # it answers yes or no, which is no measure
            for c in self.resolver.candidates(o, margin=MARGIN):
                if c.blocked:
                    continue
                had = sure.get(c.path)
                if had is None or over(c.score, c.threshold) > over(*had):
                    sure[c.path] = (c.score, c.threshold)
        return state, sure


def over(score: float, cutoff: float) -> float:
    """How far above its cutoff a score is: 0 at the cutoff, 1 at the top. Models
    don't share a scale, so this is what "least sure" goes by."""
    return (score - cutoff) / max(1.0 - cutoff, 0.01)
