"""Was someone under 18 when an item was taken? A yes or no is all that leaves
this module: birthdays are read from Immich's answer and dropped again."""

from __future__ import annotations

import datetime as _dt
from collections.abc import Iterable


def _day(value: str) -> _dt.date | None:
    try:
        return _dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def _turns_18(born: _dt.date) -> _dt.date:
    try:
        return born.replace(year=born.year + 18)
    except ValueError:  # 29 February, or past the last year there is
        return _dt.date(min(born.year + 18, _dt.MAXYEAR), 3, 1)


def under_18(
    birthdays: Iterable[str | None],
    taken: Iterable[str | None],
    *,
    today: _dt.date | None = None,
) -> bool:
    """``taken``: Immich's times for the item, the earliest counts. Someone who is
    under 18 today counts whatever the date says. That covers an item with no
    date taken: Immich fills in the file's own date and doesn't tell which it
    is. What this can't see is a later scan of an adult's childhood photo.

    Errs towards yes: the 18th birthday itself still counts (time zones can
    shift a day), and so does a date that can't be read.
    """
    times = [t for t in taken if t]
    days = [_day(t) for t in times]
    for b in birthdays:
        if not b:
            continue
        born = _day(b)
        if born is None or None in days:
            return True
        until = _turns_18(born)
        if any(d is not None and d <= until for d in days):
            return True
        if (today or _dt.date.today()) <= until:
            return True
    return False
