"""Circuit breaker and windowed health.

Health is computed from the calls in a recent time window, never from a sticky
flag, so a brief Immich restart can't leave Siftar believing it is down (a v1
lesson). The breaker opens after a run of consecutive service faults, waits a
cool-down, lets a single probe through, and closes again if the probe works.
"""

from __future__ import annotations

import enum
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from . import safelog
from .safelog import Event, Level, Ref

BREAKER_OPENED = Event("breaker.opened", Level.WARNING)
BREAKER_CLOSED = Event("breaker.closed")
BREAKER_PROBE = Event("breaker.probe")


class BreakerState(enum.StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class Health(enum.StrEnum):
    OK = "ok"
    DEGRADED = "degraded"
    DOWN = "down"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class BreakerConfig:
    consecutive_failures: int = 5
    cooldown_s: float = 300.0
    health_window_s: float = 300.0
    degraded_ratio: float = 0.2


class CircuitBreaker:
    """One breaker per Immich instance (and per ML service)."""

    def __init__(
        self,
        name: str,
        config: BreakerConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = Ref(name)
        self.cfg = config or BreakerConfig()
        self._clock = clock
        self._lock = threading.Lock()
        self._state = BreakerState.CLOSED
        self._consecutive = 0
        self._opened_at = 0.0
        self._probe_in_flight = False
        self._calls: deque[tuple[float, bool]] = deque()
        self.open_count = 0

    @property
    def state(self) -> BreakerState:
        with self._lock:
            self._maybe_half_open()
            return self._state

    def _maybe_half_open(self) -> None:
        if (
            self._state is BreakerState.OPEN
            and self._clock() - self._opened_at >= self.cfg.cooldown_s
        ):
            self._state = BreakerState.HALF_OPEN
            self._probe_in_flight = False

    def allow(self) -> bool:
        """May a call go out now? In half-open, only one probe is let through."""
        with self._lock:
            self._maybe_half_open()
            if self._state is BreakerState.CLOSED:
                return True
            if self._state is BreakerState.HALF_OPEN and not self._probe_in_flight:
                self._probe_in_flight = True
                safelog.emit(BREAKER_PROBE, breaker=self.name)
                return True
            return False

    def ready(self) -> bool:
        """Would allow() let a call through? Does not reserve the probe."""
        with self._lock:
            self._maybe_half_open()
            if self._state is BreakerState.CLOSED:
                return True
            return self._state is BreakerState.HALF_OPEN and not self._probe_in_flight

    def seconds_until_probe(self) -> float:
        with self._lock:
            if self._state is not BreakerState.OPEN:
                return 0.0
            return max(0.0, self.cfg.cooldown_s - (self._clock() - self._opened_at))

    def _record(self, ok: bool) -> None:
        now = self._clock()
        self._calls.append((now, ok))
        horizon = now - self.cfg.health_window_s
        while self._calls and self._calls[0][0] < horizon:
            self._calls.popleft()

    def success(self) -> None:
        with self._lock:
            self._record(True)
            self._consecutive = 0
            if self._state is not BreakerState.CLOSED:
                self._state = BreakerState.CLOSED
                self._probe_in_flight = False
                safelog.emit(BREAKER_CLOSED, breaker=self.name)

    def failure(self) -> None:
        """Record a service fault. Asset faults must not be recorded here."""
        with self._lock:
            self._record(False)
            self._consecutive += 1
            if self._state is BreakerState.HALF_OPEN or (
                self._state is BreakerState.CLOSED
                and self._consecutive >= self.cfg.consecutive_failures
            ):
                self._state = BreakerState.OPEN
                self._opened_at = self._clock()
                self._probe_in_flight = False
                self.open_count += 1
                safelog.emit(BREAKER_OPENED, breaker=self.name, consecutive=self._consecutive)

    def health(self) -> Health:
        with self._lock:
            now = self._clock()
            horizon = now - self.cfg.health_window_s
            recent = [ok for (t, ok) in self._calls if t >= horizon]
            self._maybe_half_open()
            if self._state is BreakerState.OPEN:
                return Health.DOWN
            if not recent:
                return Health.UNKNOWN
            bad = recent.count(False) / len(recent)
            if bad >= 0.5:
                return Health.DOWN
            if bad >= self.cfg.degraded_ratio:
                return Health.DEGRADED
            return Health.OK
