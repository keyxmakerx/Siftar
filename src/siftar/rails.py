"""Safety rails: kill switch, write budget, same-tag stop and shift check.

Each rail is checked before every write. A tripped rail pauses the job with a
reason code. It never raises past the job runner and never skips silently.
"""

from __future__ import annotations

import enum
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .db import kv_get


class PauseReason(enum.StrEnum):
    KILL_SWITCH = "kill_switch"
    RUN_CAP = "run_cap"
    SAME_TAG = "same_tag"
    SHIFT = "shift"
    BREAKER = "breaker"
    UNREADABLE_ITEMS = "unreadable_items"  # Immich answers, but not for many items in a row
    WAITING_FOR_KEY = "waiting_for_key"
    IDENTITY_CHANGED = "identity_changed"
    OPERATOR = "operator"
    SIFTAR_FAULT = "siftar_fault"
    CONFIRM_LARGE = "confirm_large"
    RULES_CHANGED = "rules_changed"  # the mapping or rules changed since the dry run
    RULE_JUMP = "rule_jump"  # rules on new uploads: one rule matches far more than usual
    RULE_FACTS = "rule_facts"  # a rule asks for something Immich can't tell (any more)
    RULE_DROP = "rule_drop"  # a rule lost more than half of what it matched last time
    TARGET_SPACE = "target_space"  # the target server is running out of disk
    DESTRUCTIVE_CAP = "destructive_cap"  # removals in one run reached rails.destructive_cap
    TRASH_OFF = "trash_off"  # a rule wants the trash, but rules.allow_trash is off
    NIGHT_WINDOW = "night_window"  # captions: outside the night window; goes on next night
    CAPTIONER_NOT_READY = "captioner_not_ready"  # captions: the captioner service is not running
    JUDGE_TURN = "judge_turn"  # second opinions: other jobs go first; goes on by itself
    JUDGE_HOLDS = "judge_holds"  # second opinions: far more pictures held than expected
    CAPTION_ANSWERS = "caption_answers"  # descriptions: the model's answers can't be used
    JUDGE_ANSWERS = "judge_answers"  # second opinions: the model's answers can't be used
    LEAVE_ALONE = "leave_alone"  # the leave-alone list can't be read from Immich
    WHISPER_MISSING = "whisper_missing"  # speech: no whisper-cli or ffmpeg in this image


class RailTripped(Exception):  # noqa: N818 - it is a signal, not an error
    def __init__(self, reason: PauseReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


PAUSE_ENV = "SIFTAR_PAUSE"
PAUSE_FILE = "PAUSE"
PAUSE_KV = "pause"


class KillSwitch:
    """Paused when any of: the env flag, a PAUSE file, or the database flag."""

    def __init__(self, data_dir: Path, conn: sqlite3.Connection | None = None) -> None:
        self.data_dir = data_dir
        self.conn = conn

    def engaged(self) -> bool:
        if os.environ.get(PAUSE_ENV, "").strip() not in ("", "0", "false"):
            return True
        if (self.data_dir / PAUSE_FILE).exists():
            return True
        if self.conn is not None and kv_get(self.conn, PAUSE_KV) == "1":
            return True
        return False

    def check(self) -> None:
        if self.engaged():
            raise RailTripped(PauseReason.KILL_SWITCH)


@dataclass(frozen=True)
class WriteLimits:
    per_minute: int = 60
    per_run: int = 2000
    tags_per_asset: int = 25


class WriteBudget:
    """Rate limit (assets per minute) and a per-run cap on written assets."""

    def __init__(
        self,
        limits: WriteLimits,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.limits = limits
        self._clock = clock
        self._sleep = sleep
        self.written = 0
        self._window: list[float] = []

    def acquire(self) -> None:
        """Wait for a slot, or raise RailTripped when the run cap is reached."""
        if self.written >= self.limits.per_run:
            raise RailTripped(PauseReason.RUN_CAP)
        while True:
            now = self._clock()
            self._window = [t for t in self._window if now - t < 60.0]
            if len(self._window) < self.limits.per_minute:
                self._window.append(now)
                self.written += 1
                return
            self._sleep(max(0.01, 60.0 - (now - self._window[0])))

    def clamp_tags(self, n: int) -> int:
        return min(n, self.limits.tags_per_asset)


class SameTagStop:
    """Pause when one tag lands on too many assets, a sign of a broken model.

    Tags are tracked by opaque key (a tag id or a family-qualified hash), never
    logged. Exempt families (by default Style and Rating) are skipped. ``ignore``
    holds the tags the operator said are right (tagging/runaway.py): they are not
    counted at all, so they can't hide another one. ``over`` holds the keys that
    crossed the limit, for the page.
    """

    def __init__(self, ratio: float = 0.9, min_assets: int = 200) -> None:
        self.ratio = ratio
        self.min_assets = min_assets
        self.assets = 0
        self.counts: Counter[str] = Counter()
        self.ignore: frozenset[str] = frozenset()
        self.over: set[str] = set()

    def observe(self, tag_keys: Iterable[str]) -> None:
        keys = set(tag_keys) - self.ignore
        self.assets += 1
        self.counts.update(keys)
        if self.assets < self.min_assets:
            return
        # Past the first check, only a tag on this item can have crossed the limit.
        look = self.counts if self.assets == self.min_assets else keys
        over = {k for k in look if self.counts[k] / self.assets > self.ratio}
        if over:
            self.over |= over
            self.crossed()

    def crossed(self) -> None:
        raise RailTripped(PauseReason.SAME_TAG)

    def count(self, tag: str) -> int:
        """How many of ``assets`` got ``tag``."""
        return self.counts[tag]


class SameTagNote(SameTagStop):
    """The same check for a dry run, which writes nothing: it goes on, and notes
    every tag that a real run would stop on."""

    def crossed(self) -> None:
        return


def shift_ratio(before: dict[str, set[str]], after: dict[str, set[str]]) -> float:
    """Share of existing (asset, tag) pairs that a re-plan would remove or add.

    Compared against the tags already written, so a first run (nothing written)
    has a shift of 0.
    """
    existing = sum(len(v) for v in before.values())
    if existing == 0:
        return 0.0
    changed = 0
    for asset, old in before.items():
        new = after.get(asset, set())
        changed += len(old ^ new)
    return changed / existing


def check_shift(before: dict[str, set[str]], after: dict[str, set[str]], limit: float) -> None:
    if shift_ratio(before, after) > limit:
        raise RailTripped(PauseReason.SHIFT)
