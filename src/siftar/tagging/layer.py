"""Changes to the tag mapping saved from the web page, on top of mapping.toml.

The mapping file is the operator's own, often with their comments, and is
mounted read-only. It is never rewritten. What the page changes is kept here,
in Siftar's database, and applied when a tag plan is made:

* **Merges**: one tag path is written as another. Labels keep feeding the tag
  their rule names; only the name written changes, so splitting is exact.
  Merges are kept flat: a tag that others were merged into can be merged on,
  and they all follow.
* **Cutoffs**: a threshold for one (model, label), which wins over the
  rule's and the family's, also for labels that a category rule covers.
* **Agreement**: how many different models must back a tag, which wins over
  the mapping's ``min_sources``.

Every save names the version it started from (so two open pages can't undo
each other's work), is checked first, keeps the state it replaced and can be
undone while nothing was saved after it. The layer's version is part of the
tag rules version, so any change needs a new dry run before a live run.

Labels and tags that suggest a minor are refused here, whatever the change.
The child-safety check itself reads the models' own labels, before any of
this is applied (see plan.py), so nothing here can weaken it.

Tag and label names are the operator's settings: kept in the database, shown
to the signed-in page, never logged, reported or audited.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from collections.abc import Mapping as MappingT
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .. import safelog
from ..db import tx, utcnow
from ..safelog import Event
from .safety import indicates_minor
from .vocab import MAX_SOURCES, Mapping, ModelName, TagPath, load_mapping

SAVED = Event("mapping.layer.saved")
RESTORED = Event("mapping.layer.restored")

MAX_ENTRIES = 20_000  # of each kind
MAX_CHANGES = 2_000  # in one save
# Scores below this are not kept (scoring/scorer.py), so a lower cutoff would
# promise something no stored score can show.
MIN_CUTOFF = 0.05

# Problem codes the page turns into plain words. Fixed in code, never data.
CODES = frozenset(
    {
        "tag_group_unknown",  # the group isn't in the operator's mapping
        "name_refused",  # a tag or label that suggests a minor
        "same_tag",  # merging a tag into itself
        "already_merged",  # it is part of another tag now: split it first
        "not_merged",  # nothing to split
        "cutoff_range",
        "agreement_range",
        "learned_model",  # a taught tag has its own strictness
        "too_many",
    }
)


class LayerRefused(Exception):  # noqa: N818 - reads better at the call site
    """A save or undo that Siftar won't do. ``code`` is fixed text."""

    def __init__(self, code: str, problems: list[dict[str, Any]] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.problems = problems or []


@dataclass(frozen=True)
class Layer:
    """The saved changes. Tag paths are relative to the parent tag."""

    merges: MappingT[str, str] = field(default_factory=dict)  # tag -> tag it is part of
    cutoffs: MappingT[tuple[str, str], float] = field(default_factory=dict)
    agreement: MappingT[str, int] = field(default_factory=dict)

    def tag(self, path: str) -> str:
        """The tag ``path`` is written as."""
        return self.merges.get(path, path)

    def full(self, path: str, parent: str) -> str:
        """The same for a full path under the parent tag."""
        head = parent + "/"
        return head + self.tag(path[len(head) :]) if path.startswith(head) else path

    def sources_needed(self, path: str, family: str, mapping: Mapping) -> int:
        got = self.agreement.get(path)
        return got if got is not None else mapping.sources_needed(path, family)

    def merged(self) -> frozenset[str]:
        """Every tag that is part of a merge, on either side."""
        return frozenset(self.merges) | frozenset(self.merges.values())

    def dump(self) -> dict[str, Any]:
        return {
            "merges": dict(sorted(self.merges.items())),
            "cutoffs": [[m, lb, at] for (m, lb), at in sorted(self.cutoffs.items())],
            "agreement": dict(sorted(self.agreement.items())),
        }


EMPTY = Layer()


def _parse(d: dict[str, Any]) -> Layer:
    return Layer(
        merges=dict(d["merges"]),
        cutoffs={(m, lb): float(at) for m, lb, at in d["cutoffs"]},
        agreement={t: int(n) for t, n in d["agreement"].items()},
    )


def _hash(body: Any) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def load(conn: sqlite3.Connection) -> Layer:
    return Layer(
        merges={
            r["from_tag"]: r["into_tag"]
            for r in conn.execute("SELECT from_tag, into_tag FROM mapping_merges")
        },
        cutoffs={
            (r["model"], r["label"]): float(r["threshold"])
            for r in conn.execute("SELECT model, label, threshold FROM mapping_cutoffs")
        },
        agreement={
            r["tag"]: int(r["min_sources"])
            for r in conn.execute("SELECT tag, min_sources FROM mapping_agreement")
        },
    )


def version(layer: Layer) -> str | None:
    """None when nothing is saved, so rules versions from before stay the same."""
    if not (layer.merges or layer.cutoffs or layer.agreement):
        return None
    return "lay-" + _hash(layer.dump())


def merges_version(layer: Layer) -> str | None:
    """What a rules run depends on: only the merges."""
    return "mrg-" + _hash(dict(layer.merges)) if layer.merges else None


# -- changes ------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Label = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class Merge(_Strict):
    op: Literal["merge"]
    tags: list[TagPath] = Field(min_length=1, max_length=200)
    into: TagPath


class Split(_Strict):
    """Take ``tag`` out of the tag it is part of, or, for a tag others are
    part of, take all of them out."""

    op: Literal["split"]
    tag: TagPath


class Cutoff(_Strict):
    op: Literal["cutoff"]
    model: ModelName
    label: Label
    at: float | None  # None: back to the mapping's


class Agree(_Strict):
    op: Literal["agree"]
    tag: TagPath
    models: int | None  # None: back to the mapping's


Change = Annotated[Merge | Split | Cutoff | Agree, Field(discriminator="op")]


class Changes(_Strict):
    base: str | None = None  # the layer version the page started from
    changes: list[Change] = Field(min_length=1, max_length=MAX_CHANGES)


def _families(path: Path) -> frozenset[str]:
    from ..learned import LEARNED_FAMILY

    try:
        return frozenset(load_mapping(path).families) | {LEARNED_FAMILY}
    except (OSError, ValueError):
        raise LayerRefused("mapping_missing") from None


def _apply(
    layer: Layer, changes: Iterable[Change], families: frozenset[str]
) -> tuple[Layer, list[dict[str, Any]]]:
    from ..learned import is_learned

    merges = dict(layer.merges)
    cutoffs = dict(layer.cutoffs)
    agreement = dict(layer.agreement)
    problems: list[dict[str, Any]] = []
    for i, c in enumerate(changes):
        code = None
        if isinstance(c, Merge):
            paths = [*c.tags, c.into]
            if any(indicates_minor(p) for p in paths):
                code = "name_refused"
            elif any(p.split("/", 1)[0] not in families for p in paths):
                code = "tag_group_unknown"
            elif c.into in c.tags:
                code = "same_tag"
            elif any(p in merges for p in paths):
                code = "already_merged"
            else:
                moved = set(c.tags)
                for old, into in list(merges.items()):
                    if into in moved:  # what was part of a merged tag follows it
                        merges[old] = c.into
                merges.update(dict.fromkeys(c.tags, c.into))
        elif isinstance(c, Split):
            if c.tag in merges:
                del merges[c.tag]
            else:
                parts = [old for old, into in merges.items() if into == c.tag]
                if not parts:
                    code = "not_merged"
                for old in parts:
                    del merges[old]
        elif isinstance(c, Cutoff):
            if is_learned(c.model):
                code = "learned_model"
            elif indicates_minor(c.label):
                code = "name_refused"
            elif c.at is None:
                cutoffs.pop((c.model, c.label), None)
            elif not MIN_CUTOFF <= c.at <= 1:
                code = "cutoff_range"
            else:
                cutoffs[(c.model, c.label)] = round(c.at, 4)
        else:
            if indicates_minor(c.tag):
                code = "name_refused"
            elif c.tag.split("/", 1)[0] not in families:
                code = "tag_group_unknown"
            elif c.models is None:
                agreement.pop(c.tag, None)
            elif not 1 <= c.models <= MAX_SOURCES:
                code = "agreement_range"
            else:
                agreement[c.tag] = c.models
        if code is not None:
            problems.append({"change": i, "code": code})
    if max(len(merges), len(cutoffs), len(agreement)) > MAX_ENTRIES:
        problems.append({"change": None, "code": "too_many"})
    return Layer(merges, cutoffs, agreement), problems


def _differ(a: MappingT[Any, Any], b: MappingT[Any, Any]) -> int:
    return sum(1 for k in a.keys() | b.keys() if a.get(k) != b.get(k))


def _summary(old: Layer, new: Layer) -> dict[str, int]:
    return {
        "merged": sum(1 for k in new.merges if k not in old.merges),
        "split": sum(1 for k in old.merges if k not in new.merges),
        "cutoffs_changed": _differ(old.cutoffs, new.cutoffs),
        "agreement_changed": _differ(old.agreement, new.agreement),
    }


def _affected(cfg: Any, old: Layer, new: Layer) -> dict[str, int]:
    """Rules whose tags this save gives another meaning. Counts only."""
    from ..rules.model import load_rules

    changed = {
        t
        for k in old.merges.keys() | new.merges.keys()
        if old.merges.get(k) != new.merges.get(k)
        for t in (k, old.merges.get(k), new.merges.get(k))
        if t is not None
    }
    out = {"rules": 0, "rules_leaving_out_more": 0, "trash_rules": 0}
    try:
        rules = load_rules(cfg.rules.file).rules
    except (OSError, ValueError):
        return out
    for r in rules:
        if not r.enabled or not changed & {*r.when.all, *r.when.any, *r.when.none}:
            continue
        out["rules"] += 1
        out["rules_leaving_out_more"] += int(bool(changed & set(r.when.none)))
        out["trash_rules"] += int(bool(r.then.trash))
    return out


def check(conn: sqlite3.Connection, cfg: Any, body: dict[str, Any]) -> dict[str, Any]:
    """The dry run of a save: problems and counts, nothing written."""
    req = Changes.model_validate(body)
    old = load(conn)
    new, problems = _apply(old, req.changes, _families(cfg.tagging.mapping))
    ok = not problems
    return {
        "ok": ok,
        "problems": problems,
        "summary": {**_summary(old, new), **_affected(cfg, old, new)} if ok else None,
        "version": version(old),
    }


# -- saving and undo ----------------------------------------------------------


def _put(conn: sqlite3.Connection, layer: Layer) -> None:
    for table in ("mapping_merges", "mapping_cutoffs", "mapping_agreement"):
        conn.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed names above
    conn.executemany(
        "INSERT INTO mapping_merges(from_tag, into_tag) VALUES (?, ?)", layer.merges.items()
    )
    conn.executemany(
        "INSERT INTO mapping_cutoffs(model, label, threshold) VALUES (?, ?, ?)",
        [(m, lb, at) for (m, lb), at in layer.cutoffs.items()],
    )
    conn.executemany(
        "INSERT INTO mapping_agreement(tag, min_sources) VALUES (?, ?)", layer.agreement.items()
    )


def _record(conn: sqlite3.Connection, kind: str, old: Layer, new: Layer) -> int:
    cur = conn.execute(
        "INSERT INTO mapping_saves(at, kind, before, after_version) VALUES (?, ?, ?, ?)",
        (utcnow(), kind, json.dumps(old.dump(), sort_keys=True), version(new)),
    )
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
        (utcnow(), f"mapping.{kind}"),
    )
    return int(cur.lastrowid or 0)


def save(conn: sqlite3.Connection, cfg: Any, body: dict[str, Any]) -> int:
    """Check, then save. Returns the save id."""
    req = Changes.model_validate(body)
    families = _families(cfg.tagging.mapping)
    with tx(conn):  # read and write in one transaction: no save slips in between
        old = load(conn)
        if req.base != version(old):
            raise LayerRefused("mapping_changed")
        new, problems = _apply(old, req.changes, families)
        if problems:
            raise LayerRefused("change_invalid", problems)
        if new == old:
            raise LayerRefused("no_change")
        _put(conn, new)
        save_id = _record(conn, "save", old, new)
    safelog.emit(SAVED, save=save_id, **_summary(old, new))
    return save_id


def undo(conn: sqlite3.Connection, save_id: int) -> int:
    """Put back what a save replaced. Only for the latest one still standing."""
    with tx(conn):
        row = conn.execute("SELECT * FROM mapping_saves WHERE id = ?", (save_id,)).fetchone()
        if row is None:
            raise KeyError(save_id)
        if row["undone_by"] is not None:
            raise LayerRefused("already_undone")
        now = load(conn)
        if version(now) != row["after_version"]:
            raise LayerRefused("mapping_changed")
        old = _parse(json.loads(row["before"]))
        _put(conn, old)
        new_id = _record(conn, "undo", now, old)
        conn.execute("UPDATE mapping_saves SET undone_by = ? WHERE id = ?", (new_id, save_id))
    safelog.emit(RESTORED, save=new_id, undone=save_id)
    return new_id


def saves(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    now = version(load(conn))
    rows = conn.execute("SELECT * FROM mapping_saves ORDER BY id DESC LIMIT ?", (limit,))
    return [
        {
            "id": r["id"],
            "at": r["at"],
            "kind": r["kind"],
            "undone_by": r["undone_by"],
            "can_undo": r["undone_by"] is None and r["after_version"] == now,
        }
        for r in rows
    ]


def unreachable_agreement(mapping: Mapping, layer: Layer) -> int:
    """Like :meth:`Mapping.unreachable_agreement`, with the saved changes on.

    A family that also has category rules may reach any of its tags through
    them, so those models count for every tag in that family."""
    if not (layer.merges or layer.agreement):
        return mapping.unreachable_agreement()
    by_tag: dict[str, set[str]] = {}
    by_fam: dict[str, set[str]] = {}
    for r in mapping.labels:
        t = layer.tag(r.tag)
        by_tag.setdefault(t, set()).add(r.model)
        by_fam.setdefault(t.split("/", 1)[0], set()).add(r.model)
    cats: dict[str, set[str]] = {}
    for c in mapping.categories:
        cats.setdefault(c.family, set()).add(c.model)
        by_fam.setdefault(c.family, set()).add(c.model)
    members: dict[str, set[str]] = {}
    for old, into in layer.merges.items():
        members.setdefault(into, set()).add(old)

    def models(tag: str) -> set[str]:
        fams = {p.split("/", 1)[0] for p in {tag, *members.get(tag, ())}}
        return by_tag.get(tag, set()).union(*(cats.get(f, set()) for f in fams))

    # A setting on a tag that was merged away does nothing: skip it.
    need = {t: k for t, k in mapping.min_sources.items() if t not in layer.merges}
    need.update({t: k for t, k in layer.agreement.items() if t not in layer.merges})
    n = sum(1 for t, k in need.items() if k > len(models(t)))
    return n + sum(
        1
        for f, cfg in mapping.families.items()
        if cfg.min_sources > 1 and cfg.min_sources > len(by_fam.get(f, set()))
    )
