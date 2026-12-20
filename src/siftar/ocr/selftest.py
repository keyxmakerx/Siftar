"""An OCR model's self-test, run before it can be switched on.

Generated pictures only: blank, noise and gradient pictures must give no
text, and a few short phrases drawn with Pillow's own font must read back
(case and spacing aside), the same twice. The result is counts only.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from ..failures import SiftarError
from ..models import store as mstore
from ..models.manifest import Manifest
from ..models.store import ModelStore

PHRASES = (
    ("SIFTAR TEST 2026", 44, (10, 10, 10), (250, 250, 250)),
    ("Open daily", 40, (250, 250, 250), (30, 60, 120)),
    ("Exit 12", 56, (200, 30, 30), (240, 235, 200)),
    ("hello world", 36, (20, 90, 40), (255, 255, 255)),
)
MIN_READ = 3  # phrases that must read back


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


def phrase_pictures() -> list[tuple[str, Any]]:
    from PIL import Image, ImageDraw, ImageFont

    out = []
    for text, size, fg, bg in PHRASES:
        img = Image.new("RGB", (640, 200), bg)
        ImageDraw.Draw(img).text((30, 60), text, fill=fg, font=ImageFont.load_default(size=size))
        out.append((text, img))
    return out


def blank_pictures() -> list[Any]:
    from ..scoring.selftest import generated

    return generated()


def phrases_read(reader: Any) -> int:
    n = 0
    for text, img in phrase_pictures():
        if _norm(" ".join(reader.read(img))) == _norm(text):
            n += 1
    return n


def run_ocr_self_test(
    conn: sqlite3.Connection,
    store: ModelStore,
    m: Manifest,
    *,
    reader: Any | None = None,
    record: bool = True,
) -> dict[str, int | bool]:
    from .reader import OcrReader

    counts: dict[str, int] = {}
    passed = True
    try:
        r = reader or OcrReader(store, m)
    except SiftarError:
        counts["load_failed"] = 1
        r = None
        passed = False
    if r is not None:
        read = unstable = bad = noisy = 0
        times: list[float] = []
        for text, img in phrase_pictures():
            try:
                t0 = time.perf_counter()
                a = r.read(img)
                times.append(time.perf_counter() - t0)
                b = r.read(img)
            except SiftarError:
                bad += 1
                continue
            unstable += int(a != b)
            read += int(_norm(" ".join(a)) == _norm(text))
        for img in blank_pictures():
            try:
                noisy += int(bool(r.read(img)))
            except SiftarError:
                bad += 1
        counts.update(
            phrases=len(PHRASES),
            phrases_read=read,
            generated_bad=bad,
            generated_unstable=unstable,
            blank_with_text=noisy,
            ms_per_image=int(1000 * sorted(times)[len(times) // 2]) if times else 0,
        )
        passed = bad == 0 and unstable == 0 and read >= MIN_READ and noisy == 0
    if record:
        mstore.record_test(conn, m.name, m.version, passed=passed, counts=counts)
    return {"passed": passed, **counts}
