"""Written ages under 18, for the minor-safety filter's text check.

Text read from an item can give an age without using any word on the filter's
list: "15 years old". ``under_18`` finds ages 0 to 17 in digits or number
words, also when the text is broken over lines the way OCR returns it. It is
part of the fixed filter (see ``safety``): there is no setting for it, and
when a reading is unclear ("a 12 year old whisky") it says yes.
"""

from __future__ import annotations

import re
import unicodedata

_UNITS = "one two three four five six seven eight nine".split()
_TEENS = "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_NTHS = (
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth"
    " thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth"
).split()
_VALUE = {
    "zero": 0,
    **{w: n for n, w in enumerate(_UNITS + _TEENS, 1)},
    **{w: n * 10 for n, w in enumerate(_TENS, 2)},
}
_NTH = {w: n for n, w in enumerate(_NTHS, 1)}


def _any(words: list[str]) -> str:
    return "(?:" + "|".join(sorted(words, key=len, reverse=True)) + ")"


# -- number words to digits ----------------------------------------------------
# A whole number is read at once, so "thirty-five" never leaves a "five" behind.
# After a hundred only "and" joins on: "a hundred fifteen year olds" may be a
# hundred people aged 15.
_SMALL = rf"{_any(_TENS)}[\s-]*{_any(_UNITS + _NTHS[:9])}|{_any([*_VALUE, *_NTH])}"
_BIG = (
    rf"(?:\b(?:an?|{_any(_UNITS + _TEENS)})\s+)?\b(?:hundred|thousand|million)"
    rf"(?:\s+and\s+(?:{_SMALL}))?"
)
_NUMBER = re.compile(
    # Lost spaces are common in OCR, so a unit may follow straight on.
    rf"(?P<big>{_BIG})\b|\b(?P<small>{_SMALL})(?=\b|years?|yrs?|y\W?o\b)"
)
_PART = re.compile(_any([*_VALUE, *_NTH]))


def _digits(m: re.Match[str]) -> str:
    if m["big"]:
        return "100"
    parts = _PART.findall(m["small"])
    n = sum(_VALUE.get(p, _NTH.get(p, 0)) for p in parts)
    if parts[-1] in _NTH:
        return f"{n}th"
    # "01" keeps the word apart from the digit: "she's one of" says no age.
    return "01" if m["small"] == "one" else str(n)


# -- the patterns ----------------------------------------------------------------

_AGE = r"(?<!\d)(?<!\d\.)(?:1[0-7]|0?\d)(?:[.,]\d{1,2})?(?![.,]?\d)"
_ANY_AGE = r"\d{1,3}(?![.,]?\d)"
_YEARS = r"(?:years?|yrs?|y)(?:\W?s\b)?"
_SHORTER = r"(?:months?|mos?|weeks?|wks?|days?)"
_HALF = r"(?:\W*(?:and\s+a\s+half|and\s+a\s+quarter))?"
# Not "older". What follows may have lost its space: 15yrsoldgirl.
_OLD = r"\W*(?:old(?!er|est)|of\s+age\b)"
_JOIN = r"(?:\s*[,&/\u2010-\u2015-]\s*(?:(?:and|or)\s+)?|\s+(?:and|or|to)\s+)"
_ABOUT = (
    r"(?:(?:of|is|was|are|in|years?|group|range|limit|between|from|about|around|approximately"
    r"|approx|roughly|nearly|almost|only|just|under|over)\b\W*){0,3}"
)
_BE = (
    r"\b(?:i\W?a?m|i\s+was|(?:he|she|who)(?:\W?s|\s+(?:is|was))|you(?:\W?re|\s+(?:are|were))"
    r"|turn(?:s|ed|ing))\s+(?:(?:only|just|about|almost|nearly|now)\s+)?"
)

_UNDER_18 = re.compile(
    "|".join(
        (
            # 15 years old, 15-year-old, 15 yrs of age, 12 to 19 year olds
            rf"{_AGE}{_HALF}(?:{_JOIN}{_ANY_AGE})?\W*{_YEARS}{_OLD}",
            # 15 yo, 15y/o, 15 y.o. (not 15 yo-yos)
            rf"{_AGE}{_HALF}\W*y\W{{0,3}}o(?:lds?|s|[fm])?\b(?!\W?yo)",
            # a year old, 18 months old: any number of months is a small child
            rf"(?:\ban?\s+(?:{_YEARS}|{_SHORTER})|\d\W*{_SHORTER}){_OLD}",
            # aged 15, age: 15, ages 5 to 12, age 18 months
            rf"\bage[ds]?(?![a-z])\W*{_ABOUT}(?:{_AGE}|\d{{1,3}}\W*{_SHORTER}\b)",
            # ages 35 and 12
            rf"\bage[ds]\W+(?:{_ANY_AGE}{_JOIN}){{1,6}}{_AGE}",
            # I'm 15. She turned fifteen!
            rf"{_BE}(?!01){_AGE}(?=\s*(?:$|[\n.,!?;)]|(?:and|but|now|today)\b))",
            # her 15th birthday
            r"(?<!\d)(?:1[0-7]|\d)(?:st|nd|rd|th)\W*(?:birthday|b\W?day)\b",
        )
    )
)
# "35 years and 5 months old" is one age, not a child of 5 months.
_AND_MONTHS = re.compile(rf"(\d\W*{_YEARS})[\s-]*(?:and[\s-]+)?\d+\W*{_SHORTER}(?=\W*(?:old|of)\b)")
_BROKEN_WORD = re.compile(r"-[ ]*\n\s*")
# "13,14,15" and "14.15.16" are lists, not decimals (a date's year is longer).
_LIST = re.compile(
    r"(?<![\d.,])\d{1,2}(?:,\d{1,2}){2,}(?![.,]?\d)|(?<![\d.,])\d{1,2}(?:\.\d{1,2}){2,}(?![.,]?\d)"
)
_FRACTION = re.compile("[\u00bc-\u00be]")


def _found(text: str) -> bool:
    s = _LIST.sub(lambda m: re.sub(r"[.,]", ", ", m[0]), _NUMBER.sub(_digits, text))
    return _UNDER_18.search(_AND_MONTHS.sub(r"\1", s)) is not None


def under_18(text: str) -> bool:
    """True if ``text`` gives an age from 0 to 17 anywhere."""
    s = unicodedata.normalize("NFKC", _FRACTION.sub(" and a half", text))
    s = s.lower().replace("_", " ")
    # Read twice: as it stands, and with words cut at a line's end joined up.
    return _found(s) or _found(_BROKEN_WORD.sub("", s))
