import datetime as dt
import errno
import json
import sqlite3

import httpx
import pytest

from sifter.failures import ErrorCode, FaultClass, classify, classify_status, next_retry


def _status_error(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "http://immich/api/assets/x")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))


@pytest.mark.parametrize(
    ("status", "scoped", "fault"),
    [
        (500, True, FaultClass.SERVICE),
        (503, False, FaultClass.SERVICE),
        (429, True, FaultClass.SERVICE),
        (401, True, FaultClass.AUTH),
        (403, False, FaultClass.AUTH),
        (404, True, FaultClass.ASSET),
        (404, False, FaultClass.SERVICE),
        (400, True, FaultClass.ASSET),
        (422, False, FaultClass.SIFTER),
    ],
)
def test_status_classes(status, scoped, fault):
    assert classify_status(status, asset_scoped=scoped)[0] is fault
    assert classify(_status_error(status), asset_scoped=scoped)[0] is fault


def test_transport_errors_are_service_faults():
    req = httpx.Request("GET", "http://immich/")
    assert classify(httpx.ConnectError("x", request=req)) == (FaultClass.SERVICE, ErrorCode.CONNECT)
    assert classify(httpx.ReadTimeout("x", request=req)) == (FaultClass.SERVICE, ErrorCode.TIMEOUT)


def test_other_errors():
    assert classify(json.JSONDecodeError("x", "y", 0))[0] is FaultClass.ASSET
    assert classify(OSError(errno.ENOSPC, "full")) == (FaultClass.SIFTER, ErrorCode.DISK_FULL)
    assert classify(sqlite3.OperationalError("x"))[1] is ErrorCode.DATABASE
    assert classify(KeyError("x"))[0] is FaultClass.SIFTER


def test_retry_schedule_then_park():
    now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    assert next_retry(1, now) == now + dt.timedelta(minutes=5)
    assert next_retry(2, now) == now + dt.timedelta(minutes=30)
    assert next_retry(3, now) == now + dt.timedelta(hours=3)
    assert next_retry(4, now) is None
