"""Notifications: conditions, merging, rate limits, channels, switches and undo.

Nothing leaves the machine: SMTP is a fake that records messages, and HTTP
goes to an in-process sink (an httpx MockTransport) that records requests.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json

import httpx
import pytest
from starlette.testclient import TestClient

from siftar.api.app import create_app
from siftar.auth import mail
from siftar.config import Config
from siftar.db import kv_set, tx, utcnow
from siftar.instances import ensure_row
from siftar.jobs import JobKind, JobMode, JobState, create_job, set_state
from siftar.notify import channels, conditions, core, settings
from siftar.notify.channels import Channel
from siftar.notify.words import WORDS, Code, Message, lines, render
from siftar.rails import PauseReason
from siftar.server_settings import record_health

ADMIN = "a" * 32
PUBLIC = "https://siftar.example.org"
HOOK = "https://hooks.example.org/siftar/hook-token-123"
PUSH = "https://push.example.org/siftar-topic-xyz"
HOOK_SECRET = "hook-signing-secret"
PUSH_TOKEN = "push-bearer-token"
OWNER = "owner@example.org"
CANARY = "canary-zz9"  # put in every name we can reach; must never be sent


class Sink:
    """An HTTP sink: records requests, answers with ``status``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.headers: dict[str, str] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return httpx.Response(self.status, headers=self.headers)

    def to(self, url: str) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url) == url]


class FakeSMTP:
    sent: list = []
    fail = False

    def __init__(self, host, port, timeout=None, context=None):  # noqa: ANN001
        if FakeSMTP.fail:
            raise OSError("refused")

    def __enter__(self):  # noqa: ANN204
        return self

    def __exit__(self, *a):  # noqa: ANN002, ANN204
        return False

    def starttls(self, context=None):  # noqa: ANN001, ANN201
        pass

    def login(self, u, p):  # noqa: ANN001, ANN201
        pass

    def send_message(self, msg):  # noqa: ANN001, ANN201
        FakeSMTP.sent.append(msg)


@pytest.fixture
def sink(monkeypatch):
    s = Sink()
    monkeypatch.setattr(channels, "TRANSPORT", httpx.MockTransport(s))
    return s


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent = []
    FakeSMTP.fail = False
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def _secret(cfg: Config, name: str, value: str) -> None:
    p = cfg.siftar.secrets_dir / name
    p.write_text(value + "\n")
    p.chmod(0o600)


@pytest.fixture
def ncfg(cfg: Config) -> Config:
    raw = cfg.model_dump(mode="json")
    raw["api"]["public_url"] = PUBLIC
    raw["mail"] = {"host": "smtp.example.org", "from_address": "siftar@example.org"}
    raw["notify"] = {
        "webhook_url_file": "notify-webhook.url",
        "webhook_secret_file": "notify-webhook.secret",
        "push_url_file": "notify-push.url",
        "push_token_file": "notify-push.token",
    }
    c = Config.model_validate(raw)
    _secret(c, "notify-webhook.url", HOOK)
    _secret(c, "notify-webhook.secret", HOOK_SECRET)
    _secret(c, "notify-push.url", PUSH)
    _secret(c, "notify-push.token", PUSH_TOKEN)
    return c


def _account(conn, email: str | None = OWNER) -> None:  # noqa: ANN001
    with tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO auth_account(id, username, password, user_handle,"
            " created_at, changed_at, email) VALUES (1, 'owner', 'x', x'00', ?, ?, ?)",
            (utcnow(), utcnow(), email),
        )


def _on(conn, cfg, *chs: Channel) -> None:  # noqa: ANN001
    for ch in chs:
        assert settings.test(conn, cfg, ch)["ok"]
        settings.switch(conn, cfg, ch, True)


def _paused(conn, reason=PauseReason.SAME_TAG, kind=JobKind.TAG, params=None) -> int:  # noqa: ANN001
    with tx(conn):
        ensure_row(conn, "main")
    jid = create_job(conn, kind, JobMode.LIVE, instance="main", params=params)
    with tx(conn):
        set_state(conn, jid, JobState.PAUSED, reason)
    return jid


def _hooks(sink: Sink) -> list[dict]:
    return [json.loads(r.content) for r in sink.to(HOOK)]


def T(minutes: float = 0) -> _dt.datetime:  # noqa: N802
    return _dt.datetime.now(_dt.UTC) + _dt.timedelta(minutes=minutes)


# -- words ------------------------------------------------------------------------


def test_every_code_has_words_and_they_read_plainly():
    assert set(WORDS) == set(Code)
    assert lines({Code.JOB_PAUSED: 2, Code.MODEL_READY: 1}) == [
        "2 jobs paused by a safety check",
        "1 model update ready to switch on",
    ]
    text = render(Message("needs_you", {Code.SERVER_DOWN: 1}, {Code.DISK_FULL: 2}, PUBLIC + "/"))
    assert "1 Immich server unreachable for over 30 minutes" in text
    assert "No longer waiting:\n- 2 storage folders over 90% full" in text
    assert text.endswith(f"Open Siftar: {PUBLIC}/\n")
    assert "web page" in render(Message("needs_you", {Code.JOB_PAUSED: 1}, {}, None))


# -- conditions -------------------------------------------------------------------


def test_conditions_skip_what_is_the_operators_own_doing(ncfg, conn):
    a = _paused(conn, PauseReason.SAME_TAG)
    _paused(conn, PauseReason.KILL_SWITCH)
    _paused(conn, PauseReason.OPERATOR)
    b = _paused(conn, PauseReason.BREAKER)  # doesn't go on by itself
    u = _paused(conn, PauseReason.UNREADABLE_ITEMS)
    _paused(conn, PauseReason.SAME_TAG, params={"auto": 1})  # told as autotag_waiting
    t = _paused(conn, PauseReason.TARGET_SPACE, kind=JobKind.TRANSFER)
    got = conditions.collect(conn, ncfg, T())
    assert got == {
        f"job:{a}": Code.JOB_PAUSED,
        f"job:{b}": Code.JOB_PAUSED,
        f"job:{u}": Code.JOB_PAUSED,
        f"job:{t}": Code.TRANSFER_PAUSED,
    }


def test_server_down_counts_only_after_the_window(ncfg, conn):
    record_health(conn, "main", "connect")
    first = conn.execute("SELECT down_since FROM server_health").fetchone()[0]
    record_health(conn, "main", "connect")
    assert conn.execute("SELECT down_since FROM server_health").fetchone()[0] == first
    assert Code.SERVER_DOWN not in conditions.collect(conn, ncfg, T(29)).values()
    assert list(conditions.collect(conn, ncfg, T(31)).values()) == [Code.SERVER_DOWN]
    record_health(conn, "main", None)
    assert conn.execute("SELECT down_since FROM server_health").fetchone()[0] is None
    assert conditions.collect(conn, ncfg, T(31)) == {}


def test_disk_usage_from_the_worker(ncfg, conn):
    from siftar import worker

    assert worker.DISK_KV == conditions.DISK_KV
    got = worker.record_disk(conn, ncfg)
    assert set(got) <= {"data", "models"}
    with tx(conn):
        kv_set(conn, conditions.DISK_KV, json.dumps({"data": 95, "models": 40, "at": utcnow()}))
    assert conditions.collect(conn, ncfg, T()) == {"disk:data": Code.DISK_FULL}
    # A stale reading (the worker stopped) says nothing.
    assert conditions.collect(conn, ncfg, T(120)) == {}


def test_transfer_check_failure_and_autotag_waiting(ncfg, conn):
    with tx(conn):
        ensure_row(conn, "main")
    jid = create_job(conn, JobKind.TRANSFER, JobMode.LIVE, instance="main")
    with tx(conn):
        conn.execute(
            "INSERT INTO transfers(job_id, source_instance, source_asset, target_instance,"
            " state, updated_at) VALUES (?, 'main', ?, 'main', 'mismatch', ?)",
            (jid, "00000000-0000-0000-0000-000000000001", utcnow()),
        )
        kv_set(conn, "autotag:main", json.dumps({"on": True, "waiting": "models_changed"}))
    got = conditions.collect(conn, ncfg, T())
    assert sorted(got.values()) == sorted([Code.TRANSFER_CHECK_FAILED, Code.AUTOTAG_WAITING])


# -- the loop ---------------------------------------------------------------------


def test_nothing_is_sent_until_a_channel_is_on(ncfg, conn, sink, smtp):
    _paused(conn)
    assert core.tick(conn, ncfg, T(5))["state"] == "no_channel"
    assert sink.requests == [] and smtp.sent == []


def test_merge_settle_rate_limit_and_resolved(ncfg, conn, sink, logbuf):
    _on(conn, ncfg, Channel.WEBHOOK)
    sink.requests.clear()
    a = _paused(conn)
    assert core.tick(conn, ncfg, T(0))["state"] == "nothing_new"  # settling
    assert core.tick(conn, ncfg, T(3))["state"] == "sent"
    (m,) = _hooks(sink)
    assert m["kind"] == "needs_you" and m["waiting"] == [{"code": "job_paused", "count": 1}]
    assert "1 job paused by a safety check" in m["text"] and m["link"] == PUBLIC + "/"
    assert core.tick(conn, ncfg, T(4))["state"] == "nothing_new"  # told once

    # Two more within the gap: they wait, then go out merged.
    _paused(conn)
    _paused(conn)
    core.tick(conn, ncfg, T(8))
    assert core.tick(conn, ncfg, T(11))["state"] == "rate_limited"
    assert core.tick(conn, ncfg, T(19))["state"] == "sent"
    m = _hooks(sink)[-1]
    assert m["waiting"] == [{"code": "job_paused", "count": 3}]
    assert len(sink.requests) == 2

    # All three continue: one "resolved" line.
    for jid in (a, a + 1, a + 2):
        with tx(conn):
            set_state(conn, jid, JobState.DONE)
    core.tick(conn, ncfg, T(20))
    assert core.tick(conn, ncfg, T(40))["state"] == "sent"
    m = _hooks(sink)[-1]
    assert m["kind"] == "resolved" and m["waiting"] == []
    assert m["resolved"] == [{"code": "job_paused", "count": 3}]
    assert m["title"] == "Siftar: all clear"
    assert core.tick(conn, ncfg, T(60))["state"] == "nothing_new"


def test_gone_before_settling_is_never_told(ncfg, conn, sink):
    _on(conn, ncfg, Channel.WEBHOOK)
    sink.requests.clear()
    jid = _paused(conn)
    core.tick(conn, ncfg, T(0))
    with tx(conn):
        set_state(conn, jid, JobState.PENDING)
    core.tick(conn, ncfg, T(1))
    assert core.tick(conn, ncfg, T(5))["state"] == "nothing_new"
    assert sink.requests == []


def test_reminder_after_remind_hours_and_once_codes(ncfg, conn, sink):
    from siftar.models import store as mstore

    _on(conn, ncfg, Channel.WEBHOOK)
    sink.requests.clear()
    _paused(conn)
    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, test_result, updated_at)"
            " VALUES (?, '2', '[]', 'test', ?, '{}', ?)",
            (CANARY, mstore.ModelStatus.HELD.value, utcnow()),
        )
    core.tick(conn, ncfg, T(0))
    core.tick(conn, ncfg, T(3))
    m = _hooks(sink)[-1]
    assert {w["code"] for w in m["waiting"]} == {"job_paused", "model_held"}
    assert core.tick(conn, ncfg, T(60 * 23))["state"] == "nothing_new"
    assert core.tick(conn, ncfg, T(60 * 24 + 5))["state"] == "sent"
    m = _hooks(sink)[-1]
    assert m["kind"] == "reminder"
    # The held model is told once: only in the counts, never reminded alone.
    with tx(conn):
        conn.execute("UPDATE jobs SET state = 'done'")
    core.tick(conn, ncfg, T(60 * 25))
    assert core.tick(conn, ncfg, T(60 * 49))["state"] in ("sent", "nothing_new")
    assert all(w["code"] != "model_held" for m in _hooks(sink)[-1:] for w in m["resolved"])


def test_max_per_day(ncfg, conn, sink):
    raw = ncfg.model_dump(mode="json")
    raw["notify"].update(min_gap_minutes=1, max_per_day=2)
    c = Config.model_validate(raw)
    _on(conn, c, Channel.WEBHOOK)
    sink.requests.clear()
    for i in range(3):
        _paused(conn)
        core.tick(conn, c, T(i * 10))
        core.tick(conn, c, T(i * 10 + 3))
    assert len(sink.requests) == 2
    assert core.tick(conn, c, T(60 * 25))["state"] == "sent"


def test_all_channels_and_what_each_gets(ncfg, conn, sink, smtp):
    _account(conn)
    _on(conn, ncfg, Channel.EMAIL, Channel.WEBHOOK, Channel.PUSH)
    assert len(smtp.sent) == 1 and smtp.sent[0]["Subject"] == "Siftar test notification"
    sink.requests.clear()
    _paused(conn)
    core.tick(conn, ncfg, T(0))
    assert core.tick(conn, ncfg, T(3))["sent"] == 3

    email = smtp.sent[-1]
    assert email["To"] == OWNER and email["Subject"] == "Siftar needs you"
    assert "1 job paused by a safety check" in email.get_content()

    (hook,) = sink.to(HOOK)
    want = hmac.new(HOOK_SECRET.encode(), hook.content, hashlib.sha256).hexdigest()
    assert hook.headers[channels.SIGNATURE_HEADER] == f"sha256={want}"
    assert hook.headers["content-type"] == "application/json"

    (push,) = sink.to(PUSH)
    assert push.headers["title"] == "Siftar needs you"
    assert push.headers["click"] == PUBLIC + "/"
    assert push.headers["authorization"] == f"Bearer {PUSH_TOKEN}"
    assert push.content.decode() == json.loads(hook.content)["text"]


def test_one_channel_failing_still_marks_it_told(ncfg, conn, sink, smtp):
    _account(conn)
    _on(conn, ncfg, Channel.EMAIL, Channel.WEBHOOK)
    smtp.fail = True
    _paused(conn)
    core.tick(conn, ncfg, T(0))
    out = core.tick(conn, ncfg, T(3))
    assert (out["sent"], out["failed"]) == (1, 1)
    rows = conn.execute("SELECT channel, ok, code FROM notify_sends WHERE kind != 'test'")
    assert {(r["channel"], r["ok"], r["code"]) for r in rows} == {
        ("email", 0, "mail_failed"),
        ("webhook", 1, None),
    }


def test_everything_failing_tries_again_after_the_gap(ncfg, conn, sink):
    _on(conn, ncfg, Channel.WEBHOOK)
    sink.status = 503
    _paused(conn)
    core.tick(conn, ncfg, T(0))
    assert core.tick(conn, ncfg, T(3))["state"] == "failed"
    assert core.tick(conn, ncfg, T(5))["state"] == "rate_limited"
    sink.status = 200
    assert core.tick(conn, ncfg, T(19))["state"] == "sent"


# -- channels -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "headers", "code"),
    [
        (302, {"location": "https://elsewhere.example.org/"}, "redirect"),
        (404, {}, "http_4xx"),
        (500, {}, "http_5xx"),
    ],
)
def test_http_failures_become_codes(ncfg, conn, sink, status, headers, code):
    sink.status, sink.headers = status, headers
    assert settings.test(conn, ncfg, Channel.WEBHOOK) == {
        "ok": False,
        "code": code,
        "test": 1,
    }
    assert len(sink.requests) == 1  # a redirect is not followed


def test_plain_http_only_to_private_hosts(ncfg, conn, sink):
    _secret(ncfg, "notify-push.url", "http://push.example.org/topic")
    assert settings.test(conn, ncfg, Channel.PUSH)["code"] == "url_policy"
    conn.execute("UPDATE notify_tests SET at = '2000-01-01T00:00:00+00:00'")
    _secret(ncfg, "notify-push.url", "http://push.internal/topic")
    assert settings.test(conn, ncfg, Channel.PUSH)["code"] is None
    assert sink.requests


def test_missing_or_open_secret_file(ncfg, conn, sink):
    (ncfg.siftar.secrets_dir / "notify-webhook.url").unlink()
    assert settings.test(conn, ncfg, Channel.WEBHOOK)["code"] == "secret_missing"
    _secret(ncfg, "notify-push.url", PUSH)
    (ncfg.siftar.secrets_dir / "notify-push.url").chmod(0o644)  # readable by others: refused
    assert settings.test(conn, ncfg, Channel.PUSH)["code"] == "secret_missing"
    assert sink.requests == []


def test_email_needs_an_address(ncfg, conn, smtp):
    assert settings.test(conn, ncfg, Channel.EMAIL)["code"] == "no_email"
    assert smtp.sent == []


# -- switching, the dry run and undo -------------------------------------------------


def test_switch_on_needs_a_passed_test_of_the_same_destination(ncfg, conn, sink):
    with pytest.raises(settings.Refused) as e:
        settings.switch(conn, ncfg, Channel.WEBHOOK, True)
    assert e.value.code == "test_required"
    sink.status = 500
    settings.test(conn, ncfg, Channel.WEBHOOK)
    with pytest.raises(settings.Refused):
        settings.switch(conn, ncfg, Channel.WEBHOOK, True)
    # A passed test of another URL doesn't count for this one.
    sink.status = 200
    conn.execute("UPDATE notify_tests SET at = '2000-01-01T00:00:00+00:00'")
    settings.test(conn, ncfg, Channel.WEBHOOK)
    _secret(ncfg, "notify-webhook.url", "https://hooks.example.org/other")
    with pytest.raises(settings.Refused):
        settings.switch(conn, ncfg, Channel.WEBHOOK, True)


def test_tests_are_rate_limited(ncfg, conn, sink):
    settings.test(conn, ncfg, Channel.WEBHOOK)
    with pytest.raises(settings.Refused) as e:
        settings.test(conn, ncfg, Channel.WEBHOOK)
    assert (e.value.code, e.value.status) == ("too_soon", 429)


def test_a_changed_destination_stops_sending_until_tested(ncfg, conn, sink):
    _on(conn, ncfg, Channel.WEBHOOK)
    assert settings.state(conn, ncfg, Channel.WEBHOOK) == "on"
    _secret(ncfg, "notify-webhook.url", "https://hooks.example.org/moved")
    assert settings.state(conn, ncfg, Channel.WEBHOOK) == "needs_test"
    sink.requests.clear()
    _paused(conn)
    core.tick(conn, ncfg, T(0))
    assert core.tick(conn, ncfg, T(3))["state"] == "no_channel"
    assert sink.requests == []


def test_ledger_and_undo(ncfg, conn, sink):
    _on(conn, ncfg, Channel.PUSH)
    on_id = conn.execute("SELECT MAX(id) FROM notify_changes").fetchone()[0]
    row = conn.execute("SELECT * FROM notify_changes WHERE id = ?", (on_id,)).fetchone()
    assert json.loads(row["before"])["enabled"] is False
    assert json.loads(row["after"])["enabled"] is True and row["test_id"]

    undo_id = settings.undo(conn, ncfg, on_id)
    assert settings.state(conn, ncfg, Channel.PUSH) == "off"
    with pytest.raises(settings.Refused) as e:
        settings.undo(conn, ncfg, on_id)
    assert e.value.code == "already_undone"

    # Undoing the undo switches it on again: the test from a moment ago counts.
    redo_id = settings.undo(conn, ncfg, undo_id)
    assert settings.state(conn, ncfg, Channel.PUSH) == "on"

    off_id = settings.switch(conn, ncfg, Channel.PUSH, False)
    conn.execute("UPDATE notify_tests SET at = '2000-01-01T00:00:00+00:00'")
    with pytest.raises(settings.Refused) as e:
        settings.undo(conn, ncfg, off_id)
    assert e.value.code == "test_required"
    # A change made since blocks undo of an older one.
    with pytest.raises(settings.Refused) as e:
        settings.undo(conn, ncfg, redo_id)
    assert e.value.code == "changed_since"
    actions = [r[0] for r in conn.execute("SELECT action FROM audit ORDER BY id")]
    assert "notify.on" in actions and "notify.undo" in actions and "notify.off" in actions


# -- lease and the loop ---------------------------------------------------------------


def test_one_sender_at_a_time(conn):
    now = T()
    assert core.take_lease(conn, "web-a", now)
    assert not core.take_lease(conn, "web-b", now)
    assert core.take_lease(conn, "web-a", now)  # renew
    assert core.take_lease(conn, "web-b", now + _dt.timedelta(seconds=core.LEASE_S + 1))
    core.drop_lease(conn, "web-a")  # not the holder: no effect
    assert not core.take_lease(conn, "web-a", now + _dt.timedelta(seconds=core.LEASE_S + 2))


def test_a_crash_in_a_pass_is_logged_and_never_raises(ncfg, conn, logbuf, monkeypatch):
    def boom(*a, **k):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("/some/path/with/" + CANARY)

    monkeypatch.setattr(core, "tick", boom)
    core.run_pass(ncfg, "web-a")
    out = logbuf.getvalue()
    assert "notify.pass_failed" in out and "RuntimeError" in out and CANARY not in out


# -- API and privacy -----------------------------------------------------------------


@pytest.fixture
def http(ncfg, conn):
    c = TestClient(create_app(ncfg, admin_key=ADMIN), headers={"authorization": f"Bearer {ADMIN}"})
    yield c
    c.close()


def test_api_flow_and_no_secret_comes_back(http, ncfg, conn, sink, smtp, logbuf):
    r = http.get("/api/notify")
    assert r.status_code == 200
    states = {c["channel"]: c["state"] for c in r.json()["channels"]}
    assert states == {"email": "off", "webhook": "off", "push": "off"}

    assert http.post("/api/notify/webhook", json={"on": True}).json()["error"] == "test_required"
    assert http.post("/api/notify/webhook/test", json={}).status_code == 200
    r = http.post("/api/notify/webhook", json={"on": True})
    assert r.status_code == 200, r.text
    change = r.json()["change"]
    assert {c["channel"]: c["state"] for c in r.json()["channels"]}["webhook"] == "on"
    assert http.post(f"/api/notify/changes/{change}/undo", json={}).status_code == 200
    assert http.post("/api/notify/nope/test", json={}).status_code == 404

    sink.status = 500
    conn.execute("UPDATE notify_tests SET at = '2000-01-01T00:00:00+00:00'")
    r = http.post("/api/notify/push/test", json={})
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["code"] == "http_5xx"

    _paused(conn)
    core.tick(conn, ncfg, T(0))
    body = http.get("/api/notify").text
    assert "job_paused" in body and "1 job paused by a safety check" in body
    for secret in (HOOK, PUSH, HOOK_SECRET, PUSH_TOKEN, OWNER, "hook-token", "siftar-topic"):
        assert secret not in body
        assert secret not in logbuf.getvalue()


def test_no_names_reach_a_message(ncfg, conn, sink, smtp, logbuf):
    """Whatever is waiting, a message holds only codes, counts and the link."""
    raw = ncfg.model_dump(mode="json")
    raw["instances"].append(
        {"name": CANARY, "url": "http://immich-two:2283", "key_file": "main.key"}
    )
    c = Config.model_validate(raw)
    _account(conn)
    _on(conn, c, Channel.EMAIL, Channel.WEBHOOK, Channel.PUSH)
    with tx(conn):
        ensure_row(conn, CANARY)
    jid = create_job(conn, JobKind.TAG, JobMode.LIVE, instance=CANARY)
    with tx(conn):
        set_state(conn, jid, JobState.PAUSED, PauseReason.SAME_TAG)
        kv_set(conn, f"autotag:{CANARY}", json.dumps({"on": True, "waiting": "batch_paused"}))
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, test_result, updated_at)"
            " VALUES (?, ?, '[]', 'test', 'held', '{}', ?)",
            (CANARY, CANARY, utcnow()),
        )
    record_health(conn, CANARY, "connect")
    conn.execute("UPDATE server_health SET down_since = '2000-01-01T00:00:00+00:00'")
    core.tick(conn, c, T(0))
    assert core.tick(conn, c, T(3))["sent"] == 3
    seen = [r.content.decode() + json.dumps(dict(r.headers)) for r in sink.requests]
    seen += [m.as_string() for m in smtp.sent]
    seen.append(logbuf.getvalue())
    for row in conn.execute("SELECT * FROM notify_conditions"):
        seen.append(json.dumps(dict(row)))
    for s in seen:
        assert CANARY not in s
    m = _hooks(sink)[-1]
    assert {w["code"] for w in m["waiting"]} == {
        "job_paused",
        "autotag_waiting",
        "model_held",
        "server_down",
    }
