"""Tags hidden from AI apps.

A hidden tag covers every tag below it, whatever the case, and is matched both
with and without Siftar's parent tag in front, so "Trips/Sea" also hides
"Siftar/Trips/Sea". A tag merged with a hidden one is hidden too, on either
side of the merge: its items are the hidden tag's items.

``items`` hides the items as well as the name, which is the default; ``name``
hides only the name.
"""

from __future__ import annotations

import enum
import hashlib
import json
import sqlite3
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from ..tagging.layer import Layer


class Scope(enum.StrEnum):
    ITEMS = "items"
    NAME = "name"


TAG_MAX = 300


def fold(tag: str) -> str:
    """A tag path for comparing: one case, one form of each letter, single spaces."""
    text = unicodedata.normalize("NFKC", tag).casefold()
    text = unicodedata.normalize("NFKC", text)
    return "/".join(s for s in (" ".join(p.split()) for p in text.split("/")) if s)


def _under(key: str, top: str) -> bool:
    return key == top or key.startswith(top + "/")


@dataclass(frozen=True)
class Hidden:
    """The hidden tags of one moment, with what the saved merges add."""

    rows: tuple[tuple[str, Scope], ...]  # (folded tag, scope)
    parent: str  # folded
    merges: tuple[tuple[str, str], ...]  # folded, relative to the parent

    def _forms(self, key: str) -> set[str]:
        head = self.parent + "/"
        return {key, key[len(head) :]} if key.startswith(head) else {key}

    def _direct(self, key: str, scopes: Iterable[Scope]) -> bool:
        want = set(scopes)
        return any(
            _under(form, top)
            for form in self._forms(key)
            for top, scope in self.rows
            if scope in want
        )

    def _covers(self, tag: str, scopes: Iterable[Scope]) -> bool:
        key = fold(tag)
        if not key:
            return True  # nothing sensible to compare: hide it
        want = tuple(scopes)
        if self._direct(key, want):
            return True
        # Merges: every tag that ends up as the same tag shares its items.
        forms = self._forms(key)
        into = {b for a, b in self.merges if a in forms} | forms
        group = into | {a for a, b in self.merges if b in into}
        return any(self._direct(g, want) for g in group)

    def name(self, tag: str) -> bool:
        """True if the tag's name must not be given to an AI app."""
        return self._covers(tag, Scope)

    def items(self, tag: str) -> bool:
        """True if items with this tag must be left out as well."""
        return self._covers(tag, (Scope.ITEMS,))

    @property
    def hides_items(self) -> bool:
        return any(s is Scope.ITEMS for _, s in self.rows)

    def in_title(self, title: str) -> bool:
        """True if an album's title gives a hidden tag away: the tag's last
        part appears in it as whole words."""
        words = " " + " ".join(_words(title)) + " "
        return any(f" {' '.join(_words(k.rsplit('/', 1)[-1]))} " in words for k, _ in self.rows)

    def version(self) -> str:
        body = json.dumps([sorted(self.rows), self.parent, sorted(self.merges)])
        return hashlib.sha256(body.encode()).hexdigest()[:16]


def _words(text: str) -> list[str]:
    return "".join(c if c.isalnum() else " " for c in fold(text)).split()


def load(conn: sqlite3.Connection, parent: str, layer: Layer) -> Hidden:
    rows = tuple(
        (r["tag_key"], Scope(r["scope"]))
        for r in conn.execute("SELECT tag_key, scope FROM ai_hidden ORDER BY tag_key")
    )
    merges = tuple(sorted((fold(a), fold(b)) for a, b in layer.merges.items()))
    return Hidden(rows, fold(parent), merges)
