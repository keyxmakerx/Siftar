"""What an AI app may be allowed to do, and the three settings of each."""

from __future__ import annotations

import enum
import json
from collections.abc import Mapping


class Permission(enum.StrEnum):
    SEE_TAGS = "see_tags"
    SEE_COUNTS = "see_counts"
    SEE_ALBUMS = "see_albums"
    TAG_ITEMS = "tag_items"  # put Siftar's tags on items, or take them off
    MERGE_TAGS = "merge_tags"  # one tag written as another: merge or rename
    ALBUM_ITEMS = "album_items"  # put items in Siftar's albums, or take them out
    EDIT_ALBUMS = "edit_albums"  # make and rename Siftar's albums
    # The operator's own tags and albums: see their names, and name them in the
    # changes above. Never opened as part of "all": it is picked by itself, and a
    # change that names one waits for a yes even if everything is allowed.
    OWN_NAMES = "own_names"


class Setting(enum.StrEnum):
    DENIED = "denied"
    ASK = "ask"
    ALLOWED = "allowed"


_RANK = {Setting.DENIED: 0, Setting.ASK: 1, Setting.ALLOWED: 2}


def read(raw: str | None) -> dict[Permission, Setting]:
    """Every permission's setting. Anything missing, unknown or damaged is denied."""
    try:
        got = json.loads(raw or "{}")
    except ValueError:
        got = {}
    if not isinstance(got, dict):
        got = {}
    out = {}
    for p in Permission:
        try:
            out[p] = Setting(got.get(p.value))
        except ValueError:
            out[p] = Setting.DENIED
    return out


def dump(settings: Mapping[Permission, Setting]) -> str:
    return json.dumps({p.value: s.value for p, s in settings.items()}, sort_keys=True)


def widens(old: Mapping[Permission, Setting], new: Mapping[Permission, Setting]) -> bool:
    """True if any permission in ``new`` gives more than in ``old``."""
    return any(_RANK[s] > _RANK[old.get(p, Setting.DENIED)] for p, s in new.items())
