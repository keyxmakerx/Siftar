"""Settings > Security: change the password, turn two-factor off, make new
recovery codes, rename and remove passkeys, sign out other sessions."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from siftar.api.app import create_app
from siftar.auth import store, totp
from siftar.db import tx

PW = "correct horse battery"
NEW_PW = "another long passphrase"


def _app(cfg):
    return create_app(cfg)  # sessions only: no admin key


@pytest.fixture
def acct(cfg, conn):
    store.create_account(conn, "owner", PW)
    with tx(conn):
        mine = store.new_session(conn, "full")
        other1 = store.new_session(conn, "full")
        other2 = store.new_session(conn, "full")
    app = _app(cfg)
    http = TestClient(app, cookies={"siftar_session": mine})
    yield http, conn, mine, (other1, other2)
    http.close()


def _audit(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT action FROM audit ORDER BY id")]


def _turn_on_totp(conn) -> tuple[str, list[str]]:
    with tx(conn):
        secret = store.totp_begin(conn)
        codes = store.totp_enable(conn, totp.code_at(secret, totp.current_step()))
    return secret, codes


def _fresh_code(conn, secret: str) -> str:
    # The step after the one last used, so the replay guard lets it through.
    last = conn.execute("SELECT last_step FROM auth_totp").fetchone()[0]
    return totp.code_at(secret, max(totp.current_step(), (last or 0) + 1))


def test_needs_a_session(cfg, acct):
    _, conn, *_ = acct
    with TestClient(_app(cfg)) as anon:
        assert anon.get("/api/auth/security").status_code == 401
        r = anon.post("/api/auth/sessions/revoke", json={"password": PW})
        assert r.status_code == 401
    assert store.summary(conn)["sessions"] == 3


def test_security_summary_has_no_secrets(acct):
    http, conn, _, _ = acct
    secret, codes = _turn_on_totp(conn)
    r = http.get("/api/auth/security")
    assert r.status_code == 200
    body = r.json()
    assert body["two_factor"]["on"] is True
    assert body["recovery_codes_left"] == 10
    assert body["sessions"]["others"] == 2
    assert body["passkeys"] == []
    text = r.text
    for s in (PW, secret, *codes, *(c.replace("-", "") for c in codes)):
        assert s not in text
    row = store.account(conn)
    assert "scrypt$" not in text and row["password"] not in text


def test_change_password_signs_out_others(acct, logbuf):
    http, conn, mine, others = acct
    r = http.post("/api/auth/password", json={"current": PW, "new": NEW_PW})
    assert r.status_code == 200, r.text
    assert r.json() == {"changed": True, "signed_out": 2}
    assert store.check_password(conn, NEW_PW)
    assert not store.check_password(conn, PW)
    # This browser stays signed in, on a new token; the old one is gone.
    assert store.session(conn, mine) is None
    assert all(store.session(conn, t) is None for t in others)
    new = r.cookies.get("siftar_session")
    assert new and new != mine and store.session(conn, new) is not None
    assert "httponly" in r.headers["set-cookie"].lower()
    assert http.get("/api/auth/security").status_code == 200
    assert _audit(conn) == ["auth.password_changed"]
    # Only an scrypt hash is stored; nothing typed reaches the log.
    assert store.account(conn)["password"].startswith("scrypt$")
    log = logbuf.getvalue()
    assert PW not in log and NEW_PW not in log
    assert '"event":"auth.account_changed"' in log


@pytest.mark.parametrize(
    ("body", "code", "status"),
    [
        ({"current": "wrong password here", "new": NEW_PW}, "wrong_password", 403),
        ({"current": PW, "new": "short"}, "weak_password", 422),
        ({"current": PW, "new": PW}, "same_password", 422),
    ],
)
def test_change_password_refused(acct, body, code, status):
    http, conn, _, others = acct
    r = http.post("/api/auth/password", json=body)
    assert (r.status_code, r.json()["error"]) == (status, code)
    assert store.check_password(conn, PW)
    assert all(store.session(conn, t) is not None for t in others)
    assert _audit(conn) == []


def test_refusal_never_echoes_what_was_typed(acct):
    http, *_ = acct
    r = http.post("/api/auth/password", json={"current": PW, "new": 12345, "extra": "x"})
    assert r.status_code == 422
    assert PW not in r.text and "12345" not in r.text


def test_wrong_passwords_lock_out(acct):
    http, conn, _, _ = acct
    for _ in range(store.FAIL_LIMIT):
        r = http.post("/api/auth/sessions/revoke", json={"password": "not the password"})
        assert r.json()["error"] == "wrong_password"
    # Locked: even the right password is refused for now, and nothing changes.
    r = http.post("/api/auth/sessions/revoke", json={"password": PW})
    assert (r.status_code, r.json()["error"]) == (429, "too_many_attempts")
    assert store.summary(conn)["sessions"] == 3


def test_turn_off_two_factor_needs_password_and_code(acct):
    http, conn, _, _ = acct
    secret, _codes = _turn_on_totp(conn)
    _add_passkey(conn, "Laptop", 1)
    r = http.post("/api/auth/totp/disable", json={"password": PW, "code": "000000"})
    assert r.json()["error"] == "wrong_code"
    r = http.post("/api/auth/totp/disable", json={"password": PW})
    assert r.json()["error"] == "wrong_code"
    assert store.totp_enabled(conn)
    r = http.post(
        "/api/auth/totp/disable", json={"password": PW, "code": _fresh_code(conn, secret)}
    )
    assert r.status_code == 200, r.text
    assert not store.totp_enabled(conn)
    assert store.recovery_codes_left(conn) == 0
    assert _audit(conn) == ["auth.totp_off"]
    r = http.post("/api/auth/totp/disable", json={"password": PW, "code": "123456"})
    assert (r.status_code, r.json()["error"]) == (409, "totp_off")


def test_turn_off_two_factor_with_a_recovery_code(acct):
    http, conn, _, _ = acct
    _, codes = _turn_on_totp(conn)
    _add_passkey(conn, "Laptop", 1)
    r = http.post("/api/auth/totp/disable", json={"password": PW, "code": codes[3]})
    assert r.status_code == 200
    assert not store.totp_enabled(conn)


def test_a_used_code_does_not_work_twice(acct):
    http, conn, _, _ = acct
    secret, codes = _turn_on_totp(conn)
    code = _fresh_code(conn, secret)
    r = http.post("/api/auth/recovery-codes", json={"password": PW, "code": code})
    assert r.status_code == 200
    r = http.post("/api/auth/recovery-codes", json={"password": PW, "code": code})
    assert r.json()["error"] == "wrong_code"


def test_new_recovery_codes_replace_the_old(acct):
    http, conn, _, _ = acct
    _, old = _turn_on_totp(conn)
    assert store.recovery_code_use(conn, old[0])
    assert store.recovery_codes_left(conn) == 9
    r = http.post("/api/auth/recovery-codes", json={"password": PW, "code": old[1]})
    assert r.status_code == 200, r.text
    new = r.json()["codes"]
    assert len(new) == 10 and not set(new) & set(old)
    assert store.recovery_codes_left(conn) == 10
    assert not store.recovery_code_use(conn, old[2])
    # Stored as hashes only.
    stored = {r[0] for r in conn.execute("SELECT code_hash FROM auth_recovery_codes")}
    assert not {c.replace("-", "") for c in new} & stored
    assert _audit(conn) == ["auth.recovery_codes_new"]


def test_wrong_code_spends_no_recovery_code(acct):
    http, conn, _, _ = acct
    _turn_on_totp(conn)
    r = http.post(
        "/api/auth/recovery-codes", json={"password": "wrong password!!", "code": "abcde-fghjk"}
    )
    assert r.json()["error"] == "wrong_password"
    assert store.recovery_codes_left(conn) == 10


def _add_passkey(conn, name: str, n: int) -> int:
    with tx(conn):
        return store.passkey_add(
            conn, name=name, cred_id=bytes([n]) * 16, public_key=b"k", alg=-7, sign_count=0
        )


def test_rename_and_remove_passkeys(acct):
    http, conn, _, _ = acct
    a = _add_passkey(conn, "Laptop", 1)
    b = _add_passkey(conn, "Phone", 2)
    r = http.post(f"/api/auth/passkey/{a}/rename", json={"name": "Work laptop"})
    assert r.status_code == 200
    r = http.post(f"/api/auth/passkey/{a}/rename", json={"name": " "})
    assert (r.status_code, r.json()["error"]) == (422, "bad_name")
    assert [p["name"] for p in store.passkeys_list(conn)] == ["Work laptop", "Phone"]
    r = http.post(f"/api/auth/passkey/{b}/delete", json={"password": "wrong password!!"})
    assert r.json()["error"] == "wrong_password"
    r = http.post(f"/api/auth/passkey/{b}/delete", json={"password": PW})
    assert r.status_code == 200
    assert [p["id"] for p in store.passkeys_list(conn)] == [a]
    assert http.post("/api/auth/passkey/999/delete", json={"password": PW}).status_code == 404
    assert http.post("/api/auth/passkey/999/rename", json={"name": "x"}).status_code == 404
    assert _audit(conn) == ["auth.passkey_renamed", "auth.passkey_removed"]
    shown = http.get("/api/auth/security").json()["passkeys"]
    assert [(p["id"], p["name"]) for p in shown] == [(a, "Work laptop")]


def test_sign_out_other_sessions(acct):
    http, conn, mine, others = acct
    r = http.post("/api/auth/sessions/revoke", json={"password": PW})
    assert r.json() == {"signed_out": 2}
    assert store.session(conn, mine) is not None
    assert all(store.session(conn, t) is None for t in others)
    assert http.get("/api/auth/security").json()["sessions"]["others"] == 0
    assert _audit(conn) == ["auth.sessions_revoked"]


ENDPOINTS = [
    ("/api/auth/password", lambda pw: {"current": pw, "new": NEW_PW}),
    ("/api/auth/totp/disable", lambda pw: {"password": pw, "code": "123456"}),
    ("/api/auth/recovery-codes", lambda pw: {"password": pw, "code": "123456"}),
    ("/api/auth/passkey/{pk}/delete", lambda pw: {"password": pw}),
    ("/api/auth/sessions/revoke", lambda pw: {"password": pw}),
]


@pytest.mark.parametrize(("path", "make"), ENDPOINTS)
def test_every_wrong_password_counts_towards_the_lockout(acct, path, make):
    http, conn, _, _ = acct
    _turn_on_totp(conn)
    pk = _add_passkey(conn, "Laptop", 1)
    url = path.format(pk=pk)
    for i in range(store.FAIL_LIMIT):
        r = http.post(url, json=make("not the password"))
        assert (r.status_code, r.json()["error"]) == (403, "wrong_password"), i
    assert store.locked_out(conn)
    r = http.post(url, json=make(PW))
    assert (r.status_code, r.json()["error"]) == (429, "too_many_attempts")
    assert _audit(conn) == []


def test_wrong_codes_count_towards_the_lockout(acct):
    http, conn, _, _ = acct
    _turn_on_totp(conn)
    _add_passkey(conn, "Laptop", 1)
    for _ in range(store.FAIL_LIMIT):
        r = http.post("/api/auth/totp/disable", json={"password": PW, "code": "000000"})
        assert r.json()["error"] == "wrong_code"
    assert store.locked_out(conn)
    assert store.totp_enabled(conn)


CANARY_PW = "CANARYPASSWORD-7d1f-long"
CANARY_NAME = "CANARYPASSKEY-55aa"


def test_canaries_never_reach_logs_audit_or_errors(cfg, conn, logbuf):
    store.create_account(conn, "owner", CANARY_PW)
    with tx(conn):
        mine = store.new_session(conn, "full")
        store.new_session(conn, "full")
    secret, codes = _turn_on_totp(conn)
    pk = _add_passkey(conn, "Laptop", 1)
    app = _app(cfg)
    bodies: list[str] = []
    with TestClient(app, cookies={"siftar_session": mine}) as http:

        def post(url, body):
            r = http.post(url, json=body)
            if r.status_code >= 400:
                bodies.append(r.text)
            return r

        bad_code = _fresh_code(conn, secret)[::-1]
        post("/api/auth/password", {"current": CANARY_PW + "x", "new": CANARY_PW + "y"})
        post("/api/auth/password", {"current": CANARY_PW, "new": "short"})
        post("/api/auth/totp/disable", {"password": CANARY_PW, "code": bad_code})
        post("/api/auth/recovery-codes", {"password": CANARY_PW, "code": codes[0] + "zz"})
        post(f"/api/auth/passkey/{pk}/rename", {"name": CANARY_NAME * 10})
        post(f"/api/auth/passkey/{pk}/rename", {"name": CANARY_NAME})
        post("/api/auth/recovery-codes", {"password": CANARY_PW, "code": codes[1]})
        post(f"/api/auth/passkey/{pk}/delete", {"password": CANARY_PW})
        post("/api/auth/sessions/revoke", {"password": CANARY_PW})
        post("/api/auth/password", {"current": CANARY_PW, "new": CANARY_PW + "-new"})
    assert len(bodies) >= 4
    audit = " ".join(r[0] for r in conn.execute("SELECT action FROM audit"))
    hay = "\n".join([logbuf.getvalue(), audit, *bodies])
    for canary in (CANARY_PW, CANARY_NAME, secret, bad_code, *codes):
        assert canary not in hay
    assert "CANARY" not in hay


def test_answers_are_never_cached(acct):
    http, conn, _, _ = acct
    _turn_on_totp(conn)
    assert http.get("/api/auth/security").headers["cache-control"] == "no-store"
    r = http.post("/api/auth/recovery-codes", json={"password": PW, "code": "nope"})
    assert r.headers["cache-control"] == "no-store"


def test_missing_password_is_refused(acct):
    http, conn, _, _ = acct
    r = http.post("/api/auth/sessions/revoke", json={"password": ""})
    assert r.json()["error"] == "password_needed"
    assert store.summary(conn)["sessions"] == 3


def test_admin_key_alone_cannot_change_the_account(cfg, acct):
    _, conn, _, _ = acct
    key = "k" * 24
    with TestClient(create_app(cfg, admin_key=key)) as bot:
        h = {"authorization": f"Bearer {key}"}
        r = bot.post("/api/auth/sessions/revoke", json={"password": PW}, headers=h)
        assert r.status_code == 401
    assert store.summary(conn)["sessions"] == 3


def test_other_sites_cannot_post(acct):
    http, conn, _, _ = acct
    r = http.post(
        "/api/auth/sessions/revoke",
        json={"password": PW},
        headers={"origin": "https://elsewhere.example"},
    )
    assert r.status_code == 403
    assert store.summary(conn)["sessions"] == 3


def test_the_last_passkey_stays_while_the_app_is_off(acct):
    http, conn, _, _ = acct
    a = _add_passkey(conn, "Laptop", 1)
    b = _add_passkey(conn, "Phone", 2)
    assert http.post(f"/api/auth/passkey/{a}/delete", json={"password": PW}).status_code == 200
    r = http.post(f"/api/auth/passkey/{b}/delete", json={"password": PW})
    assert (r.status_code, r.json()["error"]) == (409, "last_factor")
    assert [p["id"] for p in store.passkeys_list(conn)] == [b]
    # Refused before the password is checked, so it costs no try.
    r = http.post(f"/api/auth/passkey/{b}/delete", json={"password": "not the password"})
    assert r.json()["error"] == "last_factor"
    assert conn.execute("SELECT COUNT(*) FROM auth_failures").fetchone()[0] == 0
    # With the app on, the last passkey can go.
    _turn_on_totp(conn)
    assert http.post(f"/api/auth/passkey/{b}/delete", json={"password": PW}).status_code == 200
    assert _audit(conn) == ["auth.passkey_removed", "auth.passkey_removed"]


def test_the_app_stays_on_without_a_passkey(acct):
    http, conn, _, _ = acct
    secret, codes = _turn_on_totp(conn)
    r = http.post("/api/auth/totp/disable", json={"password": PW, "code": codes[0]})
    assert (r.status_code, r.json()["error"]) == (409, "last_factor")
    assert store.totp_enabled(conn)
    assert store.recovery_codes_left(conn) == 10  # the code wasn't spent
    assert conn.execute("SELECT COUNT(*) FROM auth_failures").fetchone()[0] == 0
    _add_passkey(conn, "Laptop", 1)
    r = http.post("/api/auth/totp/disable", json={"password": PW, "code": codes[0]})
    assert r.status_code == 200
    assert _audit(conn) == ["auth.totp_off"]
