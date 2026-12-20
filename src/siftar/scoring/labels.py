"""Read a model's labels file into (names in output order, name -> category)."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from ..failures import ErrorCode
from ..models.manifest import LabelsSpec
from ..models.store import ModelError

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
