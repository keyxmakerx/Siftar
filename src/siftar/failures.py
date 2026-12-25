"""Failure classes and the fixed response to each.

Every failure is sorted into exactly one class, so a fault on one asset never
looks like an outage, and an outage never turns into a pile of per-asset
failures.

* ``ASSET``: only this asset is bad (unreadable file, bad model output, a 404
  or 400 on this asset). Fail it alone and retry later, then park it.
* ``SERVICE``: Immich or its ML service is unwell (5xx, 429, timeout, refused
  connection). No asset is marked failed. The circuit breaker counts these.
* ``AUTH``: the key is missing, wrong or expired. The job pauses until a key
  works. No asset is marked failed.
* ``SIFTAR``: Siftar itself is broken (an invariant failed, the disk is full, a
  bug). Stop the job, keep its state, raise an alert.
"""

from __future__ import annotations

import datetime as _dt
import enum
import errno
import json
import sqlite3
from collections.abc import Sequence

import httpx


class FaultClass(enum.StrEnum):
    ASSET = "asset"
    SERVICE = "service"
    AUTH = "auth"
    SIFTAR = "siftar"


class ErrorCode(enum.StrEnum):
    HTTP_5XX = "http_5xx"
    HTTP_429 = "http_429"
    HTTP_404 = "http_404"
    HTTP_4XX = "http_4xx"
    HTTP_AUTH = "http_auth"
    TIMEOUT = "timeout"
    CONNECT = "connect"
    BAD_RESPONSE = "bad_response"
    DECODE = "decode"
    MODEL_OUTPUT = "model_output"
    SECRET_MISSING = "secret_missing"  # noqa: S105 - a code, not a secret
    IDENTITY_CHANGED = "identity_changed"
    INVARIANT = "invariant"
    DRY_RUN_REQUIRED = "dry_run_required"
    TAGS_UNANSWERED = "tags_unanswered"  # the dry run asks about runaway tags
    MAPPING = "mapping"
    DISK_FULL = "disk_full"
    CHECKSUM = "checksum"  # a copied file did not match its source
    TOO_LARGE = "too_large"
    CONFIRM_REQUIRED = "confirm_required"  # a destructive write needs its typed confirmation
    DATABASE = "database"
    TOO_FEW_EXAMPLES = "too_few_examples"  # a learned tag needs more examples
    UNKNOWN = "unknown"


class SiftarError(Exception):
    """Base for Siftar's own errors. Carries a class and a code, never data."""

    fault: FaultClass = FaultClass.SIFTAR
    code: ErrorCode = ErrorCode.UNKNOWN

    def __init__(self, code: ErrorCode | None = None) -> None:
        if code is not None:
            self.code = code
        # The message is the code only, so str(exc) is always safe too.
        super().__init__(self.code.value)


class AssetFault(SiftarError):
    fault = FaultClass.ASSET


class ServiceFault(SiftarError):
    fault = FaultClass.SERVICE


class AuthFault(SiftarError):
    fault = FaultClass.AUTH
    code = ErrorCode.HTTP_AUTH


class InvariantBroken(SiftarError):
    fault = FaultClass.SIFTAR
    code = ErrorCode.INVARIANT


def classify_status(status: int, *, asset_scoped: bool) -> tuple[FaultClass, ErrorCode]:
    """Classify an HTTP status from Immich."""
    if status in (401, 403):
        return FaultClass.AUTH, ErrorCode.HTTP_AUTH
    if status == 429:
        return FaultClass.SERVICE, ErrorCode.HTTP_429
    if status >= 500:
        return FaultClass.SERVICE, ErrorCode.HTTP_5XX
    if status == 404:
        # A 404 on a whole-server call means a wrong URL, not a bad asset.
        return (FaultClass.ASSET if asset_scoped else FaultClass.SERVICE), ErrorCode.HTTP_404
    if 400 <= status < 500:
        return (FaultClass.ASSET if asset_scoped else FaultClass.SIFTAR), ErrorCode.HTTP_4XX
    return FaultClass.SIFTAR, ErrorCode.UNKNOWN


def classify(exc: BaseException, *, asset_scoped: bool = True) -> tuple[FaultClass, ErrorCode]:
    """Sort any exception into a fault class and error code."""
    if isinstance(exc, SiftarError):
        return exc.fault, exc.code
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_status(exc.response.status_code, asset_scoped=asset_scoped)
    if isinstance(exc, httpx.TimeoutException):
        return FaultClass.SERVICE, ErrorCode.TIMEOUT
    if isinstance(exc, httpx.TransportError):
        return FaultClass.SERVICE, ErrorCode.CONNECT
    if isinstance(exc, json.JSONDecodeError | UnicodeDecodeError):
        # Garbage from the server about one asset is that asset's problem.
        return (FaultClass.ASSET if asset_scoped else FaultClass.SERVICE), ErrorCode.BAD_RESPONSE
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return FaultClass.SIFTAR, ErrorCode.DISK_FULL
    if isinstance(exc, sqlite3.Error):
        return FaultClass.SIFTAR, ErrorCode.DATABASE
    return FaultClass.SIFTAR, ErrorCode.UNKNOWN


DEFAULT_RETRY_SCHEDULE_S: tuple[int, ...] = (300, 1800, 10800)


def next_retry(
    tries: int, now: _dt.datetime, schedule_s: Sequence[int] = DEFAULT_RETRY_SCHEDULE_S
) -> _dt.datetime | None:
    """When to retry an asset after its ``tries``-th failure, or None to park it."""
    if tries < 1:
        raise ValueError("tries starts at 1")
    if tries > len(schedule_s):
        return None
    return now + _dt.timedelta(seconds=schedule_s[tries - 1])
