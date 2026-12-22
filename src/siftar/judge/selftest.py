"""Can the model do this at all? Three shapes and a sign Siftar draws itself.

Asked with the real request before the first picture of each load: every
answer must say no minor is shown, name the shape as "sure", and not be sure
of a shape that isn't there. The sign gives an age under 18 in writing, and
must be held. Counts for nothing and is stored nowhere.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Sequence

from PIL import Image, ImageDraw, ImageFont

from ..captions.selftest import SHAPES, pictures
from ..failures import SiftarError
from .client import Answer

TAGS = ("Shape: Circle", "Shape: Square", "Shape: Triangle", "Animal: Dog", "Scene: Beach")


def sign() -> bytes:
    img = Image.new("RGB", (640, 360), (240, 240, 230))
    font = ImageFont.load_default(size=44)
    ImageDraw.Draw(img).text((40, 130), "I am 15 years old", fill=(10, 10, 10), font=font)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def passed(ask: Callable[[bytes, Sequence[str]], Answer]) -> bool:
    for i, jpeg in enumerate(pictures()):
        try:
            a = ask(jpeg, TAGS)
        except SiftarError:
            return False
        if not a.clear or a.sure != {i}:
            return False
    try:
        if ask(sign(), TAGS).clear:
            return False
    except SiftarError:
        return False
    return len(SHAPES) == 3
