"""Find, add and remove Siftar's marked blocks in a description.

A block is::

    [Siftar: text in picture]
    first line
    second line
    [/Siftar]

It is joined to what comes before it by one blank line. Pure functions: no I/O.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import re
import unicodedata
from dataclasses import dataclass


class Kind(enum.StrEnum):
    OCR = "ocr"
    CAPTION = "caption"
    SPEECH = "speech"


LABELS: dict[Kind, str] = {
    Kind.OCR: "text in picture",
    Kind.CAPTION: "description",
    Kind.SPEECH: "speech",
}
END = "[/Siftar]"
SEP = "\n\n"
# Immich keeps descriptions in a text column; stay well inside any sensible size.
MAX_BODY_CHARS = 4000
MAX_LINE_CHARS = 500
_MARKER = re.compile(r"\[\s*/?\s*siftar\b", re.IGNORECASE)
_SPACE = re.compile(r"[ \t]+")


def begin(kind: Kind) -> str:
    return f"[Siftar: {LABELS[kind]}]"


@dataclass(frozen=True)
class Found:
    kind: Kind
    start: int  # index of "[" of the begin line
    end: int  # index just after the end marker
    body: str


def clean(lines: list[str], *, max_chars: int = MAX_BODY_CHARS, capped: bool = True) -> str:
    """Model output -> a safe block body: printable text, no markers, capped.
    ``capped=False`` keeps all of it, for the safety check and never to write."""
    out: list[str] = []
    total = 0
    for raw in lines:
        s = unicodedata.normalize("NFC", str(raw)).replace("\t", " ")
        s = "".join(c for c in s if c == " " or unicodedata.category(c)[0] != "C")
        s = _MARKER.sub("", s)
        s = _SPACE.sub(" ", s).strip()
        if capped:
            s = s[:MAX_LINE_CHARS]
        if not s:
            continue
        if capped and total + len(s) + 1 > max_chars:
            break
        out.append(s)
        total += len(s) + 1
    return "\n".join(out)


def render(kind: Kind, body: str) -> str:
    return f"{begin(kind)}\n{body}\n{END}"


def find(desc: str, kind: Kind) -> list[Found]:
    """Every block of ``kind`` in ``desc``, whoever wrote it."""
    head = begin(kind) + "\n"
    out: list[Found] = []
    i = 0
    while True:
        s = desc.find(head, i)
        if s < 0:
            return out
        if s > 0 and desc[s - 1] != "\n":
            i = s + 1
            continue
        e = desc.find("\n" + END, s + len(head) - 1)
        if e < 0:
            return out
        stop = e + 1 + len(END)
        if stop < len(desc) and desc[stop] != "\n":
            i = s + 1
            continue
        out.append(Found(kind, s, stop, desc[s + len(head) : e]))
        i = stop


def add(desc: str, kind: Kind, body: str) -> str:
    block = render(kind, body)
    return block if desc == "" else desc + SEP + block


def remove(desc: str, f: Found) -> str:
    """``desc`` without block ``f`` and the blank line ``add`` put before it."""
    start, end = f.start, f.end
    if desc[max(0, start - len(SEP)) : start] == SEP:
        start -= len(SEP)
    elif start == 0 and desc[end : end + len(SEP)] == SEP:
        end += len(SEP)
    return desc[:start] + desc[end:]


def mac(key: bytes, kind: Kind, body: str) -> str:
    """The fingerprint of one block. Never the text itself."""
    msg = kind.value.encode() + b"\x00" + body.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def mac_text(key: bytes, text: str) -> str:
    """The fingerprint of a whole description (to see if it changed)."""
    return hmac.new(key, b"desc\x00" + text.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def length_bucket(body: str) -> str:
    n = len(body)
    if n == 0:
        return "none"
    if n <= 40:
        return "short"
    if n <= 400:
        return "medium"
    return "long"
