"""Which videos are the same, from their fingerprints (prints.py). Numpy only.

Two videos are a pair if the whole shorter one lies in the longer one and
everything that says something agrees. For each video, a few of its moments
with the most movement are looked up in all videos that are as long or up to
half as long again. Where several of them turn up at the same distance, the
two are held against each other moment by moment (``same``).

The limits were set on public clips, compressed, shrunk, slowed down and cut
in the usual ways, against other clips and against other takes of the same
scene. They lean towards missing a copy: a wrong pair is worse.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

import numpy as np

from .prints import MIN_S, RATE, Print, cells

SHORTER = 2 / 3  # a copy with a cut-off start or end is at least this much of it
SLACK = 0.07  # of the shorter one, that may stick out of the longer one
MOVES = 16  # in eighths of a grey level: less movement says nothing
CONTRAST = 8  # grey levels: a plainer or darker picture says nothing
MIN_MOVES = 12  # moments with movement
AGREE = 0.86  # how alike the movement is, on average
MOMENT = 0.6  # ... and at a single moment
MOST = 0.9  # of the moments, that must agree
SHAPE = 0.55  # how alike the shapes are, on average
SHAPE_MOMENT = 0.4
SAYS = 0.5  # of the moments, that must say something
COMMON = 1 / 3  # of the shorter one's moments, that were read in both

PROBES = 6  # moments of a video that are looked up in the others
PROBE_ALIKE = 0.75
AT_ONCE = 32  # videos looked up at once
BLOCK = 100_000  # moments held against them at once


@dataclass(frozen=True, repr=False)
class Video:
    length: float  # seconds
    print: Print


def fits(a: float, b: float) -> bool:
    """Whether two videos of these lengths can be a pair at all."""
    return min(a, b) >= MIN_S and min(a, b) >= SHORTER * max(a, b)


def partners(lengths: Sequence[float]) -> list[bool]:
    """For each video, whether any other one's length fits."""
    order = sorted(range(len(lengths)), key=lengths.__getitem__)
    out = [False] * len(lengths)
    for i, j in zip(order, order[1:], strict=False):
        if fits(lengths[i], lengths[j]):
            out[i] = out[j] = True
    return out


def _unit(motion: np.ndarray) -> np.ndarray:
    x = cells(motion).astype(np.float32)
    return x / np.maximum(np.linalg.norm(x, axis=1), 1e-6)[:, None]


@dataclass(frozen=True)
class Match:
    """How well two videos agree at one shift. ``ok``: they are a pair."""

    ok: bool
    movement: float = 0.0
    moments: int = 0  # with movement


NO = Match(False)


def same(a: Video, b: Video, shift: int) -> Match:
    """``a`` is the shorter one; its moment n is moment n + ``shift`` of ``b``."""
    if not fits(a.length, b.length):
        return NO
    slack = max(RATE // 2, SLACK * a.length * RATE)
    if shift > slack or shift - a.length * RATE < -b.length * RATE - slack:
        return NO
    p, q = a.print, b.print
    _, i, j = np.intersect1d(p.at + shift, q.at, assume_unique=True, return_indices=True)
    if len(i) < COMMON * len(p.at) or not len(i):
        return NO
    # A moment counts if either of them moves: one that stands still while the
    # other moves is no copy.
    moves = np.maximum(p.moved[i], q.moved[j]) >= MOVES
    n = int(moves.sum())
    if n < MIN_MOVES or not _spread(moves):
        return NO
    alike = (_unit(p.motion[i[moves]]) * _unit(q.motion[j[moves]])).sum(1)
    movement = float(alike.mean())
    shown = np.maximum(p.contrast[i], q.contrast[j]) >= CONTRAST
    differ = np.bitwise_count(p.shape[i[shown]] ^ q.shape[j[shown]]).sum(1)
    shapes = 1 - differ / 32  # 1: the same, 0: no more alike than chance
    ok = (
        movement >= AGREE
        and float((alike >= MOMENT).mean()) >= MOST
        and float((moves | shown).mean()) >= SAYS
        and len(shapes) > 0
        and float(shapes.mean()) >= SHAPE
        and float((shapes >= SHAPE_MOMENT).mean()) >= MOST
    )
    return Match(ok, movement, n)


def _spread(moves: np.ndarray) -> bool:
    """Movement in one place only could be a shared intro."""
    return sum(bool(x.any()) for x in np.array_split(moves, 4)) >= 3


def best(a: Video, b: Video, shifts: Iterable[int]) -> Match:
    out = NO
    for s in sorted({s + d for s in shifts for d in (-1, 0, 1)}):
        m = same(a, b, s)
        if (m.ok, m.movement) > (out.ok, out.movement):
            out = m
    return out


def _probes(p: Print) -> np.ndarray:
    """The moments with the most movement, one from each part of the video."""
    out = []
    for part in np.array_split(np.arange(len(p.at)), PROBES):
        if len(part):
            i = int(part[np.argmax(p.moved[part])])
            if p.moved[i] >= MOVES:
                out.append(i)
    return np.array(out, dtype=np.int64)


def pairs(
    videos: Sequence[Video], *, between: Callable[[], None] = lambda: None
) -> list[tuple[int, int]]:
    """Every pair, as places in ``videos``. ``between`` is called between blocks
    of work."""
    order = sorted(
        (i for i, v in enumerate(videos) if v.length >= MIN_S and len(v.print.at)),
        key=lambda i: videos[i].length,
    )
    if len(order) < 2:
        return []
    vs = [videos[i] for i in order]
    lengths = np.array([v.length for v in vs])
    ends = np.searchsorted(lengths, lengths / SHORTER, side="right")
    begins = np.concatenate([[0], np.cumsum([len(v.print.at) for v in vs])])
    whose = np.repeat(np.arange(len(vs)), np.diff(begins))
    at = np.concatenate([v.print.at for v in vs])
    moved = np.concatenate([v.print.moved for v in vs])
    motion = np.concatenate([v.print.motion for v in vs])
    out = []
    for lo in range(0, len(vs), AT_ONCE):
        hi = min(len(vs), lo + AT_ONCE)
        picks = [begins[k] + _probes(vs[k].print) for k in range(lo, hi)]
        probe = np.concatenate(picks).astype(np.int64)
        if not len(probe):
            continue
        x = _unit(motion[probe]).T
        found: dict[tuple[int, int], list[int]] = {}
        for s in range(int(begins[lo]), int(begins[ends[hi - 1]]), BLOCK):
            between()
            e = min(s + BLOCK, int(begins[ends[hi - 1]]))
            row, col = np.nonzero(_unit(motion[s:e]) @ x >= PROBE_ALIKE)
            row += s
            keep = moved[row] >= MOVES // 2
            row, col = row[keep], col[keep]
            k, m = whose[probe[col]], whose[row]
            keep = (m > k) & (m < ends[k])
            shift = at[row] - at[probe[col]]
            for kk, mm, ss in zip(
                k[keep].tolist(), m[keep].tolist(), shift[keep].tolist(), strict=True
            ):
                found.setdefault((kk, mm), []).append(ss)
        for n, ((k, m), shifts) in enumerate(sorted(found.items())):
            if n % 200 == 0:
                between()
            if best(vs[k], vs[m], _agreed(shifts)).ok:
                out.append((order[k], order[m]))
    return out


def _agreed(shifts: list[int]) -> list[int]:
    """The shifts that at least two probes point to, give or take one moment."""
    s = np.array(shifts)
    near = {int(x): int((np.abs(s - x) <= 1).sum()) for x in set(shifts)}
    return sorted((x for x, n in near.items() if n >= 2), key=lambda x: (-near[x], x))[:8]
