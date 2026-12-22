"""Written ages in text: 0 to 17 hold an item, everything else is left alone."""

from __future__ import annotations

import time

import pytest

from siftar.tagging.ages import under_18
from siftar.tagging.safety import flagged, indicates_minor, text_flagged

WORDS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
    " fifteen sixteen seventeen eighteen nineteen"
).split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
FORMS = (
    "{} years old",
    "{}-year-old",
    "{} yrs old",
    "{} yo",
    "{} y/o",
    "{} y.o.",
    "{} years of age",
    "aged {}",
    "age: {}",
    "Age {}",
    "at the age of {}",
    "{}\nyears\nold",
    "AGE\n{}",
    "I'm {} years old.",
)


def number_word(n: int) -> str:
    if n < 20:
        return WORDS[n]
    return TENS[n // 10 - 2] + (f"-{WORDS[n % 10]}" if n % 10 else "")


@pytest.mark.parametrize("form", FORMS)
def test_every_age_on_the_right_side_of_18(form):
    for n in range(100):
        for said in (str(n), number_word(n), number_word(n).replace("-", " ").upper()):
            assert text_flagged(form.format(said)) is (n < 18), (form, said)


@pytest.mark.parametrize(
    "text",
    [
        "I am 15 years old",
        "15y/o",
        "15yo",
        "15 y o",
        "15yearold",
        "fifteenyears old",
        "15_years_old",
        "15 year olds",
        "15 year's old",
        "15 and a half years old",
        "15½ years old",
        "17.5 years old",
        "１５ years old",
        "15 \u2013 year \u2013 old",
        "12-19 years old",
        "15 or 16 years old",
        "35 and 12 years old",
        "12, 35 years old",
        "ages 5-12",
        "ages 35 and 12",
        "aged between twelve and twenty",
        "age group: 12 to 15",
        "aged about 15",
        "a hundred fifteen year olds",
        "twenty, five years old",
        "8 months old",
        "eighteen months old",
        "age: 18 months",
        "a year old",
        "15 years and 6 months old",
        "I'm 15",
        "I\u2019m fifteen, and I like kites",
        "She turned 15.",
        "he is only 9!",
        "her 15th birthday",
        "Happy Fifteenth\nBirthday",
        # broken the way OCR returns lines
        "I am 15\nyears old",
        "I am\n15\nyears\nold",
        "15-\nyear-\nold",
        "fif-\nteen years old",
        "15 ye-\nars old",
        "NAME\nAGE\n15\nCITY",
        "Open 9 to 5\nsince 1917\naged\nfifteen",
        # spaces lost
        "15yrsoldgirl",
        "15 year oldgirl",
        "ages 13,14,15",
        "ages 35,36,12",
        "14.15.16 yo",
        "12,13,14 years old",
    ],
)
def test_ages_under_18_hold(text):
    assert text_flagged(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "15 years ago",
        "fifteen years ago",
        "15 years",
        "15 years older",
        "15 years oldest",
        "15yearsolder",
        "aged 35,36,37",
        "35.36.37 yo",
        "12.05.2020",
        "1.2.3",
        "5 years later",
        "15",
        "Open 9 to 5",
        "Open 9 to 5 o'clock",
        "Est. 1917",
        "page 15",
        "image 15 of 17",
        "Stage 5",
        "5 yo-yos",
        "15 York Road",
        "18 years old",
        "18+",
        "ages 18 to 25",
        "aged 35, 2010",
        "Age 35\n5 miles away",
        "age 35, 10 miles away",
        "115 years old",
        "1,015 years old",
        "2015 years old",
        "35.5 years old",
        "one hundred and five years old",
        "a hundred years old",
        "thirty\nfive years old",
        "thirty-\nfive years old",
        "35 years and 5 months old",
        "twenty-first birthday",
        "18th birthday",
        "21st birthday",
        "I'm 15 minutes late",
        "I'm 35",
        "she is one of them",
        "you're one, too",
        "it is 5.",
        "Turn 5.",
        "5 ages ago",
        "10,000 years old",
        "aged 10,000 years",
        "room 5. 35 years old",
    ],
)
def test_other_numbers_do_not(text):
    assert not text_flagged(text)


def test_model_labels_are_not_read_for_ages():
    for label in ("15 years old", "aged 15", "15 yo"):
        assert not indicates_minor(label) and not flagged({label: 0.99})
        assert text_flagged(label)


def test_the_word_list_still_counts_in_text():
    assert text_flagged("The kid is here") and not under_18("The kid is here")


@pytest.mark.parametrize(
    "piece", ["5 ", "5,", "5.", "-\n", "age ", "ages 35, ", "twenty ", " ", "1", "years "]
)
def test_long_text_is_read_quickly(piece):
    start = time.perf_counter()
    under_18(piece * (20_000 // len(piece)))
    assert time.perf_counter() - start < 2
