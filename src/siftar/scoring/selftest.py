"""A model's self-test, run before it can be switched on.

Two parts:

* **Generated pictures** (flat colours, a gradient, seeded noise, odd shapes,
  a transparent image) check that the model loads, gives one finite score
  per label between 0 and 1, and gives the same answer twice.
* **Generated sounds** instead, for a sound model (silence, a tone, noise, a
  sweep, a short blip), with the same checks.
* **Your test pictures** (optional, picture models): a folder of public, safe-for-work
  pictures with an ``expect.toml`` that lists labels each one should get,
  for example ``"beach.jpg" = ["beach", "sky"]``. At least ``min_hit_ratio``
  of the expected labels must reach ``threshold``.

The result is counts only. A pass marks the version "tested"; a fail holds it.
"""

from __future__ import annotations

import sqlite3
import time
import tomllib
from pathlib import Path
from typing import Any

from ..failures import SiftarError
from ..models import store as mstore
from ..models.manifest import Manifest
from ..models.store import ModelStore
from ..tagging.safety import SAFETY_MIN_SCORE, indicates_minor
from .imaging import decode
from .scorer import Scorer

EXPECT_FILE = "expect.toml"
_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}


def generated() -> list[Any]:
    import numpy as np
    from PIL import Image

    rng = np.random.default_rng(7)
    out = [Image.new("RGB", (256, 256), c) for c in ((255, 255, 255), (0, 0, 0), (40, 120, 200))]
    grad = np.tile(np.linspace(0, 255, 320, dtype=np.uint8), (200, 1))
    out.append(Image.fromarray(np.stack([grad, grad[::-1], grad], axis=2)))
    out.append(Image.fromarray(rng.integers(0, 256, (240, 240, 3), dtype=np.uint8)))
    out.append(Image.new("RGB", (40, 600), (200, 180, 90)))  # very tall
    out.append(Image.new("RGB", (900, 30), (90, 180, 200)))  # very wide
    rgba = Image.new("RGBA", (200, 200), (255, 0, 0, 0))
    rgba.paste((0, 200, 0, 255), (50, 50, 150, 150))
    out.append(rgba.convert("RGB"))
    return out


def _load_expect(folder: Path) -> tuple[dict[str, list[str]], float, float]:
    with (folder / EXPECT_FILE).open("rb") as fh:
        raw = tomllib.load(fh)
    threshold = float(raw.pop("threshold", 0.35))
    ratio = float(raw.pop("min_hit_ratio", 0.8))
    expect = {str(k): [str(x) for x in v] for k, v in raw.items() if isinstance(v, list)}
    return expect, threshold, ratio


def run_self_test(
    conn: sqlite3.Connection,
    store: ModelStore,
    m: Manifest,
    *,
    images: Path | None = None,
    scorer: Scorer | None = None,
    record: bool = True,
) -> dict[str, int | bool]:
    counts: dict[str, int | bool] = {}
    passed = True
    from . import sound

    hears = sound.is_sound(m)
    try:
        if scorer is not None:
            sc = scorer
        else:
            sc = sound.SoundScorer(store, m) if hears else Scorer(store, m)
    except SiftarError:
        counts["load_failed"] = 1
        passed = False
        sc = None

    if sc is not None:
        import numpy as np

        counts["labels"] = len(sc.info.labels)
        counts["labels_on_safety_list"] = sum(1 for n in sc.info.labels if indicates_minor(n))
        minor_idx = [i for i, n in enumerate(sc.info.labels) if indicates_minor(n)]
        bad = unstable = safety_hits = 0
        times: list[float] = []
        pics = sound.generated(sc.rate) if hears else generated()
        for img in pics:
            try:
                t0 = time.perf_counter()
                a = sc.raw(img)
                times.append(time.perf_counter() - t0)
                b = sc.raw(img)
            except SiftarError:
                bad += 1
                continue
            if a.shape[0] != len(sc.info.labels) or not np.all((a >= 0) & (a <= 1)):
                bad += 1
            if not np.allclose(a, b, atol=1e-4):
                unstable += 1
            if minor_idx and float(a[minor_idx].max()) >= SAFETY_MIN_SCORE:
                safety_hits += 1
        counts["generated"] = len(pics)
        counts["generated_bad"] = bad
        counts["generated_unstable"] = unstable
        # Informational: a photo like this would be skipped. It does not fail the test.
        counts["generated_safety_skips"] = safety_hits
        counts["ms_per_image"] = int(1000 * sorted(times)[len(times) // 2]) if times else 0
        passed = passed and bad == 0 and unstable == 0

        if images is not None and not hears:
            expect, threshold, min_ratio = _load_expect(images)
            want = hit = missing = 0
            for fname, labels in sorted(expect.items()):
                p = images / fname
                if p.suffix.lower() not in _IMAGE_EXT or not p.is_file():
                    missing += 1
                    continue
                try:
                    s = sc.score(decode(p.read_bytes()))
                except SiftarError:
                    missing += 1
                    continue
                for lbl in labels:
                    want += 1
                    hit += int(s.get(lbl, 0.0) >= threshold)
            counts["test_pictures"] = len(expect)
            counts["test_pictures_unreadable"] = missing
            counts["expected_labels"] = want
            counts["expected_labels_hit"] = hit
            passed = passed and missing == 0 and want > 0 and hit >= min_ratio * want

    counts_only = {k: int(v) for k, v in counts.items()}
    if record:
        mstore.record_test(conn, m.name, m.version, passed=passed, counts=counts_only)
    return {"passed": passed, **counts_only}
