"""How much of the server the model jobs may use (Settings > Server load).

The worker runs one item at a time. Below ``full`` it rests after each one,
in proportion to the time that item took: as long again for ``half``, three
times as long for ``quarter``. That works the same on a CPU and on a GPU, for
Immich's own machine-learning service and for the captioner, and needs no
restart: the setting is read again before every rest, and during it.

It changes speed only: which items are looked at, and what the models say,
stay the same. It doesn't lower the peak while an item is worked on, or how
much memory a loaded model takes; ``cpus`` and ``mem_limit`` in the compose
file do that.
"""

from __future__ import annotations

import enum
import sqlite3

from .db import kv_get, kv_set

EFFORT_KV = "effort.level"
# No single rest is longer than this. The captioner's lease (judge/job.py)
# is only renewed between pictures, and must outlive a slow one and its rest.
MAX_REST_S = 300.0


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
