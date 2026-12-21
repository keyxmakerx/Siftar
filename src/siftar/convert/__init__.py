"""Convert a model published only as safetensors into a Siftar ONNX model, once.

This runs in the separate converter image (docker/converter.Dockerfile), never
in the runtime images: it needs torch. The converter has no network, reads the
source file read-only, and writes only to its output folder. Three steps, each
in its own sandbox (docs/models.md):

1. ``siftar models fetch-source <recipe>`` (fetcher role, network): downloads the
   recipe's one pinned ``.safetensors`` file and checks its size and SHA-256.
2. ``siftar convert <recipe>`` (converter image, no network): checks the file
   again, rebuilds the network with Siftar's own code (no code from the model's
   repository is run), exports ONNX, compares the two, and writes the labels
   and a locked manifest with ``[source] kind = "converted"``.
3. ``siftar models import <folder>`` (fetcher role, no network): verifies and stores it.

Safetensors is plain tensors plus a JSON header; it cannot run code. Pickle-based
formats (.bin, .pt, .ckpt...) are refused here as everywhere else.
"""

from __future__ import annotations

import enum
import json
import struct
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..failures import ErrorCode, FaultClass, SiftarError
from ..models.manifest import Commit, HfRepo, ModelName, Sha256, Version

RECIPES_DIR = Path(__file__).parent / "recipes"
MAX_HEADER = 64 * 1024 * 1024
_DTYPES = {
    "F32": 4,
    "F16": 2,
    "BF16": 2,
    "F64": 8,
    "I64": 8,
    "I32": 4,
    "I16": 2,
    "I8": 1,
    "U8": 1,
    "BOOL": 1,
}


class Step(enum.StrEnum):
    """Converter progress, for the log (fixed names only)."""

    LOAD = "load"
    EXPORT = "export"
    PARITY = "parity"
    REFERENCE = "reference"


class ConvertError(SiftarError):
    fault = FaultClass.SIFTAR


class Recipe(BaseModel):
    """One pinned source file and what to make of it (convert/recipes/*.toml)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: ModelName  # the Siftar model name it becomes
    version: Version
    kind: str = Field(pattern=r"^hydra2$")  # which converter
    license: str = Field(pattern=r"^[A-Za-z0-9.+-]{1,64}$")
    repo: HfRepo
    revision: Commit
    path: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,199}\.safetensors$")
    sha256: Sha256
    bytes: int = Field(ge=1)
    architecture: str = Field(min_length=1, max_length=200)
    # Reference scores from the model's own code (by label number, never names),
    # checked after the export; see convert/hydra.py.
    reference: str | None = Field(None, pattern=r"^[a-z0-9.-]{1,64}\.json$")
    # For the catalogue on the Models page ("Add" converts it on your server).
    title: str | None = Field(None, min_length=1, max_length=80)
    summary: str | None = Field(None, min_length=1, max_length=300)
    upstream: str | None = Field(None, min_length=1, max_length=200)
    out_bytes: int = Field(0, ge=0)  # about how big the converted files are

    @property
    def filename(self) -> str:
        return PurePosixPath(self.path).name


def recipe_names() -> list[str]:
    return sorted(p.stem for p in RECIPES_DIR.glob("*.toml"))


def load_recipe(name: str) -> Recipe:
    if name not in recipe_names():
        raise ConvertError(ErrorCode.INVARIANT)
    with (RECIPES_DIR / f"{name}.toml").open("rb") as fh:
        r = Recipe.model_validate(tomllib.load(fh))
    if ".." in r.path.split("/"):
        raise ConvertError(ErrorCode.INVARIANT)
    return r


@dataclass
class Header:
    metadata: dict[str, str]
    tensors: dict[str, dict[str, Any]]  # name -> {"dtype", "shape", "data_offsets"}
    data_start: int


def read_header(path: Path) -> Header:
    """Read and check a safetensors header without loading any tensor.

    Refuses anything that is not a well-formed safetensors file: a pickle or
    zip header, a header that is too large or not JSON, tensors whose byte
    ranges do not fit their shapes, overlap, or run past the end of the file.
    """
    size = path.stat().st_size
    with path.open("rb") as fh:
        head = fh.read(8)
        if len(head) < 8 or head[:1] == b"\x80" or head[:2] == b"PK":
            raise ConvertError(ErrorCode.MODEL_OUTPUT)
        (n,) = struct.unpack("<Q", head)
        if n < 2 or n > MAX_HEADER or 8 + n > size:
            raise ConvertError(ErrorCode.MODEL_OUTPUT)
        raw = fh.read(n)
    if raw[:1] != b"{":
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ConvertError(ErrorCode.MODEL_OUTPUT) from None
    if not isinstance(doc, dict):
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    meta = doc.pop("__metadata__", {}) or {}
    if not isinstance(meta, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in meta.items()
    ):
        raise ConvertError(ErrorCode.MODEL_OUTPUT)
    data_len = size - 8 - n
    spans: list[tuple[int, int]] = []
    for t in doc.values():
        try:
            width = _DTYPES[t["dtype"]]
            shape = [int(d) for d in t["shape"]]
            a, b = (int(x) for x in t["data_offsets"])
        except (KeyError, TypeError, ValueError):
            raise ConvertError(ErrorCode.MODEL_OUTPUT) from None
        count = 1
        for d in shape:
            if d < 0:
                raise ConvertError(ErrorCode.MODEL_OUTPUT)
            count *= d
        if not (0 <= a <= b <= data_len) or b - a != count * width:
            raise ConvertError(ErrorCode.MODEL_OUTPUT)
        spans.append((a, b))
    spans.sort()
    for (_, b0), (a1, _) in zip(spans, spans[1:], strict=False):
        if a1 < b0:
            raise ConvertError(ErrorCode.MODEL_OUTPUT)
    return Header(meta, doc, 8 + n)
