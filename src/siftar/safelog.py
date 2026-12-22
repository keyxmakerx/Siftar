"""Privacy-safe structured logging, metrics and reports.

Siftar's logs must be safe for anyone to read, including people and AI
assistants who must never see library content. So nothing here accepts free
text. A log line is an event name plus fields, and each field value must be one
of:

* ``bool``, ``int``, ``float`` or ``None``
* a member of a ``StrEnum`` defined in Siftar's code (a closed vocabulary)
* a :class:`Ref`, an opaque identifier such as an Immich asset UUID or a job id
* a :class:`Site`, a ``module:line`` code location

Anything else, including any plain ``str``, is a privacy violation. In strict
mode (``SIFTAR_LOG_STRICT=1``, always on in tests) a violation raises
:class:`PrivacyViolation`. Otherwise the value is replaced with ``"[redacted]"``
and the redaction is counted, so production never crashes on a logging bug.

Exception messages are never logged, because they often embed file names or
paths. Only the exception's type name and Siftar's own error code are kept.

Log records from third-party libraries (httpx and friends) are reduced to their
logger name and level. Their message text is dropped.
"""

from __future__ import annotations

import datetime as _dt
import enum
import json
import logging
import os
import re
import sys
import threading
import types
import uuid
from collections import Counter
from collections.abc import Mapping
from typing import IO, Any, Final

__all__ = [
    "Event",
    "Level",
    "PrivacyViolation",
    "Ref",
    "Site",
    "emit",
    "configure",
    "exc_fields",
    "metrics",
    "Report",
]

_EVENT_RE: Final = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,3}$")
_FIELD_RE: Final = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_UUID_RE: Final = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Siftar-made ids: "job-42", "batch-7", or an instance slug such as "main".
_SIFTAR_ID_RE: Final = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SITE_RE: Final = re.compile(r"^[a-z_][a-z0-9_.]{0,79}:[0-9]{1,6}$")
_IDENT_RE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_REDACTED: Final = "[redacted]"


class PrivacyViolation(ValueError):
    """A log, metric or report was given a value that could carry content."""


class Level(enum.StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


_LEVEL_ORDER: Final = {Level.DEBUG: 10, Level.INFO: 20, Level.WARNING: 30, Level.ERROR: 40}


class Ref(str):
    """An opaque identifier that is safe to log.

    Accepts a lowercase UUID (Immich ids) or a short Siftar-made slug
    (``job-42``, ``main``). Raises :class:`PrivacyViolation` for anything else,
    so a file name can't be smuggled in as an id.
    """

    __slots__ = ()

    def __new__(cls, value: object) -> Ref:
        if isinstance(value, uuid.UUID):
            value = str(value)
        if not isinstance(value, str):
            raise PrivacyViolation("ref must be a string or UUID")
        v = value.lower() if _UUID_RE.match(value.lower()) else value
        if not (_UUID_RE.match(v) or _SIFTAR_ID_RE.match(v)):
            raise PrivacyViolation("ref is not an opaque id")
        return super().__new__(cls, v)


class Site(str):
    """A ``module:line`` code location, used for crash reports."""

    __slots__ = ()

    def __new__(cls, value: str) -> Site:
        if not isinstance(value, str) or not _SITE_RE.match(value):
            raise PrivacyViolation("site is not module:line")
        return super().__new__(cls, value)


class Event:
    """A declared log event. Create these at module level, never from data."""

    __slots__ = ("name", "level")

    def __init__(self, name: str, level: Level = Level.INFO) -> None:
        if not _EVENT_RE.match(name):
            raise PrivacyViolation("event name must be dotted lowercase, 2 to 4 parts")
        self.name = name
        self.level = level

    def __repr__(self) -> str:
        return f"Event({self.name!r})"


def _strict_default() -> bool:
    return os.environ.get("SIFTAR_LOG_STRICT", "") == "1"


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.stream: IO[str] = sys.stdout
        self.strict: bool = _strict_default()
        self.min_level: Level = Level.INFO
        self.clock = lambda: _dt.datetime.now(_dt.UTC)


_state = _State()


class _Ident(str):
    """An identifier taken from code. Only exc_fields makes these."""

    __slots__ = ()


def _check_value(key: str, value: object) -> object:
    """Return a JSON-safe value or raise PrivacyViolation."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value
    if isinstance(value, enum.Enum):
        # Enum values are fixed in code. StrEnum and IntEnum both serialise.
        v = value.value
        if isinstance(v, str | int):
            return v
        raise PrivacyViolation(f"enum field {key} has a non-scalar value")
    if isinstance(value, Ref | Site | _Ident):
        return str(value)
    raise PrivacyViolation(f"field {key} has a disallowed type {type(value).__name__}")


def _sanitise(fields: Mapping[str, object]) -> tuple[dict[str, object], int]:
    out: dict[str, object] = {}
    redactions = 0
    for key, value in fields.items():
        if not _FIELD_RE.match(key):
            if _state.strict:
                raise PrivacyViolation("field name is not a lowercase identifier")
            redactions += 1
            continue
        try:
            out[key] = _check_value(key, value)
        except PrivacyViolation:
            if _state.strict:
                raise
            out[key] = _REDACTED
            redactions += 1
    return out, redactions


def emit(event: Event, /, *, level: Level | None = None, **fields: object) -> None:
    """Write one structured log line."""
    if not isinstance(event, Event):
        raise PrivacyViolation("emit() takes a declared Event, not a string")
    lvl = level or event.level
    if _LEVEL_ORDER[lvl] < _LEVEL_ORDER[_state.min_level]:
        return
    clean, redactions = _sanitise(fields)
    record: dict[str, object] = {
        "ts": _state.clock().isoformat(timespec="milliseconds"),
        "level": lvl.value,
        "event": event.name,
    }
    record.update(clean)
    line = json.dumps(record, separators=(",", ":"), sort_keys=False)
    with _state.lock:
        _state.stream.write(line + "\n")
        _state.stream.flush()
    if redactions:
        metrics.inc("privacy_redactions", redactions)


def exc_fields(exc: BaseException) -> dict[str, object]:
    """Fields that describe an exception without its message.

    Returns the exception's type name and, for Siftar faults, its error code.
    The message, args and notes are never read, since they may hold paths.
    """
    name = type(exc).__name__
    fields: dict[str, object] = {"exc_type": _Ident(name if _IDENT_RE.match(name) else "Exception")}
    code = getattr(exc, "code", None)
    if isinstance(code, enum.Enum):
        fields["error_code"] = code
    return fields


def _frames(tb: types.TracebackType | None) -> list[str]:
    sites: list[str] = []
    while tb is not None:
        mod = tb.tb_frame.f_globals.get("__name__", "")
        if isinstance(mod, str) and (mod == "siftar" or mod.startswith("siftar.")):
            site = f"{mod}:{tb.tb_lineno}"
            if _SITE_RE.match(site):
                sites.append(site)
        tb = tb.tb_next
    return sites[-8:]


CRASH = Event("process.crash", Level.ERROR)
LIB_LOG = Event("lib.log", Level.WARNING)
REDACTION = Event("privacy.redaction", Level.WARNING)


def log_crash(exc: BaseException) -> None:
    fields = exc_fields(exc)
    for i, site in enumerate(_frames(exc.__traceback__)):
        fields[f"frame_{i}"] = Site(site)
    emit(CRASH, **fields)


def _excepthook(exc_type: type[BaseException], exc: BaseException, tb: Any) -> None:
    log_crash(exc)


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is not None:
        log_crash(args.exc_value)


class _LibHandler(logging.Handler):
    """Turns third-party log records into message-free events."""

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        if record.levelno < logging.WARNING:
            return
        top = record.name.split(".", 1)[0].lower()
        logger = top if _SIFTAR_ID_RE.match(top) else "other"
        try:
            emit(LIB_LOG, logger=Ref(logger), levelno=record.levelno)
        except PrivacyViolation:
            pass


def configure(
    *,
    stream: IO[str] | None = None,
    strict: bool | None = None,
    min_level: Level = Level.INFO,
    install_hooks: bool = True,
) -> None:
    """Set the output stream and mode, and route stdlib logging through here."""
    with _state.lock:
        if stream is not None:
            _state.stream = stream
        _state.strict = _strict_default() if strict is None else strict
        _state.min_level = min_level
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(_LibHandler())
    root.setLevel(logging.WARNING)
    if install_hooks:
        sys.excepthook = _excepthook
        threading.excepthook = _thread_excepthook


def is_strict() -> bool:
    return _state.strict


class _Metrics:
    """In-process counters. Keys are lowercase identifiers, values are ints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Counter[str] = Counter()

    def inc(self, key: str | enum.Enum, n: int = 1) -> None:
        k = _metric_key(key)
        with self._lock:
            self._counts[k] += n

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()


def _metric_key(key: str | enum.Enum) -> str:
    k = key.value if isinstance(key, enum.Enum) else key
    if not isinstance(k, str) or not re.match(r"^[a-z][a-z0-9_.]{0,79}$", k):
        raise PrivacyViolation("metric key must be a lowercase identifier")
    return k


metrics = _Metrics()


class Report:
    """A counts-only report, for job summaries and dry-run plans.

    Keys are lowercase identifiers built from code (``tags_added``,
    ``error.http_5xx``), values are non-negative integers. Tag values, names and
    captions can't be stored here, by construction.
    """

    def __init__(self, kind: enum.Enum) -> None:
        self.kind = kind
        self._counts: Counter[str] = Counter()

    def add(self, key: str | enum.Enum, n: int = 1) -> None:
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            raise PrivacyViolation("report counts are non-negative ints")
        self._counts[_metric_key(key)] += n

    def merge(self, other: Report) -> None:
        self._counts.update(other._counts)

    def set_counts(self, counts: Mapping[str, int]) -> None:
        """Start again from these counts, in place (others hold this report)."""
        self._counts.clear()
        for k, n in counts.items():
            self.add(k, n)

    def counts(self) -> dict[str, int]:
        return dict(sorted(self._counts.items()))

    def __getitem__(self, key: str) -> int:
        return self._counts[key]

    def to_json(self) -> str:
        return json.dumps({"kind": self.kind.value, "counts": self.counts()}, sort_keys=True)
