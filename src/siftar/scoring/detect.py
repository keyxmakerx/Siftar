"""Turn a detector's boxes into per-class scores. Numpy only, no I/O.

A detector (manifest task "detect") finds boxes, each with a class and a
confidence. Siftar never keeps a box: the boxes of one picture become three
scores per class, and are thrown away before the scores leave this module:

* ``<class>``: the best confidence of any box of that class,
* ``<class>:count>=2``: the second best (so it is high only if there are at
  least two confident boxes of that class),
* ``<class>:large``: the best confidence among boxes that cover at least
  ``large_share`` of the picture (letterbox padding left out).

These pseudo-labels are scored like any tagger's labels, so the tag mapping,
the minor-safety check, videos and the self-test treat them the same way.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..failures import AssetFault, ErrorCode
from ..models.manifest import DetectSpec, InputSpec, Resize
from ..models.store import ModelError

COUNT2 = ":count>=2"
LARGE = ":large"
SUFFIXES = ("", COUNT2, LARGE)


def pseudo_labels(classes: list[str]) -> list[str]:
    """The labels a detector scores, in output order: three per class."""
    return [c + s for c in classes for s in SUFFIXES]


@dataclass(frozen=True)
class Frame:
    """Where the real picture sits inside the model's square input, in input pixels."""

    left: float
    top: float
    width: float
    height: float


def content_frame(w: int, h: int, spec: InputSpec) -> Frame:
    """The picture's rectangle inside the input after prepare() (imaging.py)."""
    n = float(spec.size)
    if spec.resize is Resize.PAD:
        s = float(max(w, h))
        cw, ch = n * w / s, n * h / s
        return Frame((n - cw) / 2, (n - ch) / 2, cw, ch)
    return Frame(0.0, 0.0, n, n)  # squash and crop fill the whole input


def decode_yolov8(out: Any, n_classes: int) -> tuple[Any, Any]:
    """Raw output -> (boxes [N, 4] as x1, y1, x2, y2; scores [N, classes]).

    Accepts [1, 4 + C, N] (the usual export) or [1, N, 4 + C].
    """
    import numpy as np

    y = np.asarray(out, dtype=np.float32)
    if y.ndim == 3 and y.shape[0] == 1:
        y = y[0]
    want = 4 + n_classes
    if y.ndim != 2 or want not in y.shape:
        # The class list does not fit the model: a broken install, not a bad photo.
        raise ModelError(ErrorCode.MODEL_OUTPUT)
    if y.shape[1] != want:
        y = y.T  # [4 + C, N] -> one row per anchor
    if not np.all(np.isfinite(y)):
        raise AssetFault(ErrorCode.MODEL_OUTPUT)
    cx, cy, bw, bh = y[:, 0], y[:, 1], np.abs(y[:, 2]), np.abs(y[:, 3])
    boxes = np.stack([cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2], axis=1)
    return boxes, np.clip(y[:, 4:], 0.0, 1.0)


def _iou(box: Any, others: Any) -> Any:
    import numpy as np

    x1 = np.maximum(box[0], others[:, 0])
    y1 = np.maximum(box[1], others[:, 1])
    x2 = np.minimum(box[2], others[:, 2])
    y2 = np.minimum(box[3], others[:, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    a = (box[2] - box[0]) * (box[3] - box[1])
    b = (others[:, 2] - others[:, 0]) * (others[:, 3] - others[:, 1])
    union = a + b - inter
    return np.where(union > 0, inter / np.where(union > 0, union, 1), 0.0)


def nms(boxes: Any, conf: Any, iou: float, limit: int) -> list[int]:
    """Greedy non-maximum suppression: indexes of kept boxes, best first."""
    import numpy as np

    order = np.argsort(-conf, kind="stable")
    keep: list[int] = []
    while order.size and len(keep) < limit:
        i = int(order[0])
        keep.append(i)
        rest = order[1:]
        if not rest.size:
            break
        order = rest[_iou(boxes[i], boxes[rest]) <= iou]
    return keep


def class_scores(
    boxes: Any, scores: Any, classes: list[str], frame: Frame, spec: DetectSpec
) -> Any:
    """Boxes -> one value per pseudo-label (see pseudo_labels), as a 1-D array.

    Each box takes its best class (as YOLO post-processing does); NMS runs per
    class. Boxes are clipped to the picture before their share is measured.
    """
    import numpy as np

    n = len(classes)
    out = np.zeros(3 * n, dtype=np.float32)
    if scores.shape[0] == 0:
        return out
    best = scores.argmax(axis=1)
    conf = scores[np.arange(scores.shape[0]), best]
    sel = conf >= spec.conf_min
    boxes, best, conf = boxes[sel], best[sel], conf[sel]
    if conf.size == 0:
        return out
    fx1, fy1 = frame.left, frame.top
    fx2, fy2 = frame.left + frame.width, frame.top + frame.height
    area = max(frame.width * frame.height, 1e-6)
    cl = np.stack(
        [
            np.clip(boxes[:, 0], fx1, fx2),
            np.clip(boxes[:, 1], fy1, fy2),
            np.clip(boxes[:, 2], fx1, fx2),
            np.clip(boxes[:, 3], fy1, fy2),
        ],
        axis=1,
    )
    share = (cl[:, 2] - cl[:, 0]) * (cl[:, 3] - cl[:, 1]) / area
    left = spec.max_boxes
    for c in np.unique(best):
        if left <= 0:
            break
        idx = np.nonzero(best == c)[0]
        kept = idx[nms(cl[idx], conf[idx], spec.iou, left)]
        left -= len(kept)
        confs = np.sort(conf[kept])[::-1]
        k = 3 * int(c)
        out[k] = confs[0]
        if confs.size >= 2:
            out[k + 1] = confs[1]
        big = conf[kept][share[kept] >= spec.large_share]
        if big.size:
            out[k + 2] = big.max()
    return out
