"""Sampling and estimates for the accuracy check. Pure functions: no I/O.

Quick round: a reservoir sample, every pair equally likely, so plain counts
are an unbiased estimate.

Tag round: for each source (a model's label that feeds the tag), pictures at
or above its cutoff are split into ``BANDS`` bands of equal count, plus one
band just below the cutoff. A few are drawn from each, so high and low scores
are both looked at. A picture is drawn once and counts for every source, so
each carries a weight, 1 / (its chance of being drawn by any source).
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

BANDS = 4
MARGIN = 0.15  # how far under the cutoff a tag round looks
MAX_SOURCES = 6
Z = 1.96  # 95%


class Reservoir[T]:
    """A uniform random sample of a stream of unknown length."""

    def __init__(self, size: int, rng: random.Random) -> None:
        self.size = size
        self.rng = rng
        self.seen = 0
        self._kept: list[T] = []

    def add(self, item: T) -> None:
        self.seen += 1
        if len(self._kept) < self.size:
            self._kept.append(item)
            return
        at = self.rng.randrange(self.seen)
        if at < self.size:
            self._kept[at] = item

    def draw(self) -> list[T]:
        """The sample in random order, so any first part of it is one too."""
        out = list(self._kept)
        self.rng.shuffle(out)
        return out


@dataclass
class Source:
    """One model label that feeds the tag, with the scores it gave."""

    model: str
    label: str
    at: float
    scored: list[tuple[float, str]] = field(default_factory=list)  # (score, asset)

    @property
    def above(self) -> int:
        return sum(1 for s, _ in self.scored if s >= self.at)


@dataclass(frozen=True)
class Drawn:
    asset_id: str
    weight: float
    scores: dict[int, float]  # source index -> score, where it has one


def per_band(sources: int) -> int:
    """How many pictures each band gives: about 50 in all for one model, never
    much over 100 however many feed the tag."""
    return {0: 0, 1: 10, 2: 8}.get(sources, max(4, 100 // ((BANDS + 1) * max(1, sources))))


def _bands(src: Source) -> list[list[str]]:
    above = sorted((x for x in src.scored if x[0] >= src.at), key=lambda x: (x[0], x[1]))
    below = [a for s, a in src.scored if s < src.at]
    out = [below]
    for i in range(BANDS):
        lo, hi = i * len(above) // BANDS, (i + 1) * len(above) // BANDS
        out.append([a for _, a in above[lo:hi]])
    return [b for b in out if b]


def draw_tag(sources: Sequence[Source], rng: random.Random) -> list[Drawn]:
    """The pictures of a tag round, in random order."""
    n = per_band(len(sources))
    missed: dict[str, float] = {}  # asset -> chance that no band draws it
    picked: set[str] = set()
    for src in sources:
        for band in _bands(src):
            k = min(n, len(band))
            for a in band:
                missed[a] = missed.get(a, 1.0) * (1.0 - k / len(band))
            picked.update(rng.sample(band, k))
    scores: dict[str, dict[int, float]] = {a: {} for a in picked}
    for i, src in enumerate(sources):
        for s, a in src.scored:
            if a in picked:
                scores[a][i] = max(s, scores[a].get(i, 0.0))
    order = sorted(picked)
    rng.shuffle(order)
    return [Drawn(a, 1.0 / (1.0 - missed[a]), scores[a]) for a in order]


@dataclass(frozen=True)
class Rate:
    """How often the answer was yes. ``low`` to ``high``: the likely range."""

    yes: int
    answered: int
    share: float
    low: float
    high: float

    def view(self) -> dict[str, float | int]:
        return {
            "right": self.yes,
            "of": self.answered,
            "share": round(self.share, 4),
            "low": round(self.low, 4),
            "high": round(self.high, 4),
        }


def rate(answers: Iterable[tuple[bool, float]]) -> Rate | None:
    """The weighted share of yes from (yes, weight), with a Wilson interval on
    the effective sample size (unequal weights make a sample count for less)."""
    rows = list(answers)
    if not rows:
        return None
    total = sum(w for _, w in rows)
    p = sum(w for y, w in rows if y) / total
    n = total * total / sum(w * w for _, w in rows)
    d = 1 + Z * Z / n
    mid = (p + Z * Z / (2 * n)) / d
    half = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / d
    return Rate(
        sum(1 for y, _ in rows if y), len(rows), p, max(0.0, mid - half), min(1.0, mid + half)
    )
