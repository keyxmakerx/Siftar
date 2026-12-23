"""Piles of look-alike photos: grouping CLIP vectors. Numbers in, numbers out.

No I/O, no logging. ``find`` gets the vectors of the photos without tags and
the average vector of ordinary photos of the same library (``usual``). ``place``
then says which of the photos that weren't compared belong to a pile too. CLIP
puts all photos fairly close together, by how much depends on the model, so
everything is measured as the way a photo differs from the usual one.

1. Near copies are counted as one, so a burst isn't a pile.
2. Every photo is linked to its nearest neighbours that link back.
3. Labels spread along the links until they settle; groups that turn out to
   be the same thing are joined.
4. Loose and small groups are dropped, and strays taken out of the rest. Most
   photos belong to no pile.

Comparing is done in blocks. ``pause`` is called between them: it raises to
stop (the kill switch, or Stop on the page).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

MAX_COMPARED = 50_000  # more photos than this: a random part is compared (see find.py)
MIN_PILE = 20  # different photos, near copies counted once
MAX_PILES = 12
NEAR_COPY = 0.97  # cosine of the plain vectors, as in ask.py
NEIGHBOURS = 12
MIN_LINK = 0.35  # cosine after the usual photo is taken off
MIN_TIGHT = 0.33  # average likeness inside a pile, measured the same way
JOIN = 0.80  # two groups are one if they are this much as alike as each is itself
STRAY = 0.6  # a photo of a pile is at least this much as like it as the middle one
BLOCK = 1024
ROUNDS = 30


@dataclass(frozen=True)
class Pile:
    items: list[int]  # row numbers, near copies included
    different: int  # how many of them are different photos
    close: list[int]  # not in the pile, but too much like it to be a counter-example
    middle: np.ndarray  # the pile's direction, away from the usual photo
    typical: float  # a photo that wasn't compared belongs if it is this much like it
    least: float  # nearly all of the pile's own photos are at least this much like it


def usual(x: np.ndarray) -> np.ndarray:
    """The average of ordinary photos' vectors."""
    return unit(x).mean(axis=0)


def unit(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    n = np.linalg.norm(x, axis=1, keepdims=True)
    return x / np.where(n > 0, n, 1)


def find(
    x: np.ndarray,
    mean: np.ndarray,
    *,
    seed: int = 0,
    pause: Callable[[], None] = lambda: None,
    most: int = MAX_PILES,
) -> list[Pile]:
    """The piles in ``x`` (one row per photo), the biggest first."""
    x = unit(x)
    first = _copies(x, pause)
    one = np.flatnonzero(first == np.arange(len(x)))  # one of each set of copies
    if len(one) < MIN_PILE:
        return []
    off = away(x, mean)
    del x
    near, sims = _neighbours(off[one], pause)
    label = _spread(near, sims, np.random.default_rng(seed), pause)
    groups = [np.flatnonzero(label == g) for g in np.unique(label)]
    groups = _join(off[one], [g for g in groups if len(g) >= MIN_PILE // 4], pause)
    kept = [one[g] for g in groups if len(g) >= MIN_PILE and _tight(off[one[g]]) >= MIN_TIGHT]
    kept = _settle(off, one, kept)
    kept = sorted(kept, key=lambda g: (-len(g), int(g[0])))[:most]
    own = np.full(len(off), -1)
    for p, g in enumerate(kept):
        own[g] = p
    own = own[first]  # near copies belong where the first one does
    out = []
    for p, g in enumerate(kept):
        pause()
        middle = unit(off[g].mean(axis=0)[None, :])[0]
        like = off @ middle
        typical, least = (float(q) for q in np.quantile(like[g], (0.25, 0.05)))
        close = np.flatnonzero((own != p) & (like >= least))
        mine = np.flatnonzero(own == p)
        out.append(Pile(mine.tolist(), len(g), close.tolist(), middle, typical, least))
    return out


def _settle(off: np.ndarray, one: np.ndarray, kept: list[np.ndarray]) -> list[np.ndarray]:
    """Links can miss a photo or lead astray. Drop those much less like a pile
    than its own usually are, and take in loose ones that are as much like it."""
    if not kept:
        return []
    own = np.full(len(off), -1)
    for p, g in enumerate(kept):
        own[g] = p
    likes = off[one] @ unit(np.stack([off[g].mean(axis=0) for g in kept])).T
    mine = own[one]
    best = likes.argmax(axis=1)
    for p in range(len(kept)):
        like = likes[:, p]
        low, usual_like = np.quantile(like[mine == p], (0.25, 0.5))
        stray = (mine == p) & (like < usual_like * STRAY)
        joins = (mine == -1) & (best == p) & (like >= low)
        own[one[stray]] = -2
        own[one[joins]] = p
    out = [one[own[one] == p] for p in range(len(kept))]
    return [g for g in out if len(g) >= MIN_PILE]


def away(x: np.ndarray, mean: np.ndarray) -> np.ndarray:
    """How each photo differs from the usual one, as a direction."""
    return unit(unit(x) - np.asarray(mean, dtype=np.float32))


def place(x: np.ndarray, mean: np.ndarray, piles: list[Pile]) -> tuple[np.ndarray, np.ndarray]:
    """For photos that weren't compared: the pile each belongs to (-1: none),
    and a table of which piles it is too much like to be a counter-example."""
    like = away(x, mean) @ np.stack([p.middle for p in piles]).T
    best = like.argmax(axis=1)
    enough = like[np.arange(len(like)), best] >= np.array([p.typical for p in piles])[best]
    return np.where(enough, best, -1), like >= np.array([p.least for p in piles])


def _copies(x: np.ndarray, pause: Callable[[], None]) -> np.ndarray:
    """For each row the first row it is a near copy of (itself if none)."""
    first = np.arange(len(x))
    for i in range(0, len(x), BLOCK):
        pause()
        rows = x[i : i + BLOCK]
        same = rows @ x[: i + len(rows)].T >= NEAR_COPY
        same[np.arange(len(rows)), i + np.arange(len(rows))] = True
        first[i : i + len(rows)] = same.argmax(axis=1)
    while True:  # a copy of a copy
        up = first[first]
        if np.array_equal(up, first):
            return first
        first = up


def _neighbours(x: np.ndarray, pause: Callable[[], None]) -> tuple[np.ndarray, np.ndarray]:
    k = min(NEIGHBOURS, len(x) - 1)
    near = np.empty((len(x), k), dtype=np.int64)
    sims = np.empty((len(x), k), dtype=np.float32)
    for i in range(0, len(x), BLOCK):
        pause()
        s = x[i : i + BLOCK] @ x.T
        n = np.arange(len(s))
        s[n, i + n] = -2  # not its own neighbour
        top = np.argpartition(s, -k, axis=1)[:, -k:]
        near[i : i + len(s)] = top
        sims[i : i + len(s)] = np.take_along_axis(s, top, axis=1)
    return near, sims


def _spread(
    near: np.ndarray, sims: np.ndarray, rng: np.random.Generator, pause: Callable[[], None]
) -> np.ndarray:
    """Label propagation over the links that go both ways."""
    n = len(near)
    links: list[dict[int, float]] = [{} for _ in range(n)]
    mine = [set(r) for r in near.tolist()]
    for i, (row, how) in enumerate(zip(near.tolist(), sims.tolist(), strict=True)):
        for j, s in zip(row, how, strict=True):
            if s >= MIN_LINK and i in mine[j]:
                links[i][j] = s
    label = list(range(n))
    order = [i for i in range(n) if links[i]]
    for _ in range(ROUNDS):
        pause()
        moved = 0
        for at in rng.permutation(len(order)).tolist():
            i = order[at]
            votes: dict[int, float] = {}
            for j, s in links[i].items():
                votes[label[j]] = votes.get(label[j], 0.0) + s
            best = max(votes.items(), key=lambda v: (v[1], -v[0]))[0]
            if votes.get(label[i], 0.0) < votes[best]:
                label[i] = best
                moved += 1
        if moved <= n // 1000:
            break
    return np.asarray(label)


def _tight(x: np.ndarray) -> float:
    """The average likeness of two different photos of a group."""
    n = len(x)
    s = x.sum(axis=0)
    return float((s @ s - n) / (n * (n - 1))) if n > 1 else 0.0


def _join(x: np.ndarray, groups: list[np.ndarray], pause: Callable[[], None]) -> list[np.ndarray]:
    groups = list(groups)
    if len(groups) < 2:
        return groups
    mids = np.stack([x[g].mean(axis=0) for g in groups])
    tight = np.array([_tight(x[g]) for g in groups])
    while len(groups) > 1:
        pause()
        rate = (mids @ mids.T) / np.maximum(np.minimum.outer(tight, tight), 1e-6)
        np.fill_diagonal(rate, -1)
        a, b = divmod(int(rate.argmax()), len(groups))
        if rate[a, b] < JOIN:
            break
        a, b = min(a, b), max(a, b)
        groups[a] = np.sort(np.concatenate([groups[a], groups[b]]))
        mids[a], tight[a] = x[groups[a]].mean(axis=0), _tight(x[groups[a]])
        del groups[b]
        mids, tight = np.delete(mids, b, axis=0), np.delete(tight, b)
    return groups
