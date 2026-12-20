"""Find lines of text in a picture and read them.

Two ONNX models from the manifest: a detector that marks where text is (a
probability map, DB-style) and a recogniser that reads one line at a time
(CTC over the manifest's character list). Post-processing is plain numpy, so
no OpenCV is needed: the map is thresholded, split into connected regions,
each region's box is widened a little, cut out and read.

Every number about the models' output is checked; a malformed output is a
model fault, never a crash. The text read is returned to the caller only.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..accel import Backend
from ..accel.onnx import open_session
from ..failures import AssetFault, ErrorCode
from ..models.manifest import Manifest, Task
from ..models.store import ModelError, ModelStore

# Detector input: longest side at most this, both sides multiples of 32.
DET_MAX_SIDE = 960
DET_MEAN = (0.485, 0.456, 0.406)
DET_STD = (0.229, 0.224, 0.225)
MASK_THRESHOLD = 0.3  # a pixel is text at this probability
BOX_THRESHOLD = 0.6  # a region is kept if its mean probability reaches this
UNCLIP_RATIO = 1.5  # regions are widened by area * ratio / perimeter
MIN_REGION_PX = 10  # in detector pixels
MAX_LINES = 60  # lines read per picture, best first
REC_HEIGHT = 48
REC_MAX_WIDTH = 1600
MIN_LINE_CONF = 0.7  # mean character confidence for a line to count
MAX_CHARS = 20_000  # a character list longer than this is refused


@dataclass(frozen=True)
class Line:
    text: str
    confidence: float


def load_charset(path: Path) -> list[str]:
    """The recogniser's classes: blank, one character per line of the file, then a space."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ModelError(ErrorCode.MODEL_OUTPUT) from None
    chars = raw.split("\n")
    if chars and chars[-1] == "":
        chars.pop()
    chars = [c.rstrip("\r") for c in chars]
    if not chars or len(chars) > MAX_CHARS or any(len(c) != 1 for c in chars):
        raise ModelError(ErrorCode.MODEL_OUTPUT)
    return ["", *chars, " "]


def _runs(row: Any) -> list[tuple[int, int]]:
    import numpy as np

    d = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
    starts = np.flatnonzero(d == 1)
    ends = np.flatnonzero(d == -1)
    return list(zip(starts.tolist(), ends.tolist(), strict=True))


def regions(mask: Any) -> list[tuple[int, int, int, int, list[tuple[int, int, int]]]]:
    """Connected regions (8-neighbour) of a boolean mask, by row runs.

    Returns (y0, x0, y1, x1, runs) per region, ends exclusive; runs are
    (y, x_start, x_end).
    """
    parent: list[int] = []

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    all_runs: list[tuple[int, int, int, int]] = []  # y, xs, xe, id
    prev: list[tuple[int, int, int]] = []
    for y in range(mask.shape[0]):
        cur: list[tuple[int, int, int]] = []
        for xs, xe in _runs(mask[y]):
            rid = len(parent)
            parent.append(rid)
            for pxs, pxe, pid in prev:
                if pxs <= xe and xs <= pxe:  # touching or diagonal
                    ra, rb = find(rid), find(pid)
                    if ra != rb:
                        parent[max(ra, rb)] = min(ra, rb)
            cur.append((xs, xe, rid))
            all_runs.append((y, xs, xe, rid))
        prev = cur
    out: dict[int, list[Any]] = {}
    for y, xs, xe, rid in all_runs:
        root = find(rid)
        r = out.get(root)
        if r is None:
            out[root] = [y, xs, y + 1, xe, [(y, xs, xe)]]
        else:
            r[0] = min(r[0], y)
            r[1] = min(r[1], xs)
            r[2] = max(r[2], y + 1)
            r[3] = max(r[3], xe)
            r[4].append((y, xs, xe))
    return [tuple(v) for v in out.values()]  # type: ignore[misc]


def reading_order(boxes: list[Any]) -> list[Any]:
    """Top to bottom by line, then left to right. Boxes whose middles sit
    within half a line height of each other are on the same line."""
    rows: list[list[Any]] = []
    for b in sorted(boxes, key=lambda b: (b[1] + b[3]) / 2):
        mid, half = (b[1] + b[3]) / 2, (b[3] - b[1]) / 2
        if rows:
            r = rows[-1][0]
            if abs(mid - (r[1] + r[3]) / 2) <= max(half, (r[3] - r[1]) / 2):
                rows[-1].append(b)
                continue
        rows.append([b])
    return [b for row in rows for b in sorted(row, key=lambda b: b[0])]


class OcrReader:
    """Loads an OCR manifest's two models; ``read(img)`` gives its lines of text."""

    def __init__(
        self, store: ModelStore, m: Manifest, *, backend: Backend = Backend.CPU, threads: int = 4
    ) -> None:
        det = m.detector_file()
        lf = m.labels_file()
        if m.task is not Task.OCR or det is None or lf is None or not m.locked:
            raise ModelError(ErrorCode.INVARIANT)
        folder = store.final_dir(m)
        # Every file is checked against its fingerprint again before it is loaded.
        if not store.verify_dir(m, folder).ok:
            raise ModelError(ErrorCode.INVARIANT)
        self.manifest = m
        self.chars = load_charset(folder / lf.path)
        d = open_session(folder / det.path, backend, threads=threads)
        r = open_session(store.model_path(m), backend, threads=threads)
        self.backend = r.backend
        self.fell_back = d.fell_back or r.fell_back
        self._det = d.session
        self._rec = r.session
        if len(self._det.get_inputs()) != 1 or len(self._rec.get_inputs()) != 1:
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        self._det_in = self._det.get_inputs()[0].name
        self._rec_in = self._rec.get_inputs()[0].name

    # -- detection -------------------------------------------------------

    def boxes(self, img: Any) -> list[tuple[float, float, float, float]]:
        """Boxes (x0, y0, x1, y1) in picture pixels around lines of text, in reading order."""
        import numpy as np
        from PIL import Image

        w, h = img.size
        s = min(1.0, DET_MAX_SIDE / max(w, h))
        nw = max(32, int(round(w * s / 32)) * 32)
        nh = max(32, int(round(h * s / 32)) * 32)
        a = np.asarray(img.resize((nw, nh), Image.Resampling.BILINEAR), dtype=np.float32) / 255.0
        a = (a - np.asarray(DET_MEAN, np.float32)) / np.asarray(DET_STD, np.float32)
        x = np.ascontiguousarray(a.transpose(2, 0, 1)[None], dtype=np.float32)
        out = self._det.run(None, {self._det_in: x})[0]
        prob = np.asarray(out, dtype=np.float32)
        if prob.ndim != 4 or prob.shape[0] != 1 or prob.shape[1] != 1:
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        prob = prob[0, 0]
        if prob.shape != (nh, nw) or not np.all(np.isfinite(prob)):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        found: list[tuple[float, float, float, float, float]] = []
        for y0, x0, y1, x1, runs in regions(prob > MASK_THRESHOLD):
            n = sum(xe - xs for _, xs, xe in runs)
            if n < MIN_REGION_PX or min(y1 - y0, x1 - x0) < 2:
                continue
            score = float(sum(prob[y, xs:xe].sum() for y, xs, xe in runs)) / n
            if score < BOX_THRESHOLD:
                continue
            bh, bw = y1 - y0, x1 - x0
            grow = bh * bw * UNCLIP_RATIO / (2 * (bh + bw))
            found.append(
                (
                    max(0.0, (x0 - grow) * w / nw),
                    max(0.0, (y0 - grow) * h / nh),
                    min(float(w), (x1 + grow) * w / nw),
                    min(float(h), (y1 + grow) * h / nh),
                    score,
                )
            )
        found.sort(key=lambda b: -b[4] * (b[2] - b[0]) * (b[3] - b[1]))
        kept = found[:MAX_LINES]
        return [b[:4] for b in reading_order(kept)]

    # -- recognition -----------------------------------------------------

    def read_box(self, img: Any, box: tuple[float, float, float, float]) -> Line:
        import numpy as np
        from PIL import Image

        x0, y0, x1, y1 = (int(round(v)) for v in box)
        if x1 - x0 < 2 or y1 - y0 < 2:
            return Line("", 0.0)
        crop = img.crop((x0, y0, x1, y1))
        cw, ch = crop.size
        if ch > 1.5 * cw:
            crop = crop.transpose(Image.Transpose.ROTATE_90)
            cw, ch = crop.size
        nw = max(8, min(REC_MAX_WIDTH, int(np.ceil(REC_HEIGHT * cw / ch))))
        a = np.asarray(crop.resize((nw, REC_HEIGHT), Image.Resampling.BILINEAR), np.float32)
        a = (a / 255.0 - 0.5) / 0.5
        x = np.ascontiguousarray(a.transpose(2, 0, 1)[None], dtype=np.float32)
        out = np.asarray(self._rec.run(None, {self._rec_in: x})[0], dtype=np.float32)
        if out.ndim != 3 or out.shape[0] != 1 or out.shape[2] != len(self.chars):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        probs = out[0]
        if not np.all(np.isfinite(probs)):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        idx = probs.argmax(axis=1)
        best = probs.max(axis=1)
        text: list[str] = []
        conf: list[float] = []
        prev = 0
        for i, p in zip(idx.tolist(), best.tolist(), strict=True):
            if i != prev and i != 0:
                text.append(self.chars[i])
                conf.append(p)
            prev = i
        s = "".join(text).strip()
        return Line(s, float(np.mean(conf)) if conf else 0.0)

    def read(self, img: Any) -> list[str]:
        """The lines of text in an RGB picture that reach MIN_LINE_CONF, in reading order."""
        try:
            boxes = self.boxes(img)
        except ModelError:
            raise
        except Exception:  # noqa: BLE001 - a picture the model can't take is the asset's fault
            raise AssetFault(ErrorCode.DECODE) from None
        out: list[str] = []
        for b in boxes:
            line = self.read_box(img, b)
            if line.text and line.confidence >= MIN_LINE_CONF:
                out.append(line.text)
        return out
