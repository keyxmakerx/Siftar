"""The night window: when live caption runs may happen.

``"01:00-06:00"`` is local time and may cross midnight (``"22:00-06:00"``).
Times are worked out in the configured time zone, so a clock change at night
makes that night's window an hour shorter or longer, never skipped or doubled.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Night:
    start: dt.datetime  # aware, UTC
    end: dt.datetime  # aware, UTC

    def contains(self, now: dt.datetime) -> bool:
        return self.start <= now < self.end


def parse(window: str) -> tuple[dt.time, dt.time]:
    a, b = window.split("-")
    return dt.time.fromisoformat(a), dt.time.fromisoformat(b)


def zone(name: str | None) -> dt.tzinfo:
    if name:
        return ZoneInfo(name)
    local = dt.datetime.now().astimezone().tzinfo
    return local if local is not None else dt.UTC


def _night(day: dt.date, start: dt.time, end: dt.time, tz: dt.tzinfo) -> Night:
    s = dt.datetime.combine(day, start, tzinfo=tz)
    e_day = day if end > start else day + dt.timedelta(days=1)
    e = dt.datetime.combine(e_day, end, tzinfo=tz)
    return Night(s.astimezone(dt.UTC), e.astimezone(dt.UTC))


def nights(now: dt.datetime, window: str, tz_name: str | None = None) -> tuple[Night, Night]:
    """The night that contains ``now`` or ended last, and the next one to start."""
    start, end = parse(window)
    tz = zone(tz_name)
    today = now.astimezone(tz).date()
    cands = [_night(today + dt.timedelta(days=d), start, end, tz) for d in (-1, 0, 1, 2)]
    current = [n for n in cands if n.start <= now]
    upcoming = [n for n in cands if n.start > now]
    return current[-1], upcoming[0]


def current(now: dt.datetime, window: str, tz_name: str | None = None) -> Night | None:
    """The night ``now`` is in, or None outside the window."""
    last, _ = nights(now, window, tz_name)
    return last if last.contains(now) else None


def next_start(now: dt.datetime, window: str, tz_name: str | None = None) -> dt.datetime:
    return nights(now, window, tz_name)[1].start
