"""What the Tag map page shows: every tag, the labels behind it, and item counts.

The web container has the mapping file and the database, but no model files,
so the worker prepares two things in the database:

* **The index** (``tag_map``): for each model label that feeds a tag, the tag,
  the model and the threshold from the mapping file. Category rules are
  expanded with the model's own label list, so a rule for thousands of names
  shows as thousands of tags. The worker rebuilds it when the mapping, the
  active models or the taught tags change. It takes seconds.
* **The counts** (``tag_map_counts``): how many items each tag would be on, on
  one server, from scores already stored. This walks the whole library, so it
  is a job the operator starts. It goes through the ordinary tag plan (safety
  checks first), without the limits on tags per photo. From the same walk it
  finds pairs of tags that look like the same thing (``alike.py``), which the
  page suggests and only the operator can merge.

Neither writes anything to Immich. Labels and tags that suggest a minor are
left out here, so they never reach the table or the page. Names are the
operator's settings and the models' vocabulary: kept in the database, shown
to the signed-in page, never logged, reported or audited.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import sqlite3
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterable
from collections.abc import Mapping as MappingT
from pathlib import Path
from typing import Any

from .. import __version__, safelog
from ..config import Config
from ..db import kv_get, kv_set, tx, utcnow
from ..failures import ErrorCode, SiftarError
from ..health import CircuitBreaker
from ..instances import ensure_row
from ..inventory import seen_since
from ..jobs import JobKind, JobMode, JobResult, JobRunner, JobState, create_job
from ..rails import KillSwitch
from ..safelog import Event, Level
from . import alike, scores
from . import layer as tag_layer
from .safety import indicates_minor
from .vocab import Mapping, load_mapping, pretty

INDEXED = Event("tagmap.indexed")
INDEX_FAILED = Event("tagmap.index.failed", Level.WARNING)

INDEX_KV = "tagmap.index"
NO_LIMIT = 1_000_000_000


def _count_key(instance: str) -> str:
    return f"tagmap.count.{instance}"


def _learned(conn: sqlite3.Connection) -> list[tuple[str, str, float]]:
    """Taught tags that are on, on any server: (model, tag, threshold)."""
    from ..learned.store import active

    names = [r["instance"] for r in conn.execute("SELECT DISTINCT instance FROM learned_tags")]
    return [(a.model, a.tag, a.threshold) for n in sorted(names) for a in active(conn, n)]


# -- the index ----------------------------------------------------------------


def entries(
    mapping: Mapping,
    categories: MappingT[str, MappingT[str, str]],
    learned: list[tuple[str, str, float]],
    judges: Iterable[str] = (),
) -> dict[tuple[str, str], tuple[str, float]]:
    """(model, label) -> (tag, threshold), decided the way plan_tags does.

    ``judges``: second-opinion models that are on. They are listed only for
    tags they may add alone, in words: their own labels are hashes."""
    from ..judge.state import THRESHOLD
    from ..learned import LABEL

    out: dict[tuple[str, str], tuple[str, float]] = {}

    def put(model: str, label: str, tag: str, threshold: float) -> None:
        if not (indicates_minor(label) or indicates_minor(tag)):
            out[(model, label)] = (tag, threshold)

    by_cat = {(c.model, c.category): c for c in mapping.categories}
    for model, labels in categories.items():
        for label, cat in labels.items():
            rule = by_cat.get((model, cat))
            seg = pretty(label) if rule is not None else None
            if rule is None or seg is None:
                continue
            fam = mapping.family(rule.family)
            if fam.enabled:
                put(model, label, f"{rule.family}/{seg}", rule.threshold or fam.threshold)
    # A rule for one label wins over its category's, also when its own group
    # is off: the label then feeds nothing.
    for r in mapping.labels:
        fam = mapping.family(r.tag.split("/", 1)[0])
        out.pop((r.model, r.label), None)
        if fam.enabled:
            put(r.model, r.label, r.tag, r.threshold or fam.threshold)
    for model, tag, threshold in learned:
        if mapping.family(tag.split("/", 1)[0]).enabled:
            put(model, LABEL, tag, threshold)
    for tag, alone in mapping.judge_alone.items():
        if alone and mapping.family(tag.split("/", 1)[0]).enabled:
            for judge in judges:
                put(judge, f"second opinion: {tag}", tag, THRESHOLD)
    return out


def _index_version(
    path: Path,
    versions: MappingT[str, str],
    learned: list[tuple[str, str, float]],
    judges: list[str],
) -> str:
    from .job import mapping_version

    body = [__version__, mapping_version(path), sorted(versions.items()), learned, judges]
    return "tmi-" + hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]


def refresh_index(conn: sqlite3.Connection, cfg: Config) -> bool:
    """Rebuild the index if what it was made from changed. True if it was rebuilt."""
    from ..judge import state as judge_state
    from .job import model_categories, model_versions

    path = cfg.tagging.mapping
    if not path.exists():
        if kv_get(conn, INDEX_KV) is None:
            return False
        with tx(conn):
            conn.execute("DELETE FROM tag_map")
            kv_set(conn, INDEX_KV, None)
        return True
    try:
        mapping = load_mapping(path)
    except (OSError, ValueError):
        raise SiftarError(ErrorCode.MAPPING) from None
    versions = model_versions(conn, mapping)
    learned = _learned(conn)
    judges = sorted(judge_state.active(conn))
    now = _index_version(path, versions, learned, judges)
    if json.loads(kv_get(conn, INDEX_KV) or "{}").get("version") == now:
        return False
    categories = model_categories(cfg, versions) if mapping.categories else {}
    rows = entries(mapping, categories, learned, judges)
    with tx(conn):
        conn.execute("DELETE FROM tag_map")
        conn.executemany(
            "INSERT INTO tag_map(model, label, tag, threshold) VALUES (?, ?, ?, ?)",
            [(m, lb, tag, thr) for (m, lb), (tag, thr) in rows.items()],
        )
        kv_set(conn, INDEX_KV, json.dumps({"version": now, "at": utcnow()}, sort_keys=True))
    safelog.emit(INDEXED, labels=len(rows), tags=len({t for t, _ in rows.values()}))
    return True


def tend(conn: sqlite3.Connection, cfg: Config) -> None:
    """The worker's regular look: keeps the index current, never raises."""
    try:
        refresh_index(conn, cfg)
    except (SiftarError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
        safelog.emit(INDEX_FAILED, **safelog.exc_fields(exc))


# -- the counts ---------------------------------------------------------------


def _count_version(conn: sqlite3.Connection, path: Path, instance: str, mapping: Mapping) -> str:
    """What the counts were made with: the tag rules and the model versions."""
    from .job import model_versions, models_version, tag_rules_version

    return "+".join(
        (
            tag_rules_version(conn, path, instance),
            models_version(model_versions(conn, mapping)),
        )
    )


def run_count_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    *,
    job_id: int | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    """Count the items each tag would be on. Reads stored scores only.

    The counts are kept in memory and saved when the job is done, so a job
    that was stopped or cut off starts over."""
    from .job import _Planner, model_categories, model_versions

    path = cfg.tagging.mapping
    try:
        mapping = load_mapping(path)
    except (OSError, ValueError):
        raise SiftarError(ErrorCode.MAPPING) from None
    with tx(conn):
        ensure_row(conn, instance)
    if job_id is None:
        job_id = create_job(conn, JobKind.TAG_MAP, JobMode.DRY_RUN, instance=instance)
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET cursor = NULL, batch = 0, counters = '{}' WHERE id = ?", (job_id,)
        )
    refresh_index(conn, cfg)

    version = _count_version(conn, path, instance, mapping)
    layer = tag_layer.load(conn)
    versions = model_versions(conn, mapping)
    # The ordinary plan, before merges (so a split needs no new count) and
    # without the limits on how many tags one photo gets.
    unlimited = mapping.model_copy(
        update={
            "families": {
                n: f.model_copy(update={"max": NO_LIMIT}) for n, f in mapping.families.items()
            }
        }
    )
    planner = _Planner(
        conn,
        cfg,
        instance,
        unlimited,
        versions,
        model_categories(cfg, versions) if mapping.categories else None,
        tag_layer.Layer(cutoffs=layer.cutoffs, agreement=layer.agreement),
    )
    planner.max_per_asset = NO_LIMIT
    skip = len(cfg.siftar.parent_tag) + 1
    on: defaultdict[str, array[int]] = defaultdict(lambda: array("I"))  # tag -> item numbers
    together: Counter[str] = Counter()
    merged = layer.merged()
    numbers = itertools.count()

    kwargs = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=CircuitBreaker("tag-map"),
        **kwargs,
    )
    size = cfg.siftar.batch_size
    since = seen_since(conn, instance)

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        ids = scores.page(conn, instance, planner.all_versions, cursor, size)
        return ids, (ids[-1] if len(ids) == size else None)

    def work(asset_id: str, batch: int) -> None:
        here = conn.execute(
            "SELECT 1 FROM assets WHERE instance = ? AND asset_id = ? AND seen_at >= ?",
            (instance, asset_id, since),
        ).fetchone()
        if here is None:  # gone from the library since it was scored
            return
        p = planner.plan(asset_id)
        if p.safety_skip:
            runner.report.add("assets_safety_skipped")
        tags = {t[skip:] for t in p.tags}
        number = next(numbers)
        for t in tags:
            on[t].append(number)
        together.update({layer.tag(t) for t in tags if t in merged})

    def remaining(cursor: str | None) -> int:
        return scores.count_after(conn, instance, planner.all_versions, cursor)

    result = runner.run(fetch, work, remaining=remaining)
    if result.state is JobState.DONE:
        done = result.report.counts()
        behind: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
        for r in conn.execute("SELECT model, label, tag FROM tag_map"):
            behind[r["tag"]].append((r["model"], r["label"]))
        pairs = alike.find(on, behind)
        with tx(conn):
            conn.execute("DELETE FROM tag_map_counts WHERE instance = ?", (instance,))
            conn.executemany(
                "INSERT INTO tag_map_counts(instance, tag, items, together) VALUES (?, ?, ?, ?)",
                [
                    (instance, t, len(on.get(t, ())), together.get(t))
                    for t in sorted(on.keys() | together)
                ],
            )
            conn.execute("DELETE FROM tag_map_pairs WHERE instance = ?", (instance,))
            conn.executemany(
                "INSERT INTO tag_map_pairs(instance, tag_a, tag_b, items, share, why)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [(instance, q.a, q.b, q.both, round(q.share, 3), q.why) for q in pairs],
            )
            state = {
                "at": utcnow(),
                "version": version,
                "merges": tag_layer.merges_version(layer),
                "items": done.get("assets_ok", 0),
            }
            kv_set(conn, _count_key(instance), json.dumps(state, sort_keys=True))
    return job_id, result


# -- "not the same" -----------------------------------------------------------


def set_apart(conn: sqlite3.Connection, a: str, b: str, apart: bool) -> None:
    """Stop suggesting a pair (on every server), or suggest it again. It
    changes nothing but the suggestions. KeyError if it was never suggested."""
    a, b = sorted((a, b))
    with tx(conn):
        known = conn.execute(
            "SELECT 1 FROM tag_map_pairs WHERE tag_a = ? AND tag_b = ?"
            " UNION SELECT 1 FROM tag_map_apart WHERE tag_a = ? AND tag_b = ?",
            (a, b, a, b),
        ).fetchone()
        if known is None:
            raise KeyError("pair")
        if apart:
            conn.execute(
                "INSERT OR IGNORE INTO tag_map_apart(tag_a, tag_b, at) VALUES (?, ?, ?)",
                (a, b, utcnow()),
            )
        else:
            conn.execute("DELETE FROM tag_map_apart WHERE tag_a = ? AND tag_b = ?", (a, b))
        conn.execute(
            "INSERT INTO audit(at, actor, action, job_id) VALUES (?, 'api', ?, NULL)",
            (utcnow(), "tagmap.apart" if apart else "tagmap.apart.undo"),
        )


# -- what the page gets -------------------------------------------------------


def view(conn: sqlite3.Connection, cfg: Config, instance: str) -> dict[str, Any]:
    """Compact arrays: labels and merges point into ``tags`` and ``models``."""
    path = cfg.tagging.mapping
    layer = tag_layer.load(conn)
    index = json.loads(kv_get(conn, INDEX_KV) or "null")
    rows = conn.execute("SELECT model, label, tag, threshold FROM tag_map").fetchall()
    # A tag others were merged into may be a new name no label feeds itself.
    tags = sorted({r["tag"] for r in rows} | layer.merged())
    at = {t: i for i, t in enumerate(tags)}
    models = sorted({r["model"] for r in rows})
    model_at = {m: i for i, m in enumerate(models)}
    labels = sorted(
        [
            at[r["tag"]],
            model_at[r["model"]],
            r["label"],
            layer.cutoffs.get((r["model"], r["label"]), r["threshold"]),
        ]
        for r in rows
    )

    counted = json.loads(kv_get(conn, _count_key(instance)) or "null")
    items: list[int] | None = None
    together: dict[int, int] = {}
    if counted is not None:
        found = {
            r["tag"]: (r["items"], r["together"])
            for r in conn.execute(
                "SELECT tag, items, together FROM tag_map_counts WHERE instance = ?", (instance,)
            )
        }
        items = [found.get(t, (0, None))[0] for t in tags]
        if counted["merges"] == tag_layer.merges_version(layer):
            into = set(layer.merges.values())
            together = {at[t]: found.get(t, (0, 0))[1] or 0 for t in into}
        try:
            now = _count_version(conn, path, instance, load_mapping(path))
        except (OSError, ValueError):
            now = ""
        counted = {
            "at": counted["at"],
            "items": counted["items"],
            "current": counted["version"] == now,
        }
    # Suggestions between tags still on the map that aren't one tag already.
    pairs = [
        [at[r["tag_a"]], at[r["tag_b"]], r["items"], r["share"], r["why"]]
        for r in conn.execute(
            "SELECT * FROM tag_map_pairs p WHERE instance = ? AND NOT EXISTS (SELECT 1 FROM"
            " tag_map_apart x WHERE x.tag_a = p.tag_a AND x.tag_b = p.tag_b)"
            " ORDER BY items DESC, tag_a, tag_b",
            (instance,),
        )
        if r["tag_a"] in at and r["tag_b"] in at and layer.tag(r["tag_a"]) != layer.tag(r["tag_b"])
    ]
    return {
        "mapping": path.exists(),
        "indexed_at": index and index["at"],
        "version": tag_layer.version(layer),
        "tags": tags,
        "models": models,
        "labels": labels,
        "merges": sorted([at[a], at[b]] for a, b in layer.merges.items()),
        "counted": counted,
        "items": items,
        # Items on a merged tag, each counted once. Only for the merges as
        # they were when the count ran.
        "together": sorted([i, n] for i, n in together.items()),
        # Tags that look the same: [tag, tag, items with both, share of the
        # smaller tag's items, "name" or "photos"], most items first.
        "pairs": pairs,
    }
