"""'Forgot password' by email: config, the request and finish calls, the
link, the mail, and that no address reaches a log, audit row or error.

SMTP is a fake that records what it was given; nothing leaves the machine.
"""

from __future__ import annotations

import json
import re

import pytest
from starlette.testclient import TestClient
from test_auth import PW, SoftKey, _passkey_login, _step_passkey

from siftar.api.app import create_app
from siftar.auth import mail, store
from siftar.config import Config, MailConfig
from siftar.db import connect, migrate, tx

PUBLIC = "https://siftar.example.org"
OWNER = "owner-canary-5e1d@example.org"
NEWPW = "a brand new password"


class FakeSMTP:
    sent: list = []
    fail = False

    def __init__(self, host, port, timeout=None, **kw):
        if FakeSMTP.fail:
            raise OSError("refused")
        self.host, self.port = host, port
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append("login")

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    FakeSMTP.sent = []
    FakeSMTP.fail = False
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def _mail_cfg(cfg: Config, *, public: str | None = PUBLIC) -> Config:
    raw = cfg.model_dump(mode="json")
    raw["api"]["public_url"] = public
    raw["mail"] = {"host": "smtp.example.org", "from_address": "siftar@example.org"}
    return Config.model_validate(raw)


@pytest.fixture
def site(cfg, conn):
    c2 = _mail_cfg(cfg)
    # https only so the test client sends back the Secure cookie.
    http = TestClient(create_app(c2), base_url="https://siftar:8780", headers={"origin": PUBLIC})
    yield http, c2
    http.close()


def _setup_with_email(http) -> SoftKey:
    r = http.post("/api/auth/setup", json={"username": "owner", "password": PW, "email": OWNER})
    assert r.status_code == 201, r.text
    key = SoftKey("siftar.example.org")
    begin = http.post("/api/auth/passkey/register/begin", json={"password": PW}).json()
    r = http.post(
        "/api/auth/passkey/register/finish", json=key.create(begin, "Setup", origin=PUBLIC)
    )
    assert r.status_code == 201, r.text
    return key


def _link_token() -> str:
    body = FakeSMTP.sent[-1].get_content()
    m = re.search(re.escape(PUBLIC) + r"/#/reset/([A-Za-z0-9_-]+)", body)
    assert m, "no link"
    return m.group(1)


# -- config ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"host": "smtp.example.org", "security": "none", "from_address": "a@example.org"},
        {"host": "smtp.example.org", "from_address": "Siftar <a@example.org>"},
        {"host": "smtp.example.org", "from_address": "a@example.org\nBcc: b@example.org"},
        {"host": "smtp.example.org/x", "from_address": "a@example.org"},
    ],
)
def test_mail_config_refuses(bad):
    with pytest.raises(ValueError):
        MailConfig(**bad)


def test_plain_smtp_only_to_localhost():
    assert MailConfig(host="localhost", security="none", from_address="a@example.org").configured


@pytest.mark.parametrize(
    "addr", ["a@b", "x y@example.org", "a@example.org\r\nBcc: c@example.org", "<a@example.org>"]
)
def test_email_must_be_plain(addr):
    with pytest.raises(store.AuthRefused):
        store.check_email(addr)


# -- availability ------------------------------------------------------------------


def test_reset_needs_mail_and_public_url(cfg, conn):
    for c in (cfg, _mail_cfg(cfg, public=None)):
        http = TestClient(
            create_app(c), base_url="http://localhost", headers={"origin": "http://localhost"}
        )
        assert http.get("/api/auth/state").json()["reset_available"] is False
        r = http.post("/api/auth/reset/request", json={"email": OWNER})
        assert r.status_code == 409 and r.json() == {"error": "reset_unavailable"}
    assert FakeSMTP.sent == []


# -- the whole flow ------------------------------------------------------------------


def test_reset_flow(site, conn):
    http, _ = site
    key = _setup_with_email(http)
    assert http.get("/api/auth/state").json()["reset_available"] is True
    http.post("/api/auth/logout")
    r = http.post("/api/auth/reset/request", json={"email": OWNER.upper()})
    assert r.status_code == 202 and r.json() == {"sent": True}
    assert r.headers["cache-control"] == "no-store"
    msg = FakeSMTP.sent[-1]
    assert msg["To"] == OWNER and msg["From"] == "siftar@example.org"
    assert msg["Subject"] == mail.RESET_SUBJECT
    assert "owner" not in msg.get_content().replace(OWNER, "")  # no username
    token = _link_token()
    assert conn.execute("SELECT id FROM auth_reset_tokens").fetchone()[0] != token  # hashed

    r = http.post("/api/auth/reset/finish", json={"token": token, "password": "short"})
    assert r.json() == {"error": "weak_password"}
    r = http.post("/api/auth/reset/finish", json={"token": token, "password": NEWPW})
    assert r.json() == {"reset": True}
    # Once only.
    again = http.post("/api/auth/reset/finish", json={"token": token, "password": NEWPW + "!"})
    assert again.json() == {"error": "reset_link_expired"}
    # The old password is gone, the new one works, and the passkey still does.
    # (With an app set up, the code is still asked: see the next test.)
    assert (
        http.post("/api/auth/login", json={"username": "owner", "password": PW}).status_code == 401
    )
    r = http.post("/api/auth/login", json={"username": "owner", "password": NEWPW})
    assert r.json() == {"signed_in": False, "step": "second", "methods": ["passkey"]}
    # The mailbox alone is not enough: the passkey is still needed.
    assert http.get("/api/status").status_code == 401
    assert _step_passkey(http, key, origin=PUBLIC).json() == {"signed_in": True}
    http.post("/api/auth/logout")
    assert _passkey_login(http, key, origin=PUBLIC).json() == {"signed_in": True}


def test_reset_keeps_two_factor_and_signs_everyone_out(site, conn):
    http, c2 = site
    _setup_with_email(http)
    from siftar.auth import totp

    secret = http.post("/api/auth/totp/begin", json={"password": PW}).json()["secret"]
    http.post("/api/auth/totp/enable", json={"code": totp.code_at(secret, totp.current_step())})
    other = TestClient(create_app(c2), base_url="https://siftar:8780", headers={"origin": PUBLIC})
    other.cookies.update(http.cookies)
    assert other.get("/api/status").status_code == 200
    http.post("/api/auth/reset/request", json={"email": OWNER})
    http.post("/api/auth/reset/finish", json={"token": _link_token(), "password": NEWPW})
    assert other.get("/api/status").status_code == 401
    assert conn.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 0
    r = http.post("/api/auth/login", json={"username": "owner", "password": NEWPW})
    assert r.json() == {"signed_in": False, "step": "second", "methods": ["app", "passkey"]}


def test_same_answer_for_unknown_address(site, conn):
    http, _ = site
    _setup_with_email(http)
    a = http.post("/api/auth/reset/request", json={"email": "nobody@example.org"})
    b = http.post("/api/auth/reset/request", json={"email": "not an address"})
    c = http.post("/api/auth/reset/request", json={"email": OWNER})
    assert a.status_code == b.status_code == c.status_code == 202
    assert a.json() == b.json() == c.json() == {"sent": True}
    assert len(FakeSMTP.sent) == 1


def test_link_uses_public_url_never_the_request(site, conn):
    http, c2 = site
    _setup_with_email(http)
    evil = TestClient(
        create_app(c2),
        base_url="https://attacker.example",
        headers={"origin": PUBLIC, "x-forwarded-host": "attacker.example"},
    )
    evil.post("/api/auth/reset/request", json={"email": OWNER})
    body = FakeSMTP.sent[-1].get_content()
    assert "attacker" not in body and f"{PUBLIC}/#/reset/" in body
    # And a foreign Origin is refused outright.
    bad = TestClient(
        create_app(c2),
        base_url="https://siftar:8780",
        headers={"origin": "https://attacker.example"},
    )
    assert bad.post("/api/auth/reset/request", json={"email": OWNER}).json() == {
        "error": "bad_origin"
    }


def test_links_expire_and_are_capped(site, conn):
    http, _ = site
    _setup_with_email(http)
    for _ in range(store.RESET_LIVE_MAX + 2):
        http.post("/api/auth/reset/request", json={"email": OWNER})
    assert len(FakeSMTP.sent) == store.RESET_LIVE_MAX
    token = _link_token()
    with tx(conn):
        conn.execute("UPDATE auth_reset_tokens SET expires_at = '2000-01-01T00:00:00+00:00'")
    r = http.post("/api/auth/reset/finish", json={"token": token, "password": NEWPW})
    assert r.json() == {"error": "reset_link_expired"}


def test_requests_count_towards_lockout(site, conn):
    http, _ = site
    _setup_with_email(http)
    for _ in range(store.FAIL_LIMIT):
        http.post("/api/auth/reset/request", json={"email": "x@example.org"})
    r = http.post("/api/auth/reset/request", json={"email": OWNER})
    assert r.status_code == 429 and FakeSMTP.sent == []


def test_finished_reset_clears_failures(site, conn):
    http, _ = site
    _setup_with_email(http)
    http.post("/api/auth/reset/request", json={"email": OWNER})
    assert (
        store.locked_out(conn) is False
        and conn.execute("SELECT COUNT(*) FROM auth_failures").fetchone()[0] == 1
    )
    http.post("/api/auth/reset/finish", json={"token": _link_token(), "password": NEWPW})
    assert conn.execute("SELECT COUNT(*) FROM auth_failures").fetchone()[0] == 0


def test_mail_failure_gives_the_same_answer(site, conn):
    http, _ = site
    _setup_with_email(http)
    FakeSMTP.fail = True
    r = http.post("/api/auth/reset/request", json={"email": OWNER})
    assert r.status_code == 202 and r.json() == {"sent": True}


# -- the email address and the test mail -------------------------------------------


def test_email_and_test_mail(site, conn):
    http, _ = site
    _setup_with_email(http)
    assert http.get("/api/auth/mail").json() == {
        "configured": True,
        "public_url_set": True,
        "email_set": True,
    }
    assert http.post("/api/auth/email", json={"email": "x@example.org"}).json() == {
        "error": "password_needed"
    }
    r = http.post("/api/auth/email", json={"password": PW, "email": "bad\nBcc: x@y.org"})
    assert r.json() == {"error": "bad_email"}
    r = http.post("/api/auth/mail/test", json={"password": PW})
    assert r.json() == {"sent": True} and FakeSMTP.sent[-1]["Subject"] == mail.TEST_SUBJECT
    FakeSMTP.fail = True
    assert http.post("/api/auth/mail/test", json={"password": PW}).json() == {
        "error": "mail_failed"
    }
    assert http.post("/api/auth/email", json={"password": PW, "email": ""}).json() == {
        "email_set": False
    }
    assert http.post("/api/auth/mail/test", json={"password": PW}).json() == {"error": "no_email"}


# -- privacy ------------------------------------------------------------------------


def test_address_never_reaches_logs_audit_or_errors(site, logbuf):
    http, c2 = site
    bodies = []
    r = http.post(
        "/api/auth/setup", json={"username": "owner", "password": PW, "email": "bad canary 5e1d"}
    )
    bodies.append(r.text)
    _setup_with_email(http)
    for e in (OWNER, "other-canary-5e1d@example.org"):
        bodies.append(http.post("/api/auth/reset/request", json={"email": e}).text)
    FakeSMTP.fail = True
    bodies.append(http.post("/api/auth/reset/request", json={"email": OWNER}).text)
    bodies.append(http.post("/api/auth/mail/test", json={"password": PW}).text)
    bodies.append(http.get("/api/auth/mail").text)
    bodies.append(http.get("/api/auth/state").text)
    conn = connect(c2.db_path)
    migrate(conn)
    audit = json.dumps([dict(r) for r in conn.execute("SELECT * FROM audit")])
    conn.close()
    for needle in ("canary", "5e1d", "example.org"):
        assert needle not in logbuf.getvalue()
        assert needle not in audit
        assert [b for b in bodies if needle in b] == []
    assert '"event":"mail.failed"' in logbuf.getvalue()
