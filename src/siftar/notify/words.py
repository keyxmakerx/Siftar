"""The words for every event code, in one place.

Email, push and the webhook's ``text`` field all use :func:`lines` and
:func:`render`, so each channel says the same thing. A line is a count and
fixed words: a message stays meaningful without any name in it.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class Code(enum.StrEnum):
    """What is waiting for the operator."""

    JOB_PAUSED = "job_paused"  # a job paused by a safety check
    TRANSFER_PAUSED = "transfer_paused"
    TRANSFER_CHECK_FAILED = "transfer_check_failed"  # a copy didn't match its original
    SERVER_DOWN = "server_down"  # unreachable longer than server_down_minutes
    MODEL_READY = "model_ready"  # an update passed its tests and waits to be switched on
    MODEL_HELD = "model_held"  # an update failed a test and was held back
    AUTOTAG_WAITING = "autotag_waiting"  # tag new uploads is waiting for you
    AUTORULES_WAITING = "autorules_waiting"  # so are rules on new uploads
    DISK_FULL = "disk_full"  # a folder is fuller than disk_percent


# (one, many). "{n}", "{minutes}" and "{percent}" are filled in.
WORDS: dict[Code, tuple[str, str]] = {
    Code.JOB_PAUSED: (
        "1 job paused by a safety check",
        "{n} jobs paused by a safety check",
    ),
    Code.TRANSFER_PAUSED: ("1 transfer paused", "{n} transfers paused"),
    Code.TRANSFER_CHECK_FAILED: (
        "1 transfer had a copy that didn't match its original",
        "{n} transfers had copies that didn't match their originals",
    ),
    Code.SERVER_DOWN: (
        "1 Immich server unreachable for over {minutes} minutes",
        "{n} Immich servers unreachable for over {minutes} minutes",
    ),
    Code.MODEL_READY: (
        "1 model update ready to switch on",
        "{n} model updates ready to switch on",
    ),
    Code.MODEL_HELD: (
        "1 model update held back after a failed test",
        "{n} model updates held back after a failed test",
    ),
    Code.AUTOTAG_WAITING: (
        "Tag new uploads is waiting for you on 1 server",
        "Tag new uploads is waiting for you on {n} servers",
    ),
    Code.AUTORULES_WAITING: (
        "Rules on new uploads are waiting for you on 1 server",
        "Rules on new uploads are waiting for you on {n} servers",
    ),
    Code.DISK_FULL: (
        "1 storage folder over {percent}% full",
        "{n} storage folders over {percent}% full",
    ),
}

# Codes that are told once: no reminder, and no "resolved" line when they go.
ONCE: frozenset[Code] = frozenset({Code.TRANSFER_CHECK_FAILED, Code.MODEL_HELD})

TITLE_NEEDS_YOU = "Siftar needs you"
TITLE_RESOLVED = "Siftar: all clear"
TITLE_TEST = "Siftar test notification"
TEST_TEXT = "This is a test from Siftar. Notifications will arrive like this one."


@dataclass(frozen=True)
class Message:
    kind: str  # needs_you, reminder, resolved or test
    waiting: dict[Code, int]
    resolved: dict[Code, int]
    link: str | None

    @property
    def title(self) -> str:
        if self.kind == "test":
            return TITLE_TEST
        return TITLE_NEEDS_YOU if self.waiting else TITLE_RESOLVED


def line(code: Code, n: int, *, minutes: int = 30, percent: int = 90) -> str:
    one, many = WORDS[code]
    return (one if n == 1 else many).format(n=n, minutes=minutes, percent=percent)


def lines(counts: dict[Code, int], *, minutes: int = 30, percent: int = 90) -> list[str]:
    """One line per code, in the order of :class:`Code`."""
    return [
        line(c, counts[c], minutes=minutes, percent=percent) for c in Code if counts.get(c, 0) > 0
    ]


def render(msg: Message, *, minutes: int = 30, percent: int = 90) -> str:
    """The plain text of a message, the same for every channel."""
    if msg.kind == "test":
        parts = [TEST_TEXT]
    else:
        parts = []
        if msg.waiting:
            parts.append("Waiting for you:")
            parts += [f"- {x}" for x in lines(msg.waiting, minutes=minutes, percent=percent)]
        if msg.resolved:
            if parts:
                parts.append("")
            parts.append("No longer waiting:")
            parts += [f"- {x}" for x in lines(msg.resolved, minutes=minutes, percent=percent)]
    parts.append("")
    parts.append(f"Open Siftar: {msg.link}" if msg.link else "Open Siftar's web page to see more.")
    return "\n".join(parts) + "\n"
