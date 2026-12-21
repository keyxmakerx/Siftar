"""Read a model's labels file into (names in output order, name -> category)."""

from __future__ import annotations

import ast
import csv
import functools
import io
import json
import re
from pathlib import Path

from ..failures import ErrorCode
from ..models.manifest import LabelsSpec, Manifest
from ..models.store import ModelError, ModelStore

MAX_LABELS = 200_000
MAX_LABEL_LEN = 200


def load_labels(path: Path, spec: LabelsSpec | None) -> tuple[list[str], dict[str, str]]:
    spec = spec or LabelsSpec()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ModelError(ErrorCode.MODEL_OUTPUT) from None
    names: list[str] = []
    cats: dict[str, str] = {}

    def add(name: object, cat: object | None) -> None:
        n = str(name).strip()
        if not n or len(n) > MAX_LABEL_LEN:
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        names.append(n)
        if cat is not None and str(cat) != "":
            raw = str(cat)
            cats.setdefault(n, spec.category_names.get(raw, raw))

    suffix = path.suffix.lower()
    try:
        if suffix == ".txt":
            for line in text.splitlines():
                if line.strip():
                    add(line, None)
        elif suffix == ".csv":
            for row in csv.DictReader(io.StringIO(text)):
                add(row[spec.name], row.get(spec.category) if spec.category else None)
        elif suffix == ".json":
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("id2label"), dict):
                # A Hugging Face config.json: {"id2label": {"0": "name", ...}}.
                table = data["id2label"]
                if sorted(int(k) for k in table) != list(range(len(table))):
                    raise ModelError(ErrorCode.MODEL_OUTPUT)
                data = [table[str(i)] for i in range(len(table))]
            if not isinstance(data, list):
                raise ModelError(ErrorCode.MODEL_OUTPUT)
            for item in data:
                if isinstance(item, dict):
                    add(item[spec.name], item.get(spec.category) if spec.category else None)
                else:
                    add(item, None)
        else:
            raise ModelError(ErrorCode.MODEL_OUTPUT)
    except (KeyError, ValueError, csv.Error):
        raise ModelError(ErrorCode.MODEL_OUTPUT) from None
    if not names or len(names) > MAX_LABELS:
        raise ModelError(ErrorCode.MODEL_OUTPUT)
    return names, cats


# -- class names kept in an ONNX file's metadata (detectors) ------------------
# The metadata is written by whoever exported the model, so it is read as
# untrusted text: a literal only (never evaluated), a capped size, plain
# characters, no ":" (pseudo-label suffixes are Siftar's, see detect.py), no
# duplicates. The names then go through the minor-safety check like any labels.

MAX_META_BYTES = 256 * 1024
MAX_CLASSES = 1000
MAX_CLASS_LEN = 64
_CLASS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()+'&-]{0,63}$")


def parse_class_names(raw: str) -> list[str]:
    """``"{0: 'a', 1: 'b'}"`` (YOLO exports) or a JSON list -> names in class order."""
    if not raw or len(raw) > MAX_META_BYTES:
        raise ModelError(ErrorCode.MODEL_OUTPUT)
    try:
        data = json.loads(raw)
    except RecursionError:
        raise ModelError(ErrorCode.MODEL_OUTPUT) from None
    except ValueError:
        try:
            data = ast.literal_eval(raw)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            raise ModelError(ErrorCode.MODEL_OUTPUT) from None
    if isinstance(data, dict):
        try:
            keys = sorted(int(k) for k in data)
        except (TypeError, ValueError):
            raise ModelError(ErrorCode.MODEL_OUTPUT) from None
        if keys != list(range(len(data))):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        by_int = {int(k): v for k, v in data.items()}
        data = [by_int[i] for i in range(len(data))]
    if not isinstance(data, list) or not 1 <= len(data) <= MAX_CLASSES:
        raise ModelError(ErrorCode.MODEL_OUTPUT)
    names: list[str] = []
    for item in data:
        if not isinstance(item, str) or len(item) > MAX_CLASS_LEN or not _CLASS.fullmatch(item):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        names.append(item)
    if len(set(names)) != len(names):
        raise ModelError(ErrorCode.MODEL_OUTPUT)
    return names


@functools.lru_cache(maxsize=16)
def _meta_names(path: str, size: int, mtime_ns: int, key: str) -> tuple[str, ...]:
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.log_severity_level = 3
    try:
        sess = ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])
        raw = sess.get_modelmeta().custom_metadata_map.get(key, "")
    except Exception:  # noqa: BLE001 - a broken file is a broken install
        raise ModelError(ErrorCode.MODEL_OUTPUT) from None
    return tuple(parse_class_names(raw))


def metadata_names(model_path: Path, key: str) -> list[str]:
    try:
        st = model_path.stat()
    except OSError:
        raise ModelError(ErrorCode.MODEL_OUTPUT) from None
    return list(_meta_names(str(model_path), st.st_size, st.st_mtime_ns, key))


def model_labels(store: ModelStore, m: Manifest) -> tuple[list[str], dict[str, str]]:
    """A model's output labels (in output order) and their categories.

    For a detector these are its pseudo-labels (detect.pseudo_labels), which
    is what it scores and what the tag mapping names.
    """
    from ..models.manifest import Task

    lf = m.labels_file()
    if lf is not None:
        names, cats = load_labels(store.final_dir(m) / lf.path, m.labels)
    elif m.labels is not None and m.labels.metadata_key is not None:
        names, cats = metadata_names(store.model_path(m), m.labels.metadata_key), {}
    else:
        raise ModelError(ErrorCode.MODEL_OUTPUT)
    if m.task is Task.DETECT:
        from .detect import pseudo_labels

        if any(":" in n for n in names):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        return pseudo_labels(names), {}
    return names, cats
