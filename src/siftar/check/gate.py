"""May this picture be shown? The child-safety check of the accuracy check.

Fixed in code, with no setting. A picture is shown only if

* it is not held for safety (text read in it, a description, speech, someone
  who was under 18 when it was taken),
* it is not on the leave-alone list, and that list has been read as it is now,
* no score any model ever stored for it, in any version, switched on or not,
  trips the minor-safety filter, and
* every active model with child-safety labels that looks at pictures has
  scored it, and there is at least one.

The Photos page (photos/) goes by the same rules. For the accuracy check, the
worker checks when it draws the sample and again when it fetches the
picture; the web service checks again each time it serves one. Only the
worker can read which models carry the labels, so a round records them. If
any model version changes after that, the round no longer shows pictures.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Mapping as MappingT

from ..config import Config
from ..failures import SiftarError
from ..leave import store as leave
from ..models.store import ModelStore
from ..scoring.labels import model_labels
from ..tagging import safety
from ..tagging.job import (
    detector_models,
    model_versions,
    models_version,
    safety_models,
    sound_models,
)
from ..tagging.vocab import Mapping, load_mapping


def safety_set(cfg: Config, versions: dict[str, str]) -> dict[str, str] | None:
    """The models (with versions) that must have scored a picture, or None if
    no active model that sees pictures carries child-safety labels."""
    need = safety_models(cfg, versions) - sound_models(cfg, versions)
    # A detector never counts as the model that clears a picture. Neither does
    # one whose labels can't be read: it must have scored the picture (it is in
    # ``need``), but it can't be the only one.
    if not any(_has_labels(cfg, m, versions[m]) for m in need - detector_models(cfg, versions)):
        return None
    return {m: versions[m] for m in sorted(need)}


def _has_labels(cfg: Config, model: str, version: str) -> bool:
    store = ModelStore(cfg.models.dir)
    try:
        labels, _ = model_labels(store, store.get_manifest(model, version))
    except (KeyError, OSError, ValueError, TypeError, SiftarError):
        return False
    return any(safety.indicates_minor(str(n)) for n in labels)


def fingerprint(conn: sqlite3.Connection, mapping: Mapping) -> str:
    return models_version(model_versions(conn, mapping))


def by_scores(
    conn: sqlite3.Connection, instance: str, asset_id: str, need: MappingT[str, str]
) -> bool | None:
    """What the stored scores alone say. False: one trips the filter, or can't be
    read. None: a model that has to look hasn't yet, or there is none."""
    seen: set[tuple[str, str]] = set()
    rows = conn.execute(
        "SELECT model, model_version, output FROM scores WHERE instance = ? AND asset_id = ?",
        (instance, asset_id),
    )
    for r in rows:
        try:
            got = json.loads(zlib.decompress(r["output"]))["s"]
            if safety.flagged({str(k): float(v) for k, v in got.items()}):
                return False
        except (KeyError, ValueError, TypeError, AttributeError, zlib.error):
            return False
        seen.add((r["model"], r["model_version"]))
    return True if need and set(need.items()) <= seen else None


def clear(conn: sqlite3.Connection, instance: str, asset_id: str, need: MappingT[str, str]) -> bool:
    """True if the picture passed every check above. Fails closed."""
    if not need or safety.held(conn, instance, asset_id):
        return False
    if leave.unread(conn, instance) or leave.listed(conn, instance, asset_id):
        return False
    return by_scores(conn, instance, asset_id, need) is True


def may_show(conn: sqlite3.Connection, cfg: Config, rnd: sqlite3.Row, asset_id: str) -> bool:
    """The web service's check, on every request for a picture."""
    return round_current(conn, cfg, rnd) and clear(
        conn, rnd["instance"], asset_id, json.loads(rnd["safety"] or "{}")
    )


def round_current(conn: sqlite3.Connection, cfg: Config, rnd: sqlite3.Row) -> bool:
    """False once any model version changed since the round was drawn."""
    try:
        now = fingerprint(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        return False
    return rnd["models"] is not None and rnd["models"] == now
