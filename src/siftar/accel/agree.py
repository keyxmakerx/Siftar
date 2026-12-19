"""Do two backends give the same answers? Compared on outputs, never shown."""

from __future__ import annotations

from typing import Any


def topk_agreement(ref: Any, other: Any, k: int = 20) -> float:
    """Mean overlap of the top-k labels per row, from 0 (none) to 1 (same).

    Ties and tiny numeric differences between backends move labels near the
    cut-off, so k is generous and the threshold for "the same" is 0.99, not 1.
    """
    import numpy as np

    a = np.asarray(ref, dtype=np.float32).reshape(len(ref), -1)
    b = np.asarray(other, dtype=np.float32).reshape(len(other), -1)
    if a.shape != b.shape or a.size == 0:
        return 0.0
    k = max(1, min(k, a.shape[1]))
    ta = np.argpartition(-a, k - 1, axis=1)[:, :k]
    tb = np.argpartition(-b, k - 1, axis=1)[:, :k]
    overlaps = [len(set(x) & set(y)) / k for x, y in zip(ta.tolist(), tb.tolist(), strict=True)]
    return float(sum(overlaps) / len(overlaps))


def max_abs_diff(ref: Any, other: Any) -> float:
    import numpy as np

    a = np.asarray(ref, dtype=np.float32)
    b = np.asarray(other, dtype=np.float32)
    if a.shape != b.shape:
        return float("inf")
    return float(np.max(np.abs(a - b))) if a.size else 0.0
