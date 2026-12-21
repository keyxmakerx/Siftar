"""Load one image-tagging model and score pictures with it."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from ..accel import Backend
from ..accel.onnx import open_session
from ..config import Config
from ..db import kv_get
from ..failures import AssetFault, ErrorCode
from ..models.manifest import Activation, DetectSpec, Format, Manifest, Output, Task
from ..models.store import ModelError, ModelStore
from .imaging import prepare
from .labels import model_labels

# Scores below this are not stored: they can never pass a threshold, and
# keeping them would make the database many times larger.
KEEP_MIN = 0.05


def pick_backend(conn: sqlite3.Connection | None, cfg: Config, model: str) -> Backend:
    """The configured backend, or for "auto" the speed test's saved pick, else CPU."""
    if cfg.accel.backend != "auto":
        return Backend(cfg.accel.backend)
    if conn is not None:
        saved = kv_get(conn, f"accel.pick.{model}")
        if saved in {b.value for b in Backend}:
            return Backend(saved)
    return Backend.CPU


@dataclass
class Loaded:
    manifest: Manifest
    labels: list[str]
    categories: dict[str, str]
    backend: Backend
    fell_back: bool


class Scorer:
    def __init__(
        self, store: ModelStore, m: Manifest, *, backend: Backend = Backend.CPU, threads: int = 4
    ) -> None:
        tagger = m.task is Task.TAG and m.output is Output.MULTILABEL
        detector = m.task is Task.DETECT and m.output is Output.DETECTIONS
        if not (tagger or detector) or m.format is not Format.ONNX or m.input is None:
            raise ModelError(ErrorCode.INVARIANT)
        if not m.locked:
            raise ModelError(ErrorCode.INVARIANT)
        # Every file is checked against its fingerprint again before it is loaded.
        if not store.verify_dir(m, store.final_dir(m)).ok:
            raise ModelError(ErrorCode.INVARIANT)
        labels, cats = model_labels(store, m)
        # A detector's own classes (its labels are three pseudo-labels each).
        self._classes = labels[::3] if detector else []
        self._detect = (m.detect or DetectSpec()) if detector else None
        opened = open_session(store.model_path(m), backend, threads=threads)
        self._sess = opened.session
        inputs = self._sess.get_inputs()
        if len(inputs) != 1:
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        self._input = inputs[0].name
        self.spec = m.input
        self.info = Loaded(m, labels, cats, opened.backend, opened.fell_back)

    @property
    def is_detector(self) -> bool:
        return self._detect is not None

    @property
    def categories(self) -> dict[str, str]:
        return self.info.categories

    def raw(self, img: Any) -> Any:
        """The model's scores for one image, as a 1-D array (one per label)."""
        import numpy as np

        x = prepare(img, self.spec)
        out = self._sess.run(None, {self._input: x})[0]
        if self._detect is not None:
            return self._detections(out, img.size)
        y = np.asarray(out, dtype=np.float32).reshape(-1)
        if y.shape[0] != len(self.info.labels):
            # The labels do not fit the model: a broken install, not a bad photo.
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        act = self.spec.activation
        if act is Activation.SIGMOID:
            y = 1.0 / (1.0 + np.exp(-y))
        elif act is Activation.SOFTMAX:
            e = np.exp(y - y.max())
            y = e / e.sum()
        if not np.all(np.isfinite(y)):
            raise AssetFault(ErrorCode.MODEL_OUTPUT)
        return np.clip(y, 0.0, 1.0)

    def _detections(self, out: Any, size: tuple[int, int]) -> Any:
        """Boxes -> pseudo-label scores. The boxes go no further than this call."""
        import numpy as np

        from . import detect

        assert self._detect is not None  # noqa: S101 - set together with _classes
        boxes, cls = detect.decode_yolov8(out, len(self._classes))
        frame = detect.content_frame(size[0], size[1], self.spec)
        y = detect.class_scores(boxes, cls, self._classes, frame, self._detect)
        if y.shape[0] != len(self.info.labels):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        return np.clip(y, 0.0, 1.0)

    def score(self, img: Any) -> dict[str, float]:
        y = self.raw(img)
        out: dict[str, float] = {}
        for i in (y >= KEEP_MIN).nonzero()[0]:
            name = self.info.labels[int(i)]
            out[name] = max(out.get(name, 0.0), float(y[int(i)]))
        return out
