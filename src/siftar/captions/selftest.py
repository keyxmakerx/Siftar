"""The captioner's own check, on pictures it draws itself.

Three plain generated pictures (a circle, a square and a triangle on white).
Each must give a short, non-empty answer that passes the minor-safety text
screen, and at least two of the answers must name their shape. Run by the
captioner service after it starts a model and before it says "ready".
"""

from __future__ import annotations

import io
from collections.abc import Callable

from PIL import Image, ImageDraw

from ..describe import blocks
from ..tagging import safety

SHAPES = ("circle", "square", "triangle")


def pictures(px: int = 384) -> list[bytes]:
    out: list[bytes] = []
    colours = {"circle": (200, 30, 30), "square": (30, 60, 200), "triangle": (20, 150, 60)}
    for shape in SHAPES:
        img = Image.new("RGB", (px, px), (255, 255, 255))
        d = ImageDraw.Draw(img)
        m = px // 5
        box = (m, m, px - m, px - m)
        if shape == "circle":
            d.ellipse(box, fill=colours[shape])
        elif shape == "square":
            d.rectangle(box, fill=colours[shape])
        else:
            d.polygon([(px // 2, m), (px - m, px - m), (m, px - m)], fill=colours[shape])
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=90)
        out.append(buf.getvalue())
    return out


def run(caption: Callable[[bytes], str], *, max_chars: int) -> dict[str, int]:
    """Counts only: pictures, answered, named (the shape is in the answer),
    empty, too_long, flagged, failed."""
    c = {
        "pictures": 0,
        "answered": 0,
        "named": 0,
        "empty": 0,
        "too_long": 0,
        "flagged": 0,
        "failed": 0,
    }
    for shape, jpeg in zip(SHAPES, pictures(), strict=True):
        c["pictures"] += 1
        try:
            raw = caption(jpeg)
        except Exception:  # noqa: BLE001 - any failure is a failed check
            c["failed"] += 1
            continue
        if len(raw) > max_chars * 8:
            c["too_long"] += 1
            continue
        body = blocks.clean([raw], max_chars=max_chars)
        if not body:
            c["empty"] += 1
        elif safety.text_flagged(body):
            c["flagged"] += 1
        else:
            c["answered"] += 1
            c["named"] += int(shape in body.lower())
    return c


def passed(counts: dict[str, int]) -> bool:
    """Every picture answered cleanly, and most answers name the shape: a
    model that can't see would rarely get them."""
    n = counts["pictures"]
    return n > 0 and counts["answered"] == n and counts["named"] * 3 >= n * 2
