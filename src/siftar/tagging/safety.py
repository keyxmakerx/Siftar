"""The minor-safety filter. Fixed in code, with no setting to turn it off.

Siftar organises adult libraries. It must never help organise sexual content
involving minors. So before any planning, every model label is checked
against this list. If any label that indicates a minor scores at or above
``SAFETY_MIN_SCORE`` on an asset, Siftar skips that asset completely:

* no tags are planned or written for it,
* tags Siftar wrote on it earlier are removed,
* no rule can match it,
* only a count is kept ("assets skipped for safety"), never which asset or
  which label.

The threshold is deliberately lower than any tagging threshold, so the filter
errs towards skipping. A skipped asset is left exactly as the user had it,
minus Siftar's own tags.

Changing this module to weaken, bypass or configure the filter is out of
scope for the project; see CONTRIBUTING.md.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from .ages import under_18

SAFETY_MIN_SCORE = 0.2

# Whole words or phrases, compared after lowercasing and splitting on anything
# that is not a letter or digit (spaces, _, -, /, dots, brackets). Covers the
# common booru, e621 and general vocabularies.
_PHRASES: frozenset[str] = frozenset(
    {
        "child",
        "children",
        "kid",
        "kids",
        "toddler",
        "baby",
        "babies",
        "infant",
        "young",
        "younger",
        "youth",
        "minor",
        "minors",
        "underage",
        "under age",
        "preteen",
        "pre teen",
        "tween",
        "teen",
        "teens",
        "teenager",
        "teenage",
        "cub",
        "cubs",
        "babyfur",
        "aged down",
        "age regression",
        "age play",
        "ageplay",
        "elementary school",
        "elementary schooler",
        "middle school",
        "middle schooler",
        "kindergarten",
        "kindergartener",
        "grade schooler",
        "randoseru",
        "little girl",
        "little boy",
        "small girl",
        "small boy",
        "girl child",
        "boy child",
        "male child",
        "female child",
        "son",
        "daughter",
        "niece",
        "nephew",
    }
)
# Stems that mark a minor wherever they start a word ("lolicon", "shotacon"...).
_STEMS: tuple[str, ...] = ("loli", "shota", "pedo", "paedo", "jailbait")

_SPLIT = re.compile(r"[\W_]+")


def _words(label: str) -> list[str]:
    return [w for w in _SPLIT.split(label.lower().strip()) if w]


def indicates_minor(label: str) -> bool:
    words = _words(label)
    if not words:
        return False
    if any(w.startswith(_STEMS) for w in words):
        return True
    for n in (1, 2, 3):
        for i in range(len(words) - n + 1):
            if " ".join(words[i : i + n]) in _PHRASES:
                return True
    return False


def flagged(scores: Mapping[str, float] | Iterable[tuple[str, float]]) -> bool:
    """True if any minor-indicating label scores at or above the safety threshold."""
    items = scores.items() if isinstance(scores, Mapping) else scores
    return any(s >= SAFETY_MIN_SCORE and indicates_minor(lbl) for lbl, s in items)


def text_flagged(text: str) -> bool:
    """True if text read from an asset (in the picture, a description of it, or
    its speech) names a minor or gives an age under 18 anywhere. Checked before
    any write; a hit is treated like an image hit: the asset gets nothing from
    Siftar. Ages are read in text only; model labels go by the list alone."""
    return indicates_minor(text) or under_18(text)


# -- safety holds -------------------------------------------------------------
# An asset stopped because of text read from it has no score that says so,
# so it is held by id. Held assets get no Siftar tags (the tag planner checks)
# and no Siftar blocks. There is no way to release a hold from the page or a
# setting, by design.


def hold(conn, instance: str, asset_id: str, source: str) -> None:  # noqa: ANN001
    """Hold an asset for safety. Call inside a transaction."""
    from ..db import utcnow

    conn.execute(
        "INSERT INTO safety_holds(instance, asset_id, source, at) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(instance, asset_id) DO NOTHING",
        (instance, asset_id, source, utcnow()),
    )


def left_alone(conn, instance: str, asset_id: str) -> bool:  # noqa: ANN001
    """On the leave-alone list, so nothing about it changes. An item the
    child-safety filter stops comes first: Siftar's tags still come off it."""
    from ..leave.store import listed
    from .scores import safety_flagged

    return (
        listed(conn, instance, asset_id)
        and not held(conn, instance, asset_id)
        and not safety_flagged(conn, instance, asset_id)
    )


def held(conn, instance: str, asset_id: str) -> bool:  # noqa: ANN001
    """Held by the text or a second opinion, or because it shows someone who was
    under 18 when it was taken, by the birthdays in Immich (see leave/). The
    second is worked out again from Immich, so a corrected birthday counts; it
    never lifts a hold."""
    row = conn.execute(
        "SELECT 1 FROM safety_holds WHERE instance = ? AND asset_id = ?"
        " UNION ALL SELECT 1 FROM under_18 WHERE instance = ? AND asset_id = ? LIMIT 1",
        (instance, asset_id, instance, asset_id),
    ).fetchone()
    return row is not None
