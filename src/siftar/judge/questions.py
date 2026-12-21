"""What a judge is asked: the operator's own tags, read from the mapping.

One question per tag path that a ``[[labels]]`` rule names, plus any tag in
the mapping's ``[questions]`` table, which also gives a plainer wording, and
in ``[judge_alone]``.
Tags made from whole label categories are not asked: there can be thousands.

A question is known in the database only by its ``label``: a keyed hash of
the tag path and the wording, with the key that never leaves the database.
Change the wording and it is a new question.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..tagging.layer import Layer
from ..tagging.plan import judge_may_add
from ..tagging.safety import indicates_minor
from ..tagging.vocab import Mapping


@dataclass(frozen=True)
class Question:
    label: str
    tag: str = field(repr=False)
    text: str = field(repr=False)


def _label(key: bytes, tag: str, text: str) -> str:
    # The leading "q" keeps a label from ever starting like a word.
    body = f"judge\0{tag}\0{text}".encode()
    return "q" + hmac.new(key, body, hashlib.sha256).hexdigest()[:20]


def _wording(tag: str) -> str:
    return ": ".join(tag.split("/"))


def build(mapping: Mapping, key: bytes) -> list[Question]:
    """Every question, in a fixed order. A tag or wording that names a minor
    is left out, as is a tag whose family is switched off."""
    tags = {r.tag for r in mapping.labels if not indicates_minor(r.label)}
    out = []
    for tag in sorted(tags | set(mapping.questions) | set(mapping.judge_alone)):
        text = " ".join(mapping.questions.get(tag, _wording(tag)).split())
        if not mapping.family(tag.split("/", 1)[0]).enabled:
            continue
        if indicates_minor(tag) or indicates_minor(text):
            continue
        out.append(Question(_label(key, tag, text), tag, text))
    return out


def can_change_a_tag(mapping: Mapping, layer: Layer, asked: Iterable[Question]) -> bool:
    """False if every tag is settled without a second opinion: any one model is
    enough for each, and a judge may add none alone. Merges and agreement saved
    from the web page count."""
    for q in asked:
        path = layer.tag(q.tag)
        if judge_may_add(mapping, path, q.tag):
            return True
        if layer.sources_needed(path, path.split("/", 1)[0], mapping) > 1:
            return True
    return False


def set_id(labels: Iterable[str]) -> str:
    """A name for a set of questions, whatever their order."""
    return hashlib.sha256("\n".join(sorted(set(labels))).encode()).hexdigest()[:16]
