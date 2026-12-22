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
TARGET = 0.9  # a suggested cutoff is right at least this often (as learned/probe.py)
MIN_ANSWERS = 15  # and has at least this many answers at or above it
STEP = 0.05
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


@dataclass(frozen=True)
class Advice:
    """What to do about one cutoff. ``state``:

    * ``good``: right often enough as it is,
    * ``raise``: ``at`` is the lowest higher cutoff that gets there,
    * ``few``: too few answers to say,
    * ``none``: no cutoff gets there.
    """

    state: str
    at: float | None = None
    right: int = 0  # answers at or above ``at``
    of: int = 0
    pictures: float = 0.0  # share of the pictures tagged now that keep the tag
    kept: float = 0.0  # share of the rightly tagged pictures that keep it


def _rising(rows: Sequence[tuple[float, bool, float]]) -> list[tuple[float, float, float]]:
    """(score, weight, chance of a yes) with a chance that never falls as the
    score rises: the closest such fit to the answers (pool adjacent violators).
    A lucky run of answers then can't make a low cutoff look better than a
    higher one."""
    by_score: dict[float, list[float]] = {}
    for s, yes, w in rows:
        got = by_score.setdefault(s, [0.0, 0.0])
        got[0] += w
        got[1] += w if yes else 0.0
    blocks: list[tuple[list[tuple[float, float]], float, float]] = []
    for s in sorted(by_score):
        w, y = by_score[s]
        points = [(s, w)]
        while blocks and blocks[-1][2] / blocks[-1][1] >= y / w:
            before, bw, by = blocks.pop()
            points, w, y = before + points, w + bw, y + by
        blocks.append((points, w, y))
    return [(s, pw, y / w) for points, w, y in blocks for s, pw in points]


def advise(rows: Sequence[tuple[float, bool, float]], at: float) -> Advice:
    """The lowest cutoff, from ``at`` up in steps of STEP, that is right often
    enough. ``rows``: (score, answered yes, weight). Never a lower one: just
    under the cutoff too few pictures are asked about to promise anything."""
    rows = now = [r for r in rows if r[0] >= at]
    if len(now) < MIN_ANSWERS:
        return Advice("few")
    fit = _rising(rows)

    def right(c: float) -> float:
        """The lower of what the answers say and what the smoothed fit says, so
        neither a lucky run nor the smoothing can promise too much."""
        over = [(w, p) for s, w, p in fit if s >= c]
        said = [(w, y) for s, y, w in rows if s >= c]
        total = sum(w for w, _ in over)
        return min(sum(w * p for w, p in over), sum(w for w, y in said if y)) / total

    if right(at) >= TARGET - 1e-9:
        return Advice("good", at, sum(1 for r in now if r[1]), len(now), 1.0, 1.0)
    all_w = sum(w for _, _, w in now)
    yes_w = sum(w for _, y, w in now if y)
    for n in range(1, round(1 / STEP)):
        c = round(n * STEP, 2)
        if c <= at + 1e-9:
            continue
        over = [r for r in rows if r[0] >= c]
        if not over:
            break
        if right(c) < TARGET - 1e-9:
            continue
        if len(over) < MIN_ANSWERS:
            return Advice("few")
        return Advice(
            "raise",
            c,
            sum(1 for r in over if r[1]),
            len(over),
            sum(w for _, _, w in over) / all_w,
            sum(w for _, y, w in over if y) / yes_w,
        )
    return Advice("none")
