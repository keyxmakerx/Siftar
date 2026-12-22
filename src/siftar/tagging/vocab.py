"""The operator's mapping from model labels to their own tags.

The mapping file is local to each install and kept out of the repository. It
says which model labels become which tags, per family, with thresholds. The
repository ships only a safe-for-work example (config/mapping.example.toml).

Two kinds of rule:

* ``[[labels]]`` maps one model label to one tag path:
  ``{model = "scene-tagger", label = "sky", tag = "Scene/Sky"}``
* ``[[categories]]`` maps every label in one of a model's label categories to
  ``<family>/<Label As Title>``, for vocabularies with thousands of names:
  ``{model = "scene-tagger", category = "landmark", family = "Landmark"}``

The first segment of every tag path is its family. Families can be switched
off and have their own threshold and per-asset limit.

Agreement: by default one model is enough for a tag. A family's
``min_sources`` (or a per-tag entry in the ``[min_sources]`` table, which
wins) asks for that many *different models* to each pass the threshold for
the same tag path before it is planned. Learned tags count as their own model.

Share (videos only): a family's ``min_share`` (or a per-tag entry in the
``[min_share]`` table, which wins) asks that a model's label pass its
threshold in at least that fraction of a video's frames before it backs the
tag there: 0.5 means "in at least half of the video". Pictures ignore it.
The default, 0, changes nothing.

Questions: an optional ``[questions]`` table words a tag for a second-opinion
model (see judge/): tag path -> plain words. Without an entry it is asked
about the tag path itself. A tag named only here is asked about too.

A second opinion counts towards ``min_sources``, but never adds a tag that no
other model backs, unless the optional ``[judge_alone]`` table says so for
that tag (tag path -> true), for things the other models have no label for.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

_SEG = r"[A-Za-z0-9][A-Za-z0-9 _.+'()&:-]{0,63}"
TagPath = Annotated[str, StringConstraints(pattern=rf"^{_SEG}(/{_SEG}){{1,3}}$")]
Family = Annotated[str, StringConstraints(pattern=rf"^{_SEG}$")]
ModelName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
MAX_SOURCES = 16
Sources = Annotated[int, Field(ge=1, le=MAX_SOURCES)]
Share = Annotated[float, Field(ge=0, le=1)]
Wording = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FamilyConfig(_Strict):
    enabled: bool = True
    threshold: float = Field(0.35, gt=0, le=1)
    max: int = Field(10, ge=1, le=100)
    min_sources: int = Field(1, ge=1, le=MAX_SOURCES)
    min_share: float = Field(0.0, ge=0, le=1)  # videos: fraction of frames


class LabelRule(_Strict):
    model: ModelName
    label: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    tag: TagPath
    threshold: float | None = Field(None, gt=0, le=1)


class CategoryRule(_Strict):
    model: ModelName
    category: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    family: Family
    threshold: float | None = Field(None, gt=0, le=1)


class Mapping(_Strict):
    families: dict[Family, FamilyConfig] = Field(default_factory=dict)
    labels: list[LabelRule] = Field(default_factory=list)
    categories: list[CategoryRule] = Field(default_factory=list)
    # Per-tag agreement: tag path -> how many different models must agree.
    min_sources: dict[TagPath, Sources] = Field(default_factory=dict)
    # Per-tag share (videos): tag path -> fraction of frames the label must show in.
    min_share: dict[TagPath, Share] = Field(default_factory=dict)
    # How to ask a second-opinion model about a tag: tag path -> plain words.
    questions: dict[TagPath, Wording] = Field(default_factory=dict)
    # Tags a second-opinion model may add with no other model behind it.
    judge_alone: dict[TagPath, bool] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _families_known(self) -> Mapping:
        for r in self.labels:
            self.families.setdefault(r.tag.split("/", 1)[0], FamilyConfig())
        for c in self.categories:
            self.families.setdefault(c.family, FamilyConfig())
        for t in [*self.questions, *self.judge_alone]:
            self.families.setdefault(t.split("/", 1)[0], FamilyConfig())
        return self

    def family(self, name: str) -> FamilyConfig:
        return self.families.get(name, FamilyConfig())

    def sources_needed(self, path: str, family: str) -> int:
        """How many different models must agree on ``path`` (1 = any one)."""
        return self.min_sources.get(path, self.family(family).min_sources)

    def share_needed(self, path: str, family: str) -> float:
        """On a video, the fraction of frames a label must show in (0 = any)."""
        return self.min_share.get(path, self.family(family).min_share)

    def unreachable_agreement(self) -> int:
        """Agreement settings no mapping can meet: more models asked for than map
        to that tag (per-tag entries) or to that family (family settings). They
        are not an error; the dry run counts them so the operator can fix them."""
        by_tag: dict[str, set[str]] = {}
        by_fam: dict[str, set[str]] = {}
        for r in self.labels:
            by_tag.setdefault(r.tag, set()).add(r.model)
            by_fam.setdefault(r.tag.split("/", 1)[0], set()).add(r.model)
        for c in self.categories:
            by_fam.setdefault(c.family, set()).add(c.model)
        n = sum(1 for t, k in self.min_sources.items() if k > len(by_tag.get(t, set())))
        n += sum(
            1
            for f, cfg in self.families.items()
            if cfg.min_sources > 1 and cfg.min_sources > len(by_fam.get(f, set()))
        )
        return n


def load_mapping(path: Path) -> Mapping:
    with path.open("rb") as fh:
        return Mapping.model_validate(tomllib.load(fh))


_TITLE_SPLIT = re.compile(r"[_\s]+")


def pretty(label: str) -> str | None:
    """Turn a raw model label into a tag segment: "golden_retriever" -> "Golden Retriever".

    Returns None if the label can't be a safe tag segment (slashes, control
    characters or an odd alphabet), so it is skipped rather than mangled.
    """
    words = [w for w in _TITLE_SPLIT.split(label.strip()) if w]
    if not words:
        return None
    seg = " ".join(w[:1].upper() + w[1:] for w in words)
    return seg if re.fullmatch(_SEG, seg) else None
