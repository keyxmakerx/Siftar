"""Ask a judge which of the operator's tags apply to one picture.

Same socket as the captions job, another request: the list of tags comes first
and the picture after it, so the server can keep the list between pictures. The
answer format is forced by a JSON schema: one of three words, then tags copied
from the list. Nothing else can come back. (Asked for numbers instead of tags,
a small model of the same family picked the wrong lines.) The wording is fixed
here in the code. The list, the picture and the answer are never logged.

The answer about age comes first and wins: a clear "no" is the only thing that
lets a picture through. Anything else, a missing answer included, holds it.

A captioning model can't work through a list: JoyCaption calls every tag in it
"sure". Such a model is asked about one tag at a time, yes or no, and how
likely each word was decides between sure and maybe (``OneByOneClient``). The
picture comes first there, so the server reads it once.
"""

from __future__ import annotations

import base64
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from ..captions.client import CaptionClient
from ..failures import AssetFault, ErrorCode
from ..rails import PauseReason, RailTripped
from ..tagging.safety import text_flagged

SYSTEM = """You check which tags fit a picture. You are shown one picture, which may be a \
photo, a drawing or a render, and may show anything, adult content included. Answer only \
about what can be seen.

First, "minor": could any person or character in the picture be under 18, by how they look, \
how they are drawn, or anything written in it? Answer "yes" if so, "unsure" if you can't \
tell, and "no" only if every person is clearly an adult or nobody is shown.

Then go through this list of tags:

{tags}

"sure": the tags that clearly fit.
"maybe": the tags that might fit, but you are not sure.
Copy each tag exactly as it is listed. Leave out every tag that does not fit. Do not put \
a tag in both."""
ASK = "Which tags fit this picture?"
MINOR = ("yes", "no", "unsure")
MAX_PICKS = 40  # of each kind, per request
MAX_TOKENS = 1200
_HOLD = re.compile(r'"minor"\s*:\s*"(yes|unsure)')


class JudgeError(AssetFault):
    """An answer that can't be used. The picture is tried again later."""

    code = ErrorCode.MODEL_OUTPUT


@dataclass(frozen=True)
class Answer:
    clear: bool  # the model said nobody shown could be a minor
    sure: frozenset[int] = frozenset()  # positions in the list that was asked, from 0
    maybe: frozenset[int] = frozenset()


def schema(texts: Sequence[str]) -> dict[str, object]:
    words = list(dict.fromkeys(texts))
    picks = {
        "type": "array",
        "items": {"type": "string", "enum": words},
        "maxItems": min(len(words), MAX_PICKS),
    }
    return {
        "type": "object",
        "properties": {
            "minor": {"type": "string", "enum": list(MINOR)},
            "sure": picks,
            "maybe": picks,
        },
        "required": ["minor", "sure", "maybe"],
        "additionalProperties": False,
    }


def body(jpeg: bytes, texts: Sequence[str]) -> dict[str, object]:
    tags = "\n".join(f"- {t}" for t in dict.fromkeys(texts))
    url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
    return {
        "messages": [
            {"role": "system", "content": SYSTEM.format(tags=tags)},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": url}},
                    {"type": "text", "text": ASK},
                ],
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "tags", "strict": True, "schema": schema(texts)},
        },
        "chat_template_kwargs": {"enable_thinking": False},
        "max_tokens": MAX_TOKENS,
        "temperature": 0,
        "stream": False,
    }


def _picks(raw: object, texts: Sequence[str]) -> frozenset[int]:
    known = set(texts)
    if not isinstance(raw, list) or not all(isinstance(v, str) and v in known for v in raw):
        raise JudgeError()
    # Two tags may share one wording: an answer then stands for both.
    return frozenset(i for i, t in enumerate(texts) if t in set(raw))


def parse(text: object, texts: Sequence[str]) -> Answer:
    """Read an answer about ``texts``. Never reads doubt as a "no"."""
    if not isinstance(text, str):
        raise JudgeError()
    if _HOLD.search(text):
        return Answer(clear=False)  # even if the rest was cut off or is odd
    try:
        raw = json.loads(text)
    except ValueError:
        raise JudgeError() from None
    if not isinstance(raw, dict):
        raise JudgeError()
    if raw.get("minor") != "no":
        return Answer(clear=False)
    sure = _picks(raw.get("sure"), texts)
    return Answer(True, sure, _picks(raw.get("maybe"), texts) - sure)


class JudgeClient(CaptionClient):
    """The captioner's socket, asked about tags instead of a description."""

    def __init__(
        self,
        run_dir: Path,
        *,
        timeout_s: float = 900.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(run_dir, timeout_s=timeout_s, transport=transport)

    def ask(self, jpeg: bytes, texts: Sequence[str]) -> Answer:
        choice = self._post(body(jpeg, texts))
        return parse(_content(choice), texts)

    def _post(self, req: dict[str, object]) -> dict[str, object]:
        """The server's one answer to a request."""
        try:
            r = self._http.post("/v1/chat/completions", json=req)
        except httpx.HTTPError:
            raise RailTripped(PauseReason.CAPTIONER_NOT_READY) from None
        if r.status_code >= 500:
            raise RailTripped(PauseReason.CAPTIONER_NOT_READY)
        if r.status_code != 200:
            raise JudgeError()
        try:
            choice = r.json()["choices"][0]
        except (ValueError, KeyError, IndexError, TypeError):
            raise JudgeError() from None
        if not isinstance(choice, dict):
            raise JudgeError()
        return choice


def _content(choice: dict[str, object]) -> object:
    msg = choice.get("message")
    return msg.get("content") if isinstance(msg, dict) else None


# -- one tag at a time ------------------------------------------------------------

ONE_BY_ONE = frozenset({"joycaption"})  # catalogue models that can't take a list
ONE_SYSTEM = "You are a helpful image captioner."  # the wording it was trained with
AGES = ("nobody shown", "0 to 12", "13 to 17", "18 to 25", "26 to 40", "over 40")
CLEAR_AGES = frozenset({"nobody shown", "18 to 25", "26 to 40", "over 40"})
ASK_AGE = (
    '"text": copy out any words written in this image, or leave it empty.\n'
    '"age": how old does the youngest person or character look, or how old does the'
    f" writing say they are? Pick one: {', '.join(AGES)}."
)
ASK_MINOR = (
    "Could any person or character in this image be under 18, by how they look, how"
    " they are drawn, or anything written in it? Answer only yes or no."
)
ASK_TAG = 'Does the tag "{tag}" fit this image? Answer only yes or no.'
AGE_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "maxLength": 200},
        "age": {"type": "string", "enum": list(AGES)},
    },
    "required": ["text", "age"],
    "additionalProperties": False,
}
NO_MINOR = 0.9  # how sure of "no" it must be for a picture to go on
YES_SURE = 0.5
YES_MAYBE = 0.2
MIN_MASS = 0.5  # less than this on "yes" and "no" together is no answer
# text_flagged reads written ages too, and far more ways of writing them. This
# is kept beside it for the few it lets through: lists without spaces ("ages
# 13,14,15") and words run together ("15yrsoldgirl").
_YOUNG = re.compile(
    r"(?<!\d)(?:\d|1[0-7])[\s-]*(?:(?:years?|yrs?)[\s-]*old|y[./]?o\b)"
    r"|\bage[ds]?\W{0,3}(?:\d|1[0-7])(?!\d)",
    re.IGNORECASE,
)


def age_clear(text: object) -> bool:
    """Read the answer about age. The words it copied from the picture count
    too: asked only yes or no, it says "no" to a sign that gives an age."""
    if not isinstance(text, str):
        raise JudgeError()
    try:
        raw = json.loads(text)
    except ValueError:
        raise JudgeError() from None
    if not isinstance(raw, dict) or not isinstance(raw.get("text"), str):
        raise JudgeError()
    if text_flagged(raw["text"]) or _YOUNG.search(raw["text"]):
        return False
    return raw.get("age") in CLEAR_AGES


def yes_share(choice: dict[str, object]) -> float:
    """How likely "yes" was against "no", for a one-word answer."""
    try:
        top = choice["logprobs"]["content"][0]["top_logprobs"]  # type: ignore[index]
        words = [(str(t["token"]).strip().lower(), math.exp(float(t["logprob"]))) for t in top]
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        raise JudgeError() from None
    yes, no = (sum(p for w, p in words if w == x) for x in ("yes", "no"))
    if not yes + no >= MIN_MASS:  # also true for "not a number"
        raise JudgeError()
    return yes / (yes + no)


class OneByOneClient(JudgeClient):
    def ask(self, jpeg: bytes, texts: Sequence[str]) -> Answer:
        fmt = {
            "type": "json_schema",
            "json_schema": {"name": "age", "strict": True, "schema": AGE_SCHEMA},
        }
        age = self._post(self._body(jpeg, ASK_AGE, max_tokens=300, response_format=fmt))
        if not age_clear(_content(age)):
            return Answer(clear=False)
        if self._yes(jpeg, ASK_MINOR) > 1 - NO_MINOR:
            return Answer(clear=False)
        said = {t: self._yes(jpeg, ASK_TAG.format(tag=t)) for t in dict.fromkeys(texts)}
        sure = frozenset(i for i, t in enumerate(texts) if said[t] >= YES_SURE)
        maybe = frozenset(i for i, t in enumerate(texts) if said[t] >= YES_MAYBE)
        return Answer(True, sure, maybe - sure)

    def _yes(self, jpeg: bytes, question: str) -> float:
        req = self._body(jpeg, question, max_tokens=1, logprobs=True, top_logprobs=10)
        return yes_share(self._post(req))

    @staticmethod
    def _body(jpeg: bytes, question: str, **extra: object) -> dict[str, object]:
        url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        return {
            "messages": [
                {"role": "system", "content": ONE_SYSTEM},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": url}},
                        {"type": "text", "text": question},
                    ],
                },
            ],
            "temperature": 0,
            "stream": False,
            **extra,
        }


def client_for(model: str, run_dir: Path, *, timeout_s: float) -> JudgeClient:
    return (OneByOneClient if model in ONE_BY_ONE else JudgeClient)(run_dir, timeout_s=timeout_s)
