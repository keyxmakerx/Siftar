"""The operator's rules file (TOML), kept outside the repository.

```toml
[[rules]]
title = "Beach days"
when = { all = ["Scene/Beach"], none = ["Style/Screenshot"], type = "image" }
then = { album = "Beach", favorite = true }

[[rules]]
title = "Screenshots out of the timeline"
when = { any = ["Style/Screenshot"] }
then = { archive = true }

[[rules]]
title = "Mostly beach videos"
when = { any = ["Scene/Beach"], type = "video", share = 0.5 }
then = { album = "Beach videos" }
```

``share`` (videos only) asks that the tags show in at least that share of
the video's frames: 0.5 is "in at least half of the video".

```toml
[[rules]]
title = "Beach with friends"
when = { any = ["Scene/Beach"], people = ["<id or link>"], server = "main" }
then = { album = "Beach with friends" }
```

Next to tags, ``when`` can ask for ``people``, ``places``, ``cameras``, the days
``taken_from`` and ``taken_to``, and ``in_no_album``. Immich answers those (see
facts.py). A rule always needs a tag as well.

Tag paths are relative to the parent tag. Rules are applied in order; when
two rules set the same field, the first one wins. ``enabled = false`` keeps a
rule in the file but switches it off.
"""

from __future__ import annotations

import datetime as _dt
import re
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from ..tagging.vocab import TagPath

Title = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.,+'()&:!-]{0,63}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _ref(page: str) -> Callable[[object], object]:
    """Reads an id, or the link of its page in Immich (only the id is kept)."""
    link = re.compile(rf"/{page}/({_UUID.pattern})(?:[/?#]|$)")

    def read(v: object) -> object:
        if not isinstance(v, str):
            return v
        v = v.strip()
        if _UUID.fullmatch(v):
            return v.lower()
        m = link.search(v)
        return m.group(1).lower() if m else v

    return read


_ID = StringConstraints(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
PersonRef = Annotated[str, BeforeValidator(_ref("people")), _ID]


def _day(v: object) -> object:
    """A day as text, also from a TOML date."""
    if type(v) is _dt.date:
        return v.isoformat()
    if isinstance(v, str):
        if len(v) != 10:
            raise ValueError("not a day")
        _dt.date.fromisoformat(v)
    return v


Day = Annotated[str, BeforeValidator(_day), StringConstraints(pattern=r"^\d{4}-\d\d-\d\d$")]
Name = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00-\x1f]+$"
    ),
]


class When(_Strict):
    all: list[TagPath] = Field(default_factory=list)
    any: list[TagPath] = Field(default_factory=list)
    none: list[TagPath] = Field(default_factory=list)
    type: Literal["image", "video"] | None = None
    # Videos only: the rule's tags must show in at least this share of the
    # video's frames (0.5 = "in at least half of the video"). Each "all" tag
    # must, and at least one "any" tag. Pictures ignore it.
    share: float | None = Field(None, gt=0, le=1)
    # What Immich knows about the item (see facts.py). Each kind that is set must
    # hold; in a list, one is enough. ``server``: whose people they are, because
    # every server has its own. On another server the rule matches nothing.
    people: list[PersonRef] = Field(default_factory=list, max_length=50)
    server: str | None = Field(None, min_length=1, max_length=64)
    places: list[Name] = Field(default_factory=list, max_length=50)
    cameras: list[Name] = Field(default_factory=list, max_length=50)
    taken_from: Day | None = None
    taken_to: Day | None = None
    # In none of your albums. Those Siftar made don't count.
    in_no_album: Literal[True] | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> When:
        if not (self.all or self.any):
            raise ValueError("a rule needs 'all' or 'any' tags")
        if bool(self.people) != (self.server is not None):
            raise ValueError("people need their server")
        if self.taken_from and self.taken_to and self.taken_from > self.taken_to:
            raise ValueError("days the wrong way round")
        return self

    @property
    def more(self) -> bool:
        """Whether it asks for anything that Immich has to answer."""
        return self.days or self.moving

    @property
    def days(self) -> bool:
        return bool(self.taken_from or self.taken_to)

    @property
    def moving(self) -> bool:
        """Whether it asks for something that can change by itself: a person, a
        place, a camera or the albums of an item."""
        return bool(self.people or self.places or self.cameras or self.in_no_album)

    def tags_only(self) -> dict[str, object]:
        """As it was written before these existed, if it uses none of them."""
        out = self.model_dump()
        for k in _MORE:
            if not out[k]:
                del out[k]
        return out

    def matches(
        self, tags: set[str], asset_type: str, shares: Mapping[str, float] | None = None
    ) -> bool:
        """The tags, type and share only: see ``matching`` for the rest.
        ``shares``: this video's tag shares (see tagging/shares). A video
        with no share for a tag (tagged before shares were kept) doesn't meet
        a share condition."""
        if self.type is not None and asset_type != self.type:
            return False
        if self.share is not None and asset_type == "video":
            sh = shares or {}
            need = self.share - 1e-9

            def ok(t: str) -> bool:
                return t in tags and sh.get(t, 0.0) >= need

        else:

            def ok(t: str) -> bool:
                return t in tags

        if any(not ok(t) for t in self.all):
            return False
        if self.any and not any(ok(t) for t in self.any):
            return False
        return not any(t in tags for t in self.none)


_MORE = ("people", "server", "places", "cameras", "taken_from", "taken_to", "in_no_album")


class Then(_Strict):
    album: Title | None = None
    archive: bool | None = None
    favorite: bool | None = None
    rating: int | None = Field(None, ge=0, le=5)
    # Into Immich's trash (never a hard delete). Needs rules.allow_trash and a
    # typed confirmation; favourites are never trashed.
    trash: Literal[True] | None = None
    # Stack matching items taken within ``stack_within_s`` of each other
    # (bursts). The favourite, or else the first one taken, goes on top.
    stack: Literal[True] | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Then:
        others = (self.album, self.archive, self.favorite, self.rating, self.stack)
        if self.trash and any(v is not None for v in others):
            raise ValueError("trash goes in a rule of its own")
        if self.trash is None and all(v is None for v in others):
            raise ValueError("a rule needs an action")
        return self


class Rule(_Strict):
    title: Title
    # A rule switched off stays in the file but does nothing.
    enabled: bool = True
    when: When
    then: Then

    @model_validator(mode="after")
    def _trash_plain(self) -> Rule:
        w = self.when
        if self.then.trash and (w.people or w.places or w.in_no_album):
            raise ValueError("a trash rule can't ask for these")
        return self


AlbumRef = Annotated[str, BeforeValidator(_ref("albums")), _ID]


class AlbumRule(_Strict):
    """A clean-up of Siftar's albums. Each one is standing: every rules run
    makes it so again, and does nothing once it already is.

    * ``rename`` a Siftar album ``to`` a new name.
    * ``merge`` Siftar albums ``into`` one. Their items move; the old albums
      stay, empty. Needs ``allow = true``.
    * ``adopt`` one of your own albums (its id or link in Immich) so rules
      can use it under ``name``. Needs ``allow = true``.

    Rules that still name an old album follow it to its new name.
    """

    enabled: bool = True
    rename: Title | None = None
    to: Title | None = None
    merge: list[Title] | None = Field(None, min_length=1, max_length=20)
    into: Title | None = None
    adopt: AlbumRef | None = None
    name: Title | None = None
    allow: bool = False

    @property
    def kind(self) -> str:
        return "rename" if self.rename else "merge" if self.merge else "adopt"

    @model_validator(mode="after")
    def _one(self) -> AlbumRule:
        kinds = [k for k in ("rename", "merge", "adopt") if getattr(self, k) is not None]
        if len(kinds) != 1:
            raise ValueError("one album action per entry")
        pairs = {"rename": "to", "merge": "into", "adopt": "name"}
        for k, other in pairs.items():
            if k != kinds[0] and getattr(self, other) is not None:
                raise ValueError("one album action per entry")
        if getattr(self, pairs[kinds[0]]) is None:
            raise ValueError("album action incomplete")
        if self.rename is not None and self.rename.casefold() == (self.to or "").casefold():
            raise ValueError("album action incomplete")
        if self.merge is not None:
            keys = [m.casefold() for m in self.merge]
            if len(set(keys)) != len(keys) or (self.into or "").casefold() in keys:
                raise ValueError("album action incomplete")
        if kinds[0] in ("merge", "adopt") and not self.allow:
            raise ValueError("album action needs allow")
        return self


class Duplicates(_Strict):
    """Group the duplicates Immich found: ``stack = true`` stacks each group,
    ``album = "..."`` puts them in a Siftar album. Never deletes, trashes or
    picks which copy to keep."""

    enabled: bool = True
    stack: Literal[True] | None = None
    album: Title | None = None

    @model_validator(mode="after")
    def _one(self) -> Duplicates:
        if (self.stack is None) == (self.album is None):
            raise ValueError("duplicates need stack or album")
        return self


class Rules(_Strict):
    album_prefix: Annotated[str, StringConstraints(max_length=32)] = "Siftar: "
    stack_within_s: float = Field(10, gt=0, le=3600)  # gap that still counts as one burst
    rules: list[Rule] = Field(default_factory=list, max_length=500)
    albums: list[AlbumRule] = Field(default_factory=list, max_length=100)
    duplicates: Duplicates | None = None

    @model_validator(mode="after")
    def _albums_sane(self) -> Rules:
        # Each old name goes one place, adopted names are unique, no loops.
        moved: dict[str, str] = {}
        names: set[str] = set()
        for a in self.albums:
            if not a.enabled:
                continue
            if a.adopt is not None:
                key = (a.name or "").casefold()
                if key in names:
                    raise ValueError("album adopted twice")
                names.add(key)
            for old in [a.rename] if a.rename else (a.merge or []):
                key = old.casefold()
                if key in moved:
                    raise ValueError("album moved twice")
                moved[key] = (a.to or a.into or "").casefold()
        for start in moved:
            seen = {start}
            cur = start
            while cur in moved:
                cur = moved[cur]
                if cur in seen:
                    raise ValueError("album names go round in a loop")
                seen.add(cur)
        return self

    def resolve(self, title: str) -> str:
        """Where a rule's album now lives, after renames and merges."""
        moved = self.aliases()
        cur = title
        for _ in range(len(moved) + 1):
            nxt = moved.get(cur.casefold())
            if nxt is None:
                return cur
            cur = nxt
        return cur

    def aliases(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for a in self.albums:
            if not a.enabled:
                continue
            if a.rename:
                out[a.rename.casefold()] = a.to or a.rename
            for old in a.merge or []:
                out[old.casefold()] = a.into or old
        return out

    def album_rules(self, kind: str) -> list[AlbumRule]:
        return [a for a in self.albums if a.enabled and a.kind == kind]

    def dup_mode(self) -> str | None:
        d = self.duplicates
        if d is None or not d.enabled:
            return None
        return "stack" if d.stack else "album"


def load_rules(path: Path) -> Rules:
    with path.open("rb") as fh:
        return Rules.model_validate(tomllib.load(fh))


# The asset fields a rule can hold, and the Immich field each one sets.
FIELDS = {"favorite": "isFavorite", "visibility": "visibility", "rating": "rating"}


def has_trash(rules: Rules) -> bool:
    return any(r.enabled and r.then.trash for r in rules.rules)


def stack_rules(rules: Rules) -> list[int]:
    return [i for i, r in enumerate(rules.rules) if r.enabled and r.then.stack]


def automatic(rules: Rules) -> Rules:
    """The part that may run by itself on new uploads: albums and details.

    Never trash, stacks (a burst can be split over two batches), duplicates or
    album clean-ups. What is left out is switched off, not removed, so a rule
    keeps its place in the list. The album entries stay, because rules follow
    them to an album's new name; the job doesn't carry them out."""
    out = []
    for r in rules.rules:
        then = r.then.model_copy(update={"trash": None, "stack": None})
        does = any(getattr(then, f) is not None for f in ("album", "archive", "favorite", "rating"))
        out.append(
            r.model_copy(update={"then": then if does else r.then, "enabled": r.enabled and does})
        )
    return rules.model_copy(update={"rules": out, "duplicates": None})


# What Immich says about one item: for a rule (its place in the list), whether
# all it asks beyond tags holds. None: Immich didn't tell.
Says = Callable[[int], bool | None]


def tagged(
    rules: Rules, tags: set[str], asset_type: str, shares: Mapping[str, float] | None = None
) -> list[int]:
    """The rules whose tags match, whatever else they ask for."""
    return [
        i
        for i, r in enumerate(rules.rules)
        if r.enabled and r.when.matches(tags, asset_type, shares)
    ]


def matching(
    rules: Rules,
    tags: set[str],
    asset_type: str,
    shares: Mapping[str, float] | None = None,
    says: Says | None = None,
) -> list[int]:
    """The rules that match, by their place in the list. A rule that asks for
    more than tags needs a yes from ``says``."""
    return [
        i
        for i in tagged(rules, tags, asset_type, shares)
        if not rules.rules[i].when.more or (says is not None and says(i) is True)
    ]


def has_share(rules: Rules) -> bool:
    return any(r.enabled and r.when.share is not None for r in rules.rules)


def wants_trash(
    rules: Rules,
    tags: set[str],
    asset_type: str,
    shares: Mapping[str, float] | None = None,
    *,
    with_ai: set[str] | None = None,
    says: Says | None = None,
) -> bool:
    """Whether a trash rule matches. ``with_ai``: the tags with what AI apps
    changed, and the operator's own corrections, counted in. The same rule must
    match on those as well, so either can only keep an item out of the trash."""
    return any(
        rules.rules[i].then.trash
        and (with_ai is None or rules.rules[i].when.matches(with_ai, asset_type, shares))
        for i in matching(rules, tags, asset_type, shares, says)
    )


def desired(
    rules: Rules,
    tags: set[str],
    asset_type: str,
    shares: Mapping[str, float] | None = None,
    says: Says | None = None,
) -> tuple[set[str], dict[str, object], int]:
    """What the rules want for one asset: (album titles, field -> value, conflicts)."""
    albums: set[str] = set()
    fields: dict[str, object] = {}
    conflicts = 0
    for i in matching(rules, tags, asset_type, shares, says):
        r = rules.rules[i]
        if r.then.album is not None:
            albums.add(r.then.album)
        for f, v in (
            ("favorite", r.then.favorite),
            (
                "visibility",
                None if r.then.archive is None else ("archive" if r.then.archive else "timeline"),
            ),
            ("rating", r.then.rating),
        ):
            if v is None:
                continue
            if f in fields and fields[f] != v:
                conflicts += 1
                continue
            fields.setdefault(f, v)
    return albums, fields, conflicts
