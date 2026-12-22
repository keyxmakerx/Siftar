"""The classifier behind a learned tag: a logistic probe on CLIP embeddings.

Pure numbers in, numbers out: no I/O, no logging. Embeddings are made unit
length, standardised with the training items' mean and spread, and a
class-balanced, L2-regularised logistic regression is fitted by gradient
descent (a few thousand items of 512 numbers: well under a second).

How good it is gets measured on items it did not learn from: the examples
and the others are split into ``FOLDS`` parts, and each part is scored by a
probe trained on the other parts. Those held-out scores give the counts per
threshold step (found, missed, wrongly picked). The default threshold is the
lowest step whose held-out precision is at least ``TARGET_PRECISION``. The
probe that is kept is then trained on everything.

Words (optional): the operator's phrase, as a CLIP text embedding ``t``, gives
a starting point. On the training items only, a one-number logistic on the
cosine between each item and ``t`` says how far the words alone go; written
in the probe's own standardised space it is a prototype (``w0``, ``b0``).
The fit starts there, and its L2 pull is toward the prototype instead of
toward zero: with few examples the words carry it, with many the examples
win. The same folds also score the words alone, for the page to compare.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

FOLDS = 4
TARGET_PRECISION = 0.9
STEPS = tuple(round(0.05 * i, 2) for i in range(1, 20))  # 0.05 .. 0.95
L2 = 1e-2
ITERS = 400
LR = 0.5


@dataclass(frozen=True)
class Probe:
    mean: np.ndarray
    scale: np.ndarray
    w: np.ndarray
    b: float

    @property
    def dim(self) -> int:
        return int(self.w.shape[0])

    def to_bytes(self) -> bytes:
        return (
            np.concatenate([self.mean, self.scale, self.w, np.array([self.b])])
            .astype("<f4")
            .tobytes()
        )

    @classmethod
    def from_bytes(cls, raw: bytes) -> Probe:
        a = np.frombuffer(raw, dtype="<f4").astype(np.float64)
        if (a.size - 1) % 3 or a.size < 4:
            raise ValueError("probe")
        d = (a.size - 1) // 3
        return cls(a[:d], a[d : 2 * d], a[2 * d : 3 * d], float(a[-1]))

    def scores(self, x: np.ndarray) -> np.ndarray:
        """Scores (0..1) for rows of raw embeddings."""
        z = (_unit(x) - self.mean) / self.scale
        return _sigmoid(z @ self.w + self.b)


def _unit(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float64)
    if x.ndim == 1:
        x = x[None, :]
    n = np.linalg.norm(x, axis=1, keepdims=True)
    if not np.all(np.isfinite(n)) or np.any(n == 0):
        raise ValueError("embedding")
    return x / n


def _sigmoid(t: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(t, -40, 40)))


def _balance(y: np.ndarray) -> np.ndarray:
    pos = max(1.0, float(y.sum()))
    neg = max(1.0, float(len(y) - y.sum()))
    return np.where(y > 0, 0.5 / pos, 0.5 / neg)  # each class weighs half


def calibrate(x: np.ndarray, y: np.ndarray, t: np.ndarray) -> tuple[float, float]:
    """(A, B) so that sigmoid(A * cos(x, t) + B) is the words-alone score,
    fitted on ``x``/``y`` (class-balanced, a little ridge on the slope). A is
    0 when the words don't point toward the examples: they then add nothing."""
    cos = _unit(x) @ _unit(t)[0]
    y = np.asarray(y, dtype=np.float64)
    sw = _balance(y)
    m = float(cos.mean())
    sd = float(cos.std()) or 1.0
    s = (cos - m) / sd
    a = bb = 0.0
    for _ in range(50):  # Newton on two numbers
        p = _sigmoid(a * s + bb)
        g = sw * (p - y)
        h = sw * p * (1 - p)
        ga, gb = float(g @ s) + 1e-2 * a, float(g.sum())
        haa, hab, hbb = float(h @ (s * s)) + 1e-2, float(h @ s), float(h.sum()) + 1e-9
        det = haa * hbb - hab * hab
        if det <= 0:
            break
        da, db = (hbb * ga - hab * gb) / det, (haa * gb - hab * ga) / det
        a, bb = a - da, bb - db
        if abs(da) + abs(db) < 1e-9:
            break
    if not np.isfinite(a) or a <= 0:
        return 0.0, 0.0
    return a / sd, bb - a * m / sd


def words_scores(x: np.ndarray, t: np.ndarray, ab: tuple[float, float]) -> np.ndarray:
    a, b = ab
    return _sigmoid(a * (_unit(x) @ _unit(t)[0]) + b)


def fit(x: np.ndarray, y: np.ndarray, t: np.ndarray | None = None) -> Probe:
    """Fit on raw embeddings ``x`` (n x d) and labels ``y`` (1 = example),
    starting from the words ``t`` (a text embedding) when given."""
    u = _unit(x)
    y = np.asarray(y, dtype=np.float64)
    sw = _balance(y)
    mean = u.mean(axis=0)
    scale = u.std(axis=0) + 1e-6
    z = (u - mean) / scale
    w0 = np.zeros(z.shape[1])
    b0 = 0.0
    if t is not None:
        # cos(u, t) = z . (scale * t) + mean . t, so the words' logistic in z space:
        tu = _unit(t)[0]
        if tu.shape[0] != z.shape[1]:
            raise ValueError("embedding")
        a, bb = calibrate(x, y, tu)
        w0 = a * scale * tu
        b0 = a * float(mean @ tu) + bb
    w = w0.copy()
    b = b0
    # Adam on the weighted log loss: stable without tuning for these sizes.
    mw = np.zeros_like(w)
    vw = np.zeros_like(w)
    mb = vb = 0.0
    b1, b2, eps = 0.9, 0.999, 1e-8
    for t in range(1, ITERS + 1):
        p = _sigmoid(z @ w + b)
        g = sw * (p - y)
        gw = z.T @ g + L2 * (w - w0)
        gb = float(g.sum())
        mw = b1 * mw + (1 - b1) * gw
        vw = b2 * vw + (1 - b2) * gw * gw
        mb = b1 * mb + (1 - b1) * gb
        vb = b2 * vb + (1 - b2) * gb * gb
        lr = LR * 0.1
        w -= lr * (mw / (1 - b1**t)) / (np.sqrt(vw / (1 - b2**t)) + eps)
        b -= lr * (mb / (1 - b1**t)) / (np.sqrt(vb / (1 - b2**t)) + eps)
    return Probe(mean, scale, w, b)


def kth_best(s: np.ndarray, k: int) -> float:
    """The ``k``-th highest of a video's frame scores (k is capped by the frames)."""
    vals = np.sort(np.asarray(s, dtype=np.float64))[::-1]
    return float(vals[max(1, min(k, len(vals))) - 1])


def held_out_scores(
    x: np.ndarray,
    y: np.ndarray,
    seed: int = 0,
    t: np.ndarray | None = None,
    frames: list[np.ndarray | None] | None = None,
    min_agree: int = 1,
) -> tuple[np.ndarray, np.ndarray | None]:
    """Each item's score from a probe that did not see it (stratified folds),
    and with words ``t`` also each item's words-alone score, fitted the same way.

    ``frames``: per item, a video's frame vectors (None: one vector). Those
    items learn from ``x`` (their mean) but are scored as the live run scores
    them: the ``min_agree``-th best frame."""
    y = np.asarray(y)
    rng = np.random.default_rng(seed)
    folds = np.zeros(len(y), dtype=int)
    for cls in (0, 1):
        idx = np.flatnonzero(y == cls)
        rng.shuffle(idx)
        folds[idx] = np.arange(len(idx)) % FOLDS
    out = np.zeros(len(y))
    words = None if t is None else np.zeros(len(y))
    for f in range(FOLDS):
        test = folds == f
        p = fit(x[~test], y[~test], t)
        out[test] = p.scores(x[test])
        ab = calibrate(x[~test], y[~test], t) if t is not None else (0.0, 0.0)
        if words is not None and t is not None:
            words[test] = words_scores(x[test], t, ab) if ab[0] > 0 else 0.0
        for i in np.flatnonzero(test) if frames is not None else ():
            f = frames[i]
            if f is None or len(f) < 2:
                continue
            out[i] = kth_best(p.scores(f), min_agree)
            if words is not None and t is not None:
                words[i] = kth_best(words_scores(f, t, ab), min_agree) if ab[0] > 0 else 0.0
    return out, words


def curve(scores: np.ndarray, y: np.ndarray) -> list[dict[str, Any]]:
    """Held-out counts at each threshold step. Counts only."""
    y = np.asarray(y) > 0
    out = []
    for s in STEPS:
        pick = scores >= s
        out.append(
            {
                "at": s,
                "found": int(np.sum(pick & y)),
                "missed": int(np.sum(~pick & y)),
                "wrong": int(np.sum(pick & ~y)),
            }
        )
    return out


def precision(step: dict[str, Any], others: int = 0, library_others: int = 0) -> float:
    """How often a yes is right. With ``others`` (how many other items were
    sampled) and ``library_others`` (how many other items the library has),
    the wrong picks are scaled up to the whole library: a sample of a few
    hundred others makes a rare tag look far better than it will be."""
    wrong = float(step["wrong"])
    if others > 0 and library_others > others:
        wrong = wrong / others * library_others
    picked = step["found"] + wrong
    return step["found"] / picked if picked else 0.0


def default_threshold(
    steps: list[dict[str, Any]], others: int = 0, library_others: int = 0
) -> tuple[float, bool]:
    """(threshold, meets target). The lowest step at the target precision,
    judged on the whole library; if none reaches it, the most precise step
    (the page warns)."""
    for st in steps:
        if st["found"] and precision(st, others, library_others) >= TARGET_PRECISION:
            return float(st["at"]), True
    best = max(steps, key=lambda st: (precision(st, others, library_others), st["found"]))
    return float(best["at"]), False


@dataclass(frozen=True)
class Learned:
    probe: Probe
    steps: list[dict[str, Any]]
    threshold: float
    meets_target: bool
    words: list[dict[str, Any]] | None = None  # held-out counts of the words alone


def learn(
    x: np.ndarray,
    y: np.ndarray,
    seed: int = 0,
    library_others: int = 0,
    t: np.ndarray | None = None,
    frames: list[np.ndarray | None] | None = None,
    min_agree: int = 1,
    counted: np.ndarray | None = None,
) -> Learned:
    """``library_others``: how many items in the library are not examples.
    ``t``: the operator's words as a text embedding (optional). ``frames``
    and ``min_agree``: see held_out_scores. ``counted``: which items the
    held-out counts are made from (None: all). The rest are learned from only:
    the operator's yes or no answers, which were picked for being hard and
    would make every version look worse than it is on a library."""
    held, words = held_out_scores(x, y, seed, t, frames, min_agree)
    use = np.ones(len(y), dtype=bool) if counted is None else np.asarray(counted, dtype=bool)
    steps = curve(held[use], np.asarray(y)[use])
    others = int(np.sum(np.asarray(y)[use] <= 0))
    thr, ok = default_threshold(steps, others, library_others)
    return Learned(
        fit(x, y, t),
        steps,
        thr,
        ok,
        None if words is None else curve(words[use], np.asarray(y)[use]),
    )
