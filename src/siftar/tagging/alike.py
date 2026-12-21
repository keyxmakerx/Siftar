"""Pairs of tags that look like the same thing, for the Tag map page.

Only ever suggestions: nothing here merges anything. A pair is suggested when
both tags are on at least ``MIN_ITEMS`` of the same items and either

* their names (or two labels behind them) are the same words, apart from
  order, spacing and plurals, and at least ``NAME_SHARE`` of the smaller tag's
  items have both, or
* they come from different models, and of all the items with either tag at
  least ``PHOTO_SHARE`` have both. Two models with their own word for one
  thing look like this. Two labels of the same model don't count: a model that
  gives both means two things.

Comparing every pair of thousands of tags would take too long, so the second
kind is found with a sketch of each tag's items (MinHash) and then checked
exactly. The results are the same for the same items. Names stay in the
database: never logged or reported.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations

MIN_ITEMS = 20
NAME_SHARE = 0.6
PHOTO_SHARE = 0.7
MAX_PAIRS = 2_000

_BANDS = 16
_ROWS = 4
# Tags that share one sketch or one name with this many others say nothing.
_MAX_BUCKET = 60
_PRIME = (1 << 31) - 1


@dataclass(frozen=True)
class Pair:
    a: str
    b: str  # a < b
    both: int  # items with both tags
    share: float  # of the smaller tag's items
    why: str  # "name" or "photos"


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def name_keys(text: str) -> set[str]:
    """What two names share if they are the same words."""
    words = [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower())]
    return {" ".join(sorted(words)), "".join(words)} if words else set()


def _buckets(groups: Iterable[Collection[str]]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for g in groups:
        if 1 < len(g) <= _MAX_BUCKET:
            out.update(combinations(sorted(g), 2))
    return out


def _same_items(items: Mapping[str, Sequence[int]]) -> set[tuple[str, str]]:
    """Pairs of tags that are probably on nearly the same items."""
    import numpy as np

    if not items:
        return set()
    top = max(int(max(v)) for v in items.values()) + 1
    rng = np.random.default_rng(20)  # fixed: the same items give the same pairs
    n = _BANDS * _ROWS
    mul = rng.integers(1, _PRIME, n, dtype=np.int64)
    plus = rng.integers(0, _PRIME, n, dtype=np.int64)
    # One row at a time: a big library stays small in memory.
    names = sorted(items)
    arrays = [np.asarray(items[t], dtype=np.int64) for t in names]
    sketch = np.empty((len(names), n), dtype=np.int64)
    ids = np.arange(1, top + 1, dtype=np.int64)
    for k in range(n):
        h = (ids * mul[k] + plus[k]) % _PRIME
        for i, a in enumerate(arrays):
            sketch[i, k] = h[a].min()
    groups: dict[tuple[int, bytes], list[str]] = defaultdict(list)
    for b in range(_BANDS):
        part = sketch[:, b * _ROWS : (b + 1) * _ROWS]
        for i, t in enumerate(names):
            groups[(b, part[i].tobytes())].append(t)
    return _buckets(groups.values())


def find(
    items: Mapping[str, Sequence[int]], labels: Mapping[str, Collection[tuple[str, str]]]
) -> list[Pair]:
    """``items``: tag -> the numbers of the items it would be on, no repeats.
    ``labels``: tag -> the (model, label) pairs behind it. Best pairs first."""
    import numpy as np

    enough = {t: v for t, v in items.items() if len(v) >= MIN_ITEMS}
    keys: dict[str, set[str]] = defaultdict(set)
    for t in enough:
        for text in (t.rsplit("/", 1)[-1], *(lb for _, lb in labels.get(t, ()))):
            for k in name_keys(text):
                keys[k].add(t)
    named = _buckets(keys.values())
    models = {t: {m for m, _ in labels.get(t, ())} for t in enough}
    alike = {(a, b) for a, b in _same_items(enough) if not models[a] & models[b]}

    out: list[Pair] = []
    for a, b in named | alike:
        na, nb = len(enough[a]), len(enough[b])
        both = int(np.intersect1d(enough[a], enough[b], assume_unique=True).size)
        if both < MIN_ITEMS:
            continue
        share = both / min(na, nb)
        if (a, b) in named and share >= NAME_SHARE:
            out.append(Pair(a, b, both, share, "name"))
        elif (a, b) in alike and both / (na + nb - both) >= PHOTO_SHARE:
            out.append(Pair(a, b, both, share, "photos"))
    out.sort(key=lambda p: (-p.both, p.a, p.b))
    return out[:MAX_PAIRS]
