"""The tag and album names an AI app may be given.

Only names Siftar itself knows: tags from the operator's mapping and saved
merges, tags Siftar made on the server, and albums Siftar made. The operator's
own Immich tags and albums are not in Siftar's database, so they can't appear.

This is the one place names go through on their way out. Hidden tags are
dropped first. Names that suggest a minor, or give an
age under 18, are dropped too, always.
"""

from __future__ import annotations

import sqlite3
import unicodedata
from collections.abc import Callable

from ..config import Config
from ..rules.facts import telling_titles
from ..rules.model import Rules, load_rules
from ..tagging import layer as tag_layer
from ..tagging.safety import text_flagged
from ..tagging.vocab import load_mapping
from . import hidden
from .hidden import Hidden

NAME_MAX = 200


def filters(conn: sqlite3.Connection, cfg: Config) -> Hidden:
    return hidden.load(conn, cfg.siftar.parent_tag, tag_layer.load(conn))


def clean(name: str) -> str:
    """A name as one line of plain text: no control or invisible characters."""
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in name)
    return " ".join(text.split())[:NAME_MAX]


def tags(conn: sqlite3.Connection, cfg: Config, instance: str) -> list[str]:
    """Full tag paths, sorted. A mapping that can't be read adds nothing."""
    parent = cfg.siftar.parent_tag
    layer = tag_layer.load(conn)
    found = {
        r["value"]
        for r in conn.execute("SELECT value FROM tag_ids WHERE instance = ?", (instance,))
        if r["value"] != parent
    }
    try:
        mapping = load_mapping(cfg.tagging.mapping)
    except (OSError, ValueError):
        pass
    else:
        found |= {
            f"{parent}/{layer.tag(r.tag)}"
            for r in mapping.labels
            if mapping.family(r.tag.split("/", 1)[0]).enabled
        }
    h = filters(conn, cfg)
    return sorted(t for t in found if not h.name(t) and not text_flagged(t))


def album_filter(conn: sqlite3.Connection, cfg: Config) -> Callable[[str], bool]:
    """Whether an album title may be named to an AI app.

    Not if it gives a hidden tag away, or a rule fills the album from one, or
    from people or places, now or before: the title may name them. With a rules
    file that can't be read there is no way to tell, so no title may.
    """
    h = filters(conn, cfg)
    rules = Rules()
    if h.rows or cfg.rules.file.exists():
        try:
            rules = load_rules(cfg.rules.file)
        except (OSError, ValueError):
            return lambda _: False
    drop = telling_titles(rules) | {
        r["value"].casefold()
        for r in conn.execute(
            "SELECT DISTINCT a.value FROM album_ids a JOIN people_albums p"
            " ON p.instance = a.instance AND p.album_id = a.album_id"
        )
    }
    for r in rules.rules if h.rows else ():  # switched-off rules too: they may have filled it
        if r.then.album is None:
            continue
        if any(h.name(t) for t in (*r.when.all, *r.when.any)):
            drop |= {t.casefold() for t in (r.then.album, rules.resolve(r.then.album))}
    drop |= {(rules.album_prefix + t).casefold() for t in drop}
    return lambda t: t.casefold() not in drop and not h.in_title(t) and not text_flagged(t)


def albums(conn: sqlite3.Connection, cfg: Config, instance: str) -> list[str]:
    """Titles of the albums Siftar made on this server, as its rules name them,
    without the ones ``album_filter`` leaves out."""
    ok = album_filter(conn, cfg)
    found = {
        r["value"]
        for r in conn.execute("SELECT value FROM album_ids WHERE instance = ?", (instance,))
        if not r["value"].startswith("~")  # a transfer's own key, not a title
    }
    return sorted(t for t in found if ok(t))
