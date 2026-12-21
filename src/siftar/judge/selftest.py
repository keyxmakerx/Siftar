"""Can the model do this at all? Three shapes Siftar draws itself.

Asked with the real request before the first picture of each load: every
answer must say no minor is shown, name the shape as "sure", and not be sure
of a shape that isn't there. Counts for nothing and is stored nowhere.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from ..captions.selftest import SHAPES, pictures
from ..failures import SiftarError
from .client import Answer

TAGS = ("Shape: Circle", "Shape: Square", "Shape: Triangle", "Animal: Dog", "Scene: Beach")


def passed(ask: Callable[[bytes, Sequence[str]], Answer]) -> bool:
    for i, jpeg in enumerate(pictures()):
        try:
            a = ask(jpeg, TAGS)
        except SiftarError:
            return False
        if not a.clear or a.sure != {i}:
            return False
    return len(SHAPES) == 3
