"""What a transfer copies: from where, to where, and which items.

A transfer copies by default. A move also sends each original to the
source's trash once its copy on the target has been checked; Immich keeps it
there for a while, and undo brings it back.

Items are picked on the source by one album (its id, from the album's link
in Immich) and/or by Siftar tags (items that have all of them). Copies can
go into a Siftar-owned album on the target, named by the operator.
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..config import Config, Role, Slug
from ..failures import ErrorCode, SiftarError
from ..tagging.vocab import TagPath

AlbumId = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$", to_lower=True
    ),
]

# An album name as people write them in Immich, in any language: one line. The
# names in rules are narrower; this one is mostly the source album's own.
AlbumName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]


class RolesMismatch(SiftarError):
    code = ErrorCode.INVARIANT


class TransferSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Slug
    target: Slug
    album: AlbumId | None = None
    tags: list[TagPath] = Field(default_factory=list, max_length=8)
    into: AlbumName | None = None  # a Siftar-owned album on the target for the copies
    # "move": after a checked copy, the original goes to the source's trash.
    mode: Literal["copy", "move"] = "copy"

    @model_validator(mode="after")
    def _sane(self) -> TransferSpec:
        if self.source == self.target:
            raise ValueError("source and target must differ")
        if self.album is None and not self.tags:
            raise ValueError("pick an album or tags")
        return self

    def version(self) -> str:
        raw = json.dumps(self.model_dump(), sort_keys=True).encode()
        return "xfer-" + hashlib.sha256(raw).hexdigest()[:16]

    def params(self) -> dict[str, str | int]:
        out: dict[str, str | int] = {"source": self.source}
        if self.album:
            out["album"] = self.album
        if self.tags:
            out["tags"] = ",".join(self.tags)  # tag paths can't hold a comma
        if self.into:
            out["into"] = self.into
        if self.mode == "move":
            out["mode"] = "move"
        return out

    @classmethod
    def from_job(cls, target: str, params: dict) -> TransferSpec:
        tags = params.get("tags") or ""
        return cls(
            source=params["source"],
            target=target,
            album=params.get("album"),
            tags=[t for t in str(tags).split(",") if t],
            into=params.get("into"),
            mode=params.get("mode") or "copy",
        )


def check_roles(cfg: Config, spec: TransferSpec) -> None:
    """The source must be set up as a source and the target as a target."""
    src = cfg.instance(spec.source)
    dst = cfg.instance(spec.target)
    if Role.SOURCE not in src.roles or Role.TARGET not in dst.roles:
        raise RolesMismatch()
