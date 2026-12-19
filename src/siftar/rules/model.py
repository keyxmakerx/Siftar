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
```

Tag paths are relative to the parent tag. Rules are applied in order; when
two rules set the same field, the first one wins. ``enabled = false`` keeps a
rule in the file but switches it off.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..tagging.vocab import TagPath

Title = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.,+'()&:!-]{0,63}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class When(_Strict):
    all: list[TagPath] = Field(default_factory=list)
    any: list[TagPath] = Field(default_factory=list)
    none: list[TagPath] = Field(default_factory=list)
    type: Literal["image", "video"] | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> When:
        if not (self.all or self.any):
            raise ValueError("a rule needs 'all' or 'any' tags")
        return self

    def matches(self, tags: set[str], asset_type: str) -> bool:
        if self.type is not None and asset_type != self.type:
            return False
        if any(t not in tags for t in self.all):
            return False
        if self.any and not any(t in tags for t in self.any):
            return False
        return not any(t in tags for t in self.none)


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


class Rules(_Strict):
    album_prefix: Annotated[str, StringConstraints(max_length=32)] = "Siftar: "
    stack_within_s: float = Field(10, gt=0, le=3600)  # gap that still counts as one burst
    rules: list[Rule] = Field(default_factory=list, max_length=500)


def load_rules(path: Path) -> Rules:
    with path.open("rb") as fh:
        return Rules.model_validate(tomllib.load(fh))


# The asset fields a rule can hold, and the Immich field each one sets.
FIELDS = {"favorite": "isFavorite", "visibility": "visibility", "rating": "rating"}


def has_trash(rules: Rules) -> bool:
    return any(r.enabled and r.then.trash for r in rules.rules)


def stack_rules(rules: Rules) -> list[int]:
    return [i for i, r in enumerate(rules.rules) if r.enabled and r.then.stack]


def wants_trash(rules: Rules, tags: set[str], asset_type: str) -> bool:
    return any(r.enabled and r.then.trash and r.when.matches(tags, asset_type) for r in rules.rules)


def desired(
    rules: Rules, tags: set[str], asset_type: str
) -> tuple[set[str], dict[str, object], int]:
    """What the rules want for one asset: (album titles, field -> value, conflicts)."""
    albums: set[str] = set()
    fields: dict[str, object] = {}
    conflicts = 0
    for r in rules.rules:
        if not r.enabled or not r.when.matches(tags, asset_type):
            continue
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
