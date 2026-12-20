"""Decide a picture's style from its CLIP embedding and a few neutral sentences.

Each style has a handful of sentences (``prompts.toml``). A picture's score
for a style is its best cosine similarity with that style's sentences; the
styles are then weighed against each other with a softmax at CLIP's usual
scale. The top style is kept, and a second one when it gets at least
``second_min`` of the weight. When the top style gets less than
``min_confidence``, the picture is ``unknown`` and every model runs on it.

The router's fingerprint covers the CLIP model and the sentences, so a
change of either makes earlier decisions count as "not sorted yet".
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..db import kv_get, kv_set, tx
from ..models.manifest import Style

PROMPTS = Path(__file__).with_name("prompts.toml")
UNKNOWN = "unknown"
SCALE = 100.0  # CLIP's logit scale


def load_prompts(path: Path = PROMPTS) -> dict[Style, list[str]]:
    with path.open("rb") as fh:
        raw = tomllib.load(fh)["styles"]
    out = {Style(k): [str(x) for x in v] for k, v in raw.items()}
    if set(out) != set(Style) or any(not v for v in out.values()):
        raise ValueError("every style needs at least one sentence")
    return out


def fingerprint(clip_model: str, path: Path = PROMPTS) -> str:
    h = hashlib.sha256(clip_model.encode() + b"\0" + path.read_bytes())
    return h.hexdigest()[:16]


@dataclass(frozen=True)
class Decision:
    styles: tuple[str, ...]  # one or two Style values, or ("unknown",)
    confidence: str  # high, medium or low

    @property
    def text(self) -> str:
        return ",".join(self.styles)


def _unit(v: Sequence[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    if n == 0 or not math.isfinite(n):
        raise ValueError("embedding")
    return [x / n for x in v]


class Router:
    def __init__(
        self,
        text_vectors: dict[Style, list[list[float]]],
        *,
        second_min: float = 0.25,
        min_confidence: float = 0.45,
    ) -> None:
        self.vectors = {s: [_unit(v) for v in vs] for s, vs in text_vectors.items()}
        dims = {len(v) for vs in self.vectors.values() for v in vs}
        if len(dims) != 1:
            raise ValueError("embedding")
        self.dim = dims.pop()
        self.second_min = second_min
        self.min_confidence = min_confidence

    def weights(self, image_vector: Sequence[float]) -> dict[Style, float]:
        if len(image_vector) != self.dim:
            raise ValueError("embedding")
        img = _unit(image_vector)
        best = {
            s: max(sum(a * b for a, b in zip(img, v, strict=True)) for v in vs)
            for s, vs in self.vectors.items()
        }
        top = max(best.values())
        ex = {s: math.exp(SCALE * (x - top)) for s, x in best.items()}
        total = sum(ex.values())
        return {s: e / total for s, e in ex.items()}

    def decide(self, image_vector: Sequence[float]) -> Decision:
        w = sorted(self.weights(image_vector).items(), key=lambda kv: (-kv[1], kv[0].value))
        (s1, p1), (s2, p2) = w[0], w[1]
        if p1 < self.min_confidence:
            return Decision((UNKNOWN,), "low")
        conf = "high" if p1 >= 0.8 else "medium"
        if p2 >= self.second_min:
            return Decision((s1.value, s2.value), conf)
        return Decision((s1.value,), conf)


def text_vectors(
    conn: sqlite3.Connection,
    fp: str,
    embed: Callable[[str], list[float]],
    prompts: dict[Style, list[str]] | None = None,
) -> dict[Style, list[list[float]]]:
    """The sentences' embeddings, asked for once per fingerprint and kept in kv."""
    key = f"routing.text.{fp}"
    raw = kv_get(conn, key)
    if raw:
        return {Style(k): v for k, v in json.loads(raw).items()}
    prompts = prompts or load_prompts()
    out = {s: [embed(t) for t in ts] for s, ts in prompts.items()}
    with tx(conn):
        # Only the current fingerprint is kept.
        conn.execute("DELETE FROM kv WHERE key LIKE 'routing.text.%'")
        kv_set(conn, key, json.dumps({s.value: v for s, v in out.items()}))
    return out
