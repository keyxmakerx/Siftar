import enum
import io
import json

import pytest

from sifter import safelog
from sifter.failures import AssetFault, ErrorCode
from sifter.safelog import Event, PrivacyViolation, Ref, Report, Site

EV = Event("test.thing")


class Kind(enum.StrEnum):
    A = "a"


def lines(buf: io.StringIO) -> list[dict]:
    return [json.loads(x) for x in buf.getvalue().splitlines()]


def test_allowed_values(logbuf):
    safelog.emit(
        EV,
        n=3,
        ratio=0.5,
        ok=True,
        none=None,
        kind=Kind.A,
        asset=Ref("5F7E0000-0000-4000-8000-000000000001"),
        job=Ref("job-4"),
        where=Site("sifter.jobs:12"),
    )
    (rec,) = lines(logbuf)
    assert rec["event"] == "test.thing"
    assert rec["asset"] == "5f7e0000-0000-4000-8000-000000000001"
    assert rec["kind"] == "a" and rec["n"] == 3 and rec["job"] == "job-4"


@pytest.mark.parametrize(
    "bad", ["holiday.jpg", "/library/x", "a caption", b"bytes", ["x"], {"a": 1}]
)
def test_strings_and_containers_refused(logbuf, bad):
    with pytest.raises(PrivacyViolation):
        safelog.emit(EV, value=bad)
    assert logbuf.getvalue() == ""


@pytest.mark.parametrize("bad", ["IMG_0001.jpg", "../etc", "a b", "x" * 40, "Main"])
def test_ref_refuses_non_ids(bad):
    with pytest.raises(PrivacyViolation):
        Ref(bad)


def test_event_names_are_checked():
    for bad in ["single", "Has.Upper", "a.b.c.d.e", "a.b c", "x.IMG_0001"]:
        with pytest.raises(PrivacyViolation):
            Event(bad)
    with pytest.raises(PrivacyViolation):
        safelog.emit("job.started")  # type: ignore[arg-type]


def test_field_names_are_checked(logbuf):
    with pytest.raises(PrivacyViolation):
        safelog.emit(EV, **{"IMG_0001.jpg": 1})


def test_non_strict_redacts_and_counts():
    buf = io.StringIO()
    safelog.configure(stream=buf, strict=False, install_hooks=False)
    safelog.metrics.reset()
    try:
        safelog.emit(EV, name="secret-file.jpg", n=1)
    finally:
        safelog.configure(stream=buf, strict=True, install_hooks=False)
    (rec,) = lines(buf)
    assert rec["name"] == "[redacted]" and rec["n"] == 1
    assert safelog.metrics.snapshot()["privacy_redactions"] == 1


def test_exc_fields_drop_messages(logbuf):
    try:
        raise ValueError("could not read /library/holiday.jpg")
    except ValueError as exc:
        f = safelog.exc_fields(exc)
    safelog.emit(EV, **f)
    out = logbuf.getvalue()
    assert "holiday" not in out and "ValueError" in out


def test_sifter_errors_carry_codes_only():
    e = AssetFault(ErrorCode.DECODE)
    assert str(e) == "decode"
    assert safelog.exc_fields(e)["error_code"] is ErrorCode.DECODE


def test_crash_log_has_sites_not_messages(logbuf):
    def boom():
        raise RuntimeError("path /library/secret.jpg")

    try:
        boom()
    except RuntimeError as exc:
        safelog.log_crash(exc)
    (rec,) = lines(logbuf)
    assert rec["event"] == "process.crash"
    assert "secret" not in logbuf.getvalue()


def test_third_party_logging_loses_its_message(logbuf):
    import logging

    safelog.configure(stream=logbuf, strict=True, install_hooks=False)
    logging.getLogger("httpx").warning("GET /library/secret.jpg failed")
    out = logbuf.getvalue()
    assert "secret" not in out
    assert json.loads(out.splitlines()[-1])["event"] == "lib.log"


def test_report_counts_only():
    r = Report(Kind.A)
    r.add("tags_added", 3)
    r.add("error.http_5xx")
    with pytest.raises(PrivacyViolation):
        r.add("Holiday Album")
    with pytest.raises(PrivacyViolation):
        r.add("x", -1)
    assert json.loads(r.to_json()) == {
        "kind": "a",
        "counts": {"error.http_5xx": 1, "tags_added": 3},
    }
