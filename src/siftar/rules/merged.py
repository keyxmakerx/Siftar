"""Rules and merged tags (see tagging/layer.py).

The rules file is not rewritten when tags are merged. Each run reads the
rule's tags and the item's tags through the merges, so a rule matches the
same before and after the tag run that moves the tags in Immich.

A rule that sends items to the trash is the exception: merging another tag
into one it names would make it trash more. Such a rule waits until the
operator confirms it for exactly these merges; its dry run shows the counts.

It also waits, with no way round, while the server's tags may still come from
a merge that was split or undone, until a full tag run has put them right
(tagging/settle.py).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Collection

from ..db import tx, utcnow
from ..tagging import settle
from ..tagging.layer import Layer
from .model import Rule, Rules


def _follow(tags: list[str], layer: Layer) -> list[str]:
    return list(dict.fromkeys(layer.tag(t) for t in tags))


def follow(rules: Rules, layer: Layer) -> Rules:
    """The rules with every tag as it is written now."""
    if not layer.merges:
        return rules
    out = [
        r.model_copy(
            update={
                "when": r.when.model_copy(
                    update={k: _follow(getattr(r.when, k), layer) for k in ("all", "any", "none")}
                )
            }
        )
        for r in rules.rules
    ]
    return rules.model_copy(update={"rules": out})


def fingerprint(rule: Rule, layer: Layer) -> str | None:
    """Which merges a trash rule depends on, as a hash. None: no merged tag."""
    tags = {layer.tag(t) for t in (*rule.when.all, *rule.when.any, *rule.when.none)}
    parts = sorted((old, into) for old, into in layer.merges.items() if into in tags)
    if not parts:
        return None
    body = json.dumps([rule.when.tags_only(), parts], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def held(conn: sqlite3.Connection, rules: Rules, layer: Layer) -> dict[int, str]:
    """Trash rules waiting for the operator: index in the file -> fingerprint."""
    out: dict[int, str] = {}
    for i, r in enumerate(rules.rules):
        if not r.enabled or not r.then.trash:
            continue
        fp = fingerprint(r, layer)
        if fp is None:
            continue
        ok = conn.execute("SELECT 1 FROM mapping_trash_ok WHERE fingerprint = ?", (fp,)).fetchone()
        if ok is None:
            out[i] = fp
    return out


def unsettled(conn: sqlite3.Connection, instance: str, rules: Rules, layer: Layer) -> set[int]:
    """Trash rules (index in the file) naming a tag that some items on this
    server may carry, or lack, because of a merge that no longer applies."""
    names = {layer.tag(t) for pair in settle.stale(conn, instance, layer) for t in pair}
    return {
        i
        for i, r in enumerate(rules.rules)
        if r.enabled
        and r.then.trash
        and names & {layer.tag(t) for t in (*r.when.all, *r.when.any, *r.when.none)}
    }


def without(rules: Rules, indexes: Collection[int]) -> Rules:
    """Switched off, not taken out: every other rule keeps its place."""
    out = [
        r.model_copy(update={"enabled": r.enabled and i not in indexes})
        for i, r in enumerate(rules.rules)
    ]
    return rules.model_copy(update={"rules": out})


def confirm(conn: sqlite3.Connection, fingerprint: str) -> None:
    with tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO mapping_trash_ok(fingerprint, at) VALUES (?, ?)",
            (fingerprint, utcnow()),
        )
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
            (utcnow(), "mapping.trash_ok"),
        )
