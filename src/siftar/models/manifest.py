"""Model manifests: what a model is, where it comes from, and its fingerprints.

A manifest is a small TOML file. It pins a Hugging Face repository to one
commit and lists every file with its SHA-256. Only ONNX and GGUF weights are
accepted, never pickle-based formats, because loading a pickle can run code.

Example::

    name = "example-tagger"
    version = "1.0.0"
    task = "tag"
    format = "onnx"
    license = "apache-2.0"
    output = "multilabel"
    styles = ["photo"]  # optional: picture styles it is for (photo, drawing, 3d, text)

    [source]
    repo = "example-org/example-tagger"
    revision = "0123456789abcdef0123456789abcdef01234567"
    track = "main"      # optional: look for newer commits on this branch

    [[files]]
    path = "model.onnx"
    role = "model"
    sha256 = "..."      # filled in by `siftar models lock`
    bytes = 12345

    [[files]]
    path = "labels.csv"
    role = "labels"

    [input]             # how pictures are prepared (image taggers)
    size = 448
    layout = "nhwc"
    channels = "bgr"
    activation = "none"

    [labels]            # how the labels file is read
    name = "name"
    category = "category"
    category_names = { "0" = "general", "4" = "character" }
"""

from __future__ import annotations

import enum
import tomllib
from pathlib import Path, PurePosixPath
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ModelName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
Version = Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,31}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
# A branch to follow for updates. No "..", no leading slash or dot.
Branch = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}(/[A-Za-z0-9_-]{1,32}){0,2}$")
]
HfRepo = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$"),
]


class Task(enum.StrEnum):
    ROUTE = "route"
    TAG = "tag"
    DETECT = "detect"
    OCR = "ocr"
    CAPTION = "caption"
    SPEECH = "speech"
    SOUND = "sound"  # labels scored from a video's sound (scoring/sound.py)


class Style(enum.StrEnum):
    """What kind of picture an asset is (see routing/). A model lists the styles it is for."""

    PHOTO = "photo"
    DRAWING = "drawing"
    RENDER = "3d"
    TEXT = "text"


class Format(enum.StrEnum):
    ONNX = "onnx"
    GGUF = "gguf"
    GGML = "ggml"  # whisper.cpp speech models only (see Manifest._check_files)


class Output(enum.StrEnum):
    MULTILABEL = "multilabel"  # one score per label
    DETECTIONS = "detections"  # boxes with a class and a score
    TEXT = "text"  # OCR, captions, speech
    EMBEDDING = "embedding"


class FileRole(enum.StrEnum):
    MODEL = "model"
    WEIGHTS = "weights"  # external data for a large ONNX model
    PROJECTOR = "projector"  # GGUF vision projector (mmproj)
    LABELS = "labels"
    CONFIG = "config"
    DETECTOR = "detector"  # OCR: the text detector (the recogniser is the model file)


# Extensions allowed per role. Anything else, and every pickle-capable format,
# is refused when the manifest is read, before any download.
_ALLOWED_EXT: dict[FileRole, frozenset[str]] = {
    FileRole.MODEL: frozenset({".onnx", ".gguf"}),
    FileRole.WEIGHTS: frozenset({".data", ".onnx_data"}),
    FileRole.PROJECTOR: frozenset({".gguf"}),
    FileRole.LABELS: frozenset({".csv", ".json", ".txt"}),
    FileRole.CONFIG: frozenset({".json"}),
    FileRole.DETECTOR: frozenset({".onnx"}),
}
FORBIDDEN_EXT = frozenset(
    {".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt", ".joblib", ".npy", ".npz", ".h5", ".pb"}
)


# whisper.cpp's ggml weights use ".bin". That extension stays forbidden for
# every other role, format and task: a .bin file is accepted only as the model
# file of a format "ggml", task "speech" manifest, and its first bytes must be
# the ggml magic number (models/store.py).
GGML_EXT = ".bin"


class ManifestError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Source(_Strict):
    """Where a model's files come from.

    ``hf``: downloaded by the fetcher from this repository at this commit.
    ``converted``: made on this machine by the converter (docs/models.md) from
    one safetensors file of this repository at this commit, whose SHA-256 is
    ``sha256``. Nothing is downloaded for it and it is never followed for
    updates; ``siftar models import`` brings its files into the store.
    """

    kind: str = Field("hf", pattern=r"^(hf|converted)$")
    repo: HfRepo
    revision: Commit
    # Follow this branch for new versions (see models/update.py). None: pinned for good.
    track: Branch | None = None
    path: (
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,199}$")] | None
    ) = None
    sha256: Sha256 | None = None

    @model_validator(mode="after")
    def _check_kind(self) -> Source:
        if self.kind == "converted":
            if self.track is not None:
                raise ManifestError("a converted model is never followed for updates")
            if self.path is None or self.sha256 is None or ".." in self.path.split("/"):
                raise ManifestError("a converted model names its source file and its SHA-256")
            if not self.path.endswith(".safetensors"):
                raise ManifestError("models are converted from safetensors only")
        elif self.path is not None or self.sha256 is not None:
            raise ManifestError("path and sha256 are for converted models")
        return self

    @property
    def converted(self) -> bool:
        return self.kind == "converted"


class ModelFile(_Strict):
    path: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    role: FileRole
    sha256: Sha256 | None = None
    bytes: int | None = Field(None, ge=1)

    @model_validator(mode="after")
    def _check_path(self) -> ModelFile:
        p = PurePosixPath(self.path)
        if p.is_absolute() or ".." in p.parts or "\\" in self.path or self.path.startswith("."):
            raise ManifestError("file path must be relative and stay inside the repo")
        ext = p.suffix.lower()
        if ext == GGML_EXT and self.role is FileRole.MODEL:
            return self  # only for a ggml speech model; checked in Manifest._check_files
        if ext in FORBIDDEN_EXT:
            raise ManifestError("pickle-capable or unsupported weight format")
        if ext not in _ALLOWED_EXT[self.role]:
            raise ManifestError("file extension does not fit its role")
        return self


class Layout(enum.StrEnum):
    NCHW = "nchw"
    NHWC = "nhwc"


class Resize(enum.StrEnum):
    PAD = "pad"  # keep the aspect ratio, pad to a square
    SQUASH = "squash"  # stretch to the square
    CROP = "crop"  # keep the aspect ratio, cut the centre square
    # Patch-based (NaFlex) models: keep the aspect ratio, cut the picture into
    # a grid of patch x patch squares with at most max_patches of them. The
    # model gets a [1, rows, cols, patch * patch * 3] tensor (scoring/imaging.py).
    NAFLEX = "naflex"


class Activation(enum.StrEnum):
    NONE = "none"  # the model already outputs 0..1
    SIGMOID = "sigmoid"
    SOFTMAX = "softmax"


class InputSpec(_Strict):
    """How to turn a picture into the model's input tensor."""

    size: int = Field(448, ge=16, le=2048)
    layout: Layout = Layout.NHWC
    channels: Annotated[str, StringConstraints(pattern=r"^(rgb|bgr)$")] = "rgb"
    scale: float = Field(1.0, gt=0)  # pixel values 0..255 are multiplied by this
    mean: tuple[float, float, float] = (0.0, 0.0, 0.0)
    std: tuple[float, float, float] = (1.0, 1.0, 1.0)
    resize: Resize = Resize.PAD
    pad: tuple[int, int, int] = (255, 255, 255)
    activation: Activation = Activation.NONE
    # NaFlex only (resize = "naflex"): the patch side in pixels and the most
    # patches a picture may become. size and layout are not used then.
    patch: int | None = Field(None, ge=8, le=32)
    max_patches: int | None = Field(None, ge=64, le=4096)
    # NaFlex only: resize in linear light (as models trained that way expect),
    # rather than on the sRGB values. Off by default.
    linear_resize: bool = False

    @model_validator(mode="after")
    def _std_nonzero(self) -> InputSpec:
        if any(v == 0 for v in self.std):
            raise ManifestError("std must not be zero")
        if self.resize is Resize.NAFLEX:
            if self.patch is None or self.max_patches is None:
                raise ManifestError("naflex input needs patch and max_patches")
        elif self.patch is not None or self.max_patches is not None or self.linear_resize:
            raise ManifestError("patch, max_patches and linear_resize are for naflex input")
        return self


class LabelsSpec(_Strict):
    """How to read the labels file. One label per model output, in order.

    ``csv``: a header row, then one row per label; ``name`` and (optionally)
    ``category`` name the columns. ``category_names`` turns raw category codes
    into names, for example ``{"0" = "general", "4" = "character"}``.
    ``txt``: one label per line. ``json``: a list of names, or of
    ``{"name": ..., "category": ...}`` objects, or a Hugging Face ``config.json``
    with an ``id2label`` table.
    """

    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_]{1,32}$")] = "name"
    category: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_]{1,32}$")] | None = None
    category_names: dict[str, Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,32}$")]] = (
        Field(default_factory=dict)
    )
    # Read the class names from this key of the ONNX file's own metadata
    # instead of a labels file (YOLO exports keep them under "names"). The
    # model file is pinned by sha256, so the names are too.
    metadata_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_]{1,32}$")] | None = None


class Decode(enum.StrEnum):
    YOLOV8 = "yolov8"  # [4 + classes] x anchors: cx, cy, w, h, then one score per class


class DetectSpec(_Strict):
    """How to read a detector's output (task "detect"). See scoring/detect.py.

    Boxes never leave the scorer: they become per-class scores
    (``class``, ``class:count>=2``, ``class:large``) and are dropped.
    """

    decode: Decode = Decode.YOLOV8
    conf_min: float = Field(0.25, gt=0, lt=1)  # boxes below this are ignored
    iou: float = Field(0.45, gt=0, lt=1)  # overlap at which a weaker box is a duplicate
    max_boxes: int = Field(100, ge=1, le=1000)
    large_share: float = Field(0.15, gt=0, le=1)  # share of the picture for ":large"


class AudioSpec(_Strict):
    """How a sound model hears (task "sound"). See scoring/sound.py.

    The model gets a mono float32 waveform (-1..1) at ``rate`` samples a
    second and gives one row of label scores (0..1) per short patch.
    """

    rate: int = Field(16000, ge=8000, le=48000)


class Manifest(_Strict):
    name: ModelName
    version: Version
    task: Task
    format: Format
    output: Output
    license: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9.+-]{1,64}$")]
    source: Source
    files: list[ModelFile] = Field(min_length=1, max_length=32)
    max_total_bytes: int = Field(20 * 1024**3, ge=1)
    min_ram_mb: int | None = Field(None, ge=1)
    input: InputSpec | None = None
    labels: LabelsSpec | None = None
    detect: DetectSpec | None = None
    audio: AudioSpec | None = None
    # The picture styles this model is for. Empty: every style. Routing may
    # skip a model for other styles, except a model whose labels include any on
    # the minor-safety list: that one runs on every picture (scoring/routing.py).
    styles: list[Style] = Field(default_factory=list, max_length=len(Style))

    @model_validator(mode="after")
    def _check_files(self) -> Manifest:
        models = [f for f in self.files if f.role is FileRole.MODEL]
        if len(models) != 1:
            raise ManifestError("a manifest has exactly one model file")
        want = {Format.ONNX: ".onnx", Format.GGUF: ".gguf", Format.GGML: GGML_EXT}[self.format]
        if PurePosixPath(models[0].path).suffix.lower() != want:
            raise ManifestError("model file does not match the declared format")
        if (self.format is Format.GGML) != (self.task is Task.SPEECH):
            raise ManifestError("ggml is for speech models, and speech models are ggml")
        if self.format is Format.GGML and (len(self.files) != 1 or self.output is not Output.TEXT):
            raise ManifestError("a speech model is one ggml file with text output")
        if self.format is Format.ONNX and any(f.role is FileRole.PROJECTOR for f in self.files):
            raise ManifestError("projector files are for GGUF models")
        detectors = [f for f in self.files if f.role is FileRole.DETECTOR]
        if self.task is Task.OCR:
            if self.format is not Format.ONNX or self.output is not Output.TEXT:
                raise ManifestError("an OCR model is ONNX with text output")
            if len(detectors) != 1 or self.labels_file() is None:
                raise ManifestError("an OCR model has one detector and a character list")
        elif detectors:
            raise ManifestError("detector files are for OCR models")
        projectors = [f for f in self.files if f.role is FileRole.PROJECTOR]
        if self.task is Task.CAPTION:
            if self.format is not Format.GGUF or self.output is not Output.TEXT:
                raise ManifestError("a captioning model is GGUF with text output")
            if len(projectors) != 1:
                raise ManifestError("a captioning model has exactly one vision projector")
        has_labels = any(f.role is FileRole.LABELS for f in self.files)
        from_meta = self.labels is not None and self.labels.metadata_key is not None
        if from_meta and (self.format is not Format.ONNX or has_labels):
            raise ManifestError("names from model metadata are for ONNX models with no labels file")
        if self.labels is not None and not has_labels and not from_meta:
            raise ManifestError("a labels spec needs a labels file")
        if self.task is Task.DETECT:
            if self.format is not Format.ONNX or self.output is not Output.DETECTIONS:
                raise ManifestError("a detector is ONNX with detections output")
            if self.input is None or not (has_labels or from_meta):
                raise ManifestError("a detector needs an input spec and class names")
        elif self.detect is not None or self.output is Output.DETECTIONS:
            raise ManifestError("detection settings are for detectors")
        if self.task is Task.SOUND:
            if self.format is not Format.ONNX or self.output is not Output.MULTILABEL:
                raise ManifestError("a sound model is ONNX with multilabel output")
            if self.audio is None or self.input is not None or not has_labels:
                raise ManifestError("a sound model has an audio spec and a labels file, no input")
            if self.styles:
                raise ManifestError("a sound model hears videos; picture styles do not apply")
        elif self.audio is not None:
            raise ManifestError("audio settings are for sound models")
        paths = [f.path for f in self.files]
        if len(paths) != len(set(paths)):
            raise ManifestError("duplicate file paths")
        if len(self.styles) != len(set(self.styles)):
            raise ManifestError("duplicate styles")
        known = sum(f.bytes or 0 for f in self.files)
        if known > self.max_total_bytes:
            raise ManifestError("files exceed max_total_bytes")
        return self

    @property
    def key(self) -> str:
        return f"{self.name}@{self.version}"

    @property
    def locked(self) -> bool:
        return all(f.sha256 is not None and f.bytes is not None for f in self.files)

    def model_file(self) -> ModelFile:
        return next(f for f in self.files if f.role is FileRole.MODEL)

    def labels_file(self) -> ModelFile | None:
        return next((f for f in self.files if f.role is FileRole.LABELS), None)

    def detector_file(self) -> ModelFile | None:
        return next((f for f in self.files if f.role is FileRole.DETECTOR), None)


def load_manifest(path: Path) -> Manifest:
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    return Manifest.model_validate(raw)


def dump_manifest(m: Manifest) -> str:
    """Write a manifest back as TOML (no third-party writer needed)."""

    def q(v: object) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, int):
            return str(v)
        if isinstance(v, float):
            return repr(v)
        if isinstance(v, tuple | list):
            return "[" + ", ".join(q(x) for x in v) + "]"
        if isinstance(v, dict):
            return "{ " + ", ".join(f"{q(k)} = {q(x)}" for k, x in sorted(v.items())) + " }"
        if isinstance(v, enum.Enum):
            v = v.value
        s = str(v)
        if any(c in s for c in '"\\\n\r'):
            raise ManifestError("value cannot be written safely")
        return f'"{s}"'

    out = [
        f"name = {q(m.name)}",
        f"version = {q(m.version)}",
        f"task = {q(m.task.value)}",
        f"format = {q(m.format.value)}",
        f"output = {q(m.output.value)}",
        f"license = {q(m.license)}",
        f"max_total_bytes = {q(m.max_total_bytes)}",
    ]
    if m.min_ram_mb is not None:
        out.append(f"min_ram_mb = {q(m.min_ram_mb)}")
    if m.styles:
        out.append(f"styles = {q([s.value for s in m.styles])}")
    out += [
        "",
        "[source]",
        f"kind = {q(m.source.kind)}",
        f"repo = {q(m.source.repo)}",
        f"revision = {q(m.source.revision)}",
    ]
    if m.source.track is not None:
        out.append(f"track = {q(m.source.track)}")
    if m.source.path is not None:
        out.append(f"path = {q(m.source.path)}")
    if m.source.sha256 is not None:
        out.append(f"sha256 = {q(m.source.sha256)}")
    for f in m.files:
        out += ["", "[[files]]", f"path = {q(f.path)}", f"role = {q(f.role.value)}"]
        if f.sha256:
            out.append(f"sha256 = {q(f.sha256)}")
        if f.bytes:
            out.append(f"bytes = {q(f.bytes)}")
    sections = (("input", m.input), ("labels", m.labels), ("detect", m.detect), ("audio", m.audio))
    for section, spec in sections:
        if spec is None:
            continue
        out += ["", f"[{section}]"]
        for k, v in spec.model_dump().items():
            if k == "linear_resize" and not v:
                continue  # the default; older manifests stay byte for byte the same
            if v is not None and v != {}:
                out.append(f"{k} = {q(v)}")
    return "\n".join(out) + "\n"
