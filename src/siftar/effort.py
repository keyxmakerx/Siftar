"""How much of the server the model jobs may use (Settings > Server load).

Each model works on one item at a time. Below ``full`` it rests after each one,
in proportion to the time that item took: as long again for ``half``, three
times as long for ``quarter``. That works the same on a CPU and on a GPU, for
Immich's own machine-learning service and for the captioner, and needs no
restart: the setting is read again before every rest, and during it.

It changes speed only: which items are looked at, and what the models say,
stay the same. It doesn't lower the peak while an item is worked on, or how
much memory a loaded model takes; ``cpus`` and ``mem_limit`` in the compose
file do that.

``models_at_once`` is how many models may look at photos at the same time, each
in a job of its own: one, unless the operator allows more (for a server with
memory to spare, as each loaded model keeps its own). Below full speed it is
always one: asking for less load and for more at once don't go together.
"""

from __future__ import annotations

import enum
import sqlite3
import threading

from .db import kv_get, kv_set, utcnow

EFFORT_KV = "effort.level"
# No single rest is longer than this. The captioner's lease (judge/job.py)
# is only renewed between pictures, and must outlive a slow one and its rest.
MAX_REST_S = 300.0

MODELS_KV = "effort.models"
MAX_MODELS = 4
# When the worker went back to one model by itself (see worker.recover).
LOWERED_KV = "effort.models_lowered"
# Held for an item and the rest after it, below full speed. If the load is
# lowered while several models work, they take turns, so the rests are real.
TURN = threading.Lock()


class Effort(enum.StrEnum):
    FULL = "full"
    HALF = "half"
    QUARTER = "quarter"


# Seconds of rest for each second of work.
REST = {Effort.FULL: 0.0, Effort.HALF: 1.0, Effort.QUARTER: 3.0}


def level(conn: sqlite3.Connection) -> Effort:
    try:
        return Effort(kv_get(conn, EFFORT_KV) or Effort.FULL)
    except ValueError:
        return Effort.FULL


def set_level(conn: sqlite3.Connection, to: Effort) -> None:
    """Call inside a transaction."""
    kv_set(conn, EFFORT_KV, None if to is Effort.FULL else to.value)


def rest_s(to: Effort, worked_s: float) -> float:
    return min(MAX_REST_S, max(0.0, worked_s) * REST[to])


def models_set(conn: sqlite3.Connection) -> int:
    """How many models at once the operator chose."""
    raw = kv_get(conn, MODELS_KV) or ""
    n = int(raw) if raw.isdecimal() else 1
    return n if 1 <= n <= MAX_MODELS else 1


def models_at_once(conn: sqlite3.Connection) -> int:
    """How many models may work at the same time right now."""
    return models_set(conn) if level(conn) is Effort.FULL else 1


def set_models(conn: sqlite3.Connection, to: int, *, by_itself: bool = False) -> None:
    """Call inside a transaction. ``by_itself``: the worker lowered it, and the
    page says so until the operator picks a number again."""
    if not 1 <= to <= MAX_MODELS:
        raise ValueError("models at once")
    kv_set(conn, MODELS_KV, None if to == 1 else str(to))
    kv_set(conn, LOWERED_KV, utcnow() if by_itself else None)
