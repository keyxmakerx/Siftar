"""Model scores per asset, stored compressed. Written by the scoring stage.

Scores are model labels and numbers. They stay in the local database and are
never logged or reported; reports count assets and tags only.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Mapping

from ..db import utcnow
from . import safety
from .plan import Frames, ModelScores


def put(
    conn: sqlite3.Connection,
    instance: str,
    asset_id: str,
    model: str,
    version: str,
    scores: Mapping[str, float],
    *,
    detector: bool = False,
    frames: Frames | None = None,
    asked: str | None = None,
) -> None:
    """Store one model's scores for one asset. Call inside a transaction.

    ``detector`` marks scores made from a detector's boxes, so the tag plan
    holds them back without needing the model's manifest (fail closed).
    ``frames`` (videos read frame by frame) keeps each label's frame scores,
    for the share of the video a tag shows in. ``asked`` marks a judge's
    answers (see judge/) and says which set of questions it was asked."""
    doc: dict[str, object] = {"s": {k: round(float(v), 4) for k, v in scores.items()}}
    if detector:
        doc["k"] = "detect"
    if asked is not None:
        doc["k"] = "judge"
        doc["q"] = asked
    if frames is not None:
        doc["n"] = int(frames.n)
        doc["f"] = {k: list(v) for k, v in frames.by_label.items()}
    body = json.dumps(doc, sort_keys=True)
    conn.execute(
        "INSERT INTO scores(instance, asset_id, model, model_version, output, created_at,"
        " frames) VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(instance, asset_id, model, model_version) DO UPDATE SET"
        " output = excluded.output, created_at = excluded.created_at,"
        " frames = excluded.frames",
        (
            instance,
            asset_id,
            model,
            version,
            zlib.compress(body.encode()),
            utcnow(),
            None if frames is None else int(frames.n),
        ),
    )


def get(
    conn: sqlite3.Connection,
    instance: str,
    asset_id: str,
    versions: Mapping[str, str],
    categories: Mapping[str, Mapping[str, str]] | None = None,
) -> list[ModelScores]:
    """The scores of the given model versions for one asset."""
    out: list[ModelScores] = []
    for model, version in sorted(versions.items()):
        row = conn.execute(
            "SELECT output FROM scores WHERE instance = ? AND asset_id = ? AND model = ?"
            " AND model_version = ?",
            (instance, asset_id, model, version),
        ).fetchone()
        if row is None:
            continue
        body = json.loads(zlib.decompress(row["output"]))
        out.append(
            ModelScores(
                model=model,
                scores={str(k): float(v) for k, v in body.get("s", {}).items()},
                categories=dict((categories or {}).get(model, {})),
                detector=body.get("k") == "detect",
                judge=body.get("k") == "judge",
                frames=_frames(body),
            )
        )
    return out


def asked(
    conn: sqlite3.Connection, instance: str, asset_id: str, model: str, version: str
) -> tuple[str, dict[str, float]] | None:
    """A judge's stored answers for one asset: which set of questions it was
    asked, and what it said. None if it hasn't seen the asset."""
    row = conn.execute(
        "SELECT output FROM scores WHERE instance = ? AND asset_id = ? AND model = ?"
        " AND model_version = ?",
        (instance, asset_id, model, version),
    ).fetchone()
    if row is None:
        return None
    body = json.loads(zlib.decompress(row["output"]))
    return str(body.get("q", "")), {str(k): float(v) for k, v in body.get("s", {}).items()}


def safety_flagged(conn: sqlite3.Connection, instance: str, asset_id: str) -> bool:
    """True if any model's stored scores flag this item for safety.

    The one check behind the tag plan and the text jobs. It reads every model
    that has scored the item, on or off, deleted or not, in the tag mapping or
    not. A version in use that has scored the item speaks for its model alone.
    Without one, any version that flagged the item counts, however old: a later
    version that saw nothing isn't the one that is checking. So neither
    switching a model off, nor deleting it, nor changing its version, nor
    leaving it out of the mapping lets go of an item it stopped.
    """
    decided: set[str] = set()  # models whose version in use has spoken
    for r in conn.execute(
        "SELECT s.model, m.name AS in_use, s.output FROM scores s"
        " LEFT JOIN models m ON m.name = s.model"
        " AND m.version = s.model_version AND m.status = 'active'"
        " WHERE s.instance = ? AND s.asset_id = ?"
        " ORDER BY m.name IS NULL",
        (instance, asset_id),
    ):
        if r["model"] in decided:
            continue
        if r["in_use"] is not None:
            decided.add(r["model"])
        body = json.loads(zlib.decompress(r["output"]))
        if safety.flagged({str(k): float(v) for k, v in body.get("s", {}).items()}):
            return True
    return False


def _frames(body: dict) -> Frames | None:
    n = body.get("n")
    if not isinstance(n, int) or n <= 0:
        return None
    raw = body.get("f") or {}
    return Frames(
        n, {str(k): tuple(float(x) for x in v) for k, v in raw.items() if isinstance(v, list)}
    )


def count_after(
    conn: sqlite3.Connection, instance: str, versions: Mapping[str, str], after: str | None
) -> int:
    """How many asset ids ``page`` would still walk after ``after``."""
    if not versions:
        return 0
    clauses = " OR ".join("(model = ? AND model_version = ?)" for _ in versions)
    args: list[object] = [instance, after or ""]
    for m, v in sorted(versions.items()):
        args += [m, v]
    sql = (
        "SELECT COUNT(DISTINCT asset_id) FROM scores WHERE instance = ? AND asset_id > ?"  # noqa: S608
        f" AND ({clauses})"  # clauses hold placeholders only
    )
    return int(conn.execute(sql, args).fetchone()[0])


def page(
    conn: sqlite3.Connection,
    instance: str,
    versions: Mapping[str, str],
    after: str | None,
    size: int,
) -> list[str]:
    """Asset ids with scores from any of ``versions``, in id order, after ``after``."""
    if not versions:
        return []
    clauses = " OR ".join("(model = ? AND model_version = ?)" for _ in versions)
    args: list[object] = [instance, after or ""]
    for m, v in sorted(versions.items()):
        args += [m, v]
    args.append(size)
    sql = (
        "SELECT DISTINCT asset_id FROM scores WHERE instance = ? AND asset_id > ?"  # noqa: S608
        f" AND ({clauses}) ORDER BY asset_id LIMIT ?"  # clauses hold placeholders only
    )
    rows = conn.execute(sql, args)
    return [r["asset_id"] for r in rows]
