"""Web page sign-in: first-run setup, password, two-factor codes, recovery
codes, passkeys, sessions, origin checks, lockout and the server's reset.

Passkeys are made with a software authenticator (an ES256 key from the
``cryptography`` package), so no browser is needed.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
from contextlib import redirect_stdout

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from starlette.testclient import TestClient

from siftar import cli
from siftar.api import auth_routes
from siftar.api.app import create_app
from siftar.auth import passwords, store, totp
from siftar.auth import webauthn as wa
from siftar.config import Config
from siftar.db import connect, migrate, tx

SITE = "http://localhost"
PW = "correct horse battery"
CANARY_USER = "canary-user-7f3a"
CANARY_PW = "canary-pass-7f3a-long"
CANARY_PK = "canary-passkey-7f3a"


def _client(cfg: Config, base: str = SITE) -> TestClient:
    return TestClient(create_app(cfg), base_url=base, headers={"origin": base})


@pytest.fixture
def web(cfg, conn):
    http = _client(cfg)
    yield http
    http.close()


def _setup(http: TestClient, *, full: bool = True) -> SoftKey | None:
    """First-run setup. With ``full``, also adds a passkey, as the page makes
    you do, so the session is a full one."""
    r = http.post("/api/auth/setup", json={"username": "owner", "password": PW})
    assert r.status_code == 201, r.text
    assert r.json() == {"signed_in": False, "step": "choose"}
    if not full:
        return None
    key = SoftKey()
    _add_passkey(http, key, "Setup")
    return key


def _failures(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM auth_failures").fetchone()[0]


class SoftKey:
    """A passkey in software: what a phone or security key does."""

    def __init__(self, rp_id: str = "localhost") -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.rp_hash = hashlib.sha256(rp_id.encode()).digest()
        self.count = 0
        self.flags = 0x01 | 0x04  # user present, user verified

    def spki(self) -> bytes:
        return self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def _client_data(self, kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def create(self, begin: dict, name: str = "Laptop", origin: str = SITE) -> dict:
        cd = self._client_data("webauthn.create", begin["publicKey"]["challenge"], origin)
        attested = bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + b"\xa0"
        ad = self.rp_hash + bytes([self.flags | 0x40]) + struct.pack(">I", 0) + attested
        return {
            "challenge_id": begin["challenge_id"],
            "name": name,
            "id": wa.b64url(self.cred_id),
            "clientDataJSON": wa.b64url(cd),
            "authenticatorData": wa.b64url(ad),
            "publicKey": wa.b64url(self.spki()),
            "publicKeyAlgorithm": -7,
        }

    def get(self, begin: dict, origin: str = SITE) -> dict:
        self.count += 1
        cd = self._client_data("webauthn.get", begin["publicKey"]["challenge"], origin)
        ad = self.rp_hash + bytes([self.flags]) + struct.pack(">I", self.count)
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "challenge_id": begin["challenge_id"],
            "id": wa.b64url(self.cred_id),
            "clientDataJSON": wa.b64url(cd),
            "authenticatorData": wa.b64url(ad),
            "signature": wa.b64url(sig),
        }


def _add_passkey(http: TestClient, key: SoftKey, name: str = "Laptop") -> None:
    begin = http.post("/api/auth/passkey/register/begin", json={"password": PW}).json()
    r = http.post("/api/auth/passkey/register/finish", json=key.create(begin, name))
    assert r.status_code == 201, r.text


def _passkey_login(http: TestClient, key: SoftKey, origin: str = SITE):
    begin = http.post("/api/auth/passkey/login/begin", json={}).json()
    return http.post("/api/auth/passkey/login/finish", json=key.get(begin, origin))


def _step_passkey(http: TestClient, key: SoftKey, origin: str = SITE):
    """The passkey as the second step, after the password."""
    begin = http.post("/api/auth/login/passkey/begin", json={}).json()
    return http.post("/api/auth/login/passkey/finish", json=key.get(begin, origin))


def _turn_on_totp(http: TestClient) -> tuple[str, list[str]]:
    secret = http.post("/api/auth/totp/begin", json={"password": PW}).json()["secret"]
    r = http.post("/api/auth/totp/enable", json={"code": totp.code_at(secret, totp.current_step())})
    assert r.status_code == 200, r.text
    return secret, r.json()["recovery_codes"]


# -- pieces --------------------------------------------------------------------


def test_password_hash_never_holds_the_password():
    h = passwords.hash_password(PW)
    assert PW not in h and h.startswith("scrypt$")
    assert passwords.verify_password(PW, h)
    assert not passwords.verify_password(PW + "x", h)
    with pytest.raises(passwords.WeakPassword):
        passwords.check_policy("short")


def test_totp_matches_rfc6238_vector():
    # RFC 6238 appendix B, SHA-1, T = 59 s: 94287082 -> last six digits.
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # "12345678901234567890"
    assert totp.code_at(secret, 59 // 30) == "287082"
    step = totp.match(secret, "287082", last_step=None, now=59)
    assert step is not None
    assert totp.match(secret, "287082", last_step=step, now=59) is None  # once only


def test_dummy_hash_is_made_lazily():
    store._dummy_hash.cache_clear()
    assert store._dummy_hash.cache_info().currsize == 0
    store._dummy_hash()
    assert store._dummy_hash.cache_info().currsize == 1


# -- first-run setup -----------------------------------------------------------


def test_setup_once_then_closed(web, conn):
    st = web.get("/api/auth/state").json()
    assert st == {
        "setup": True,
        "signed_in": False,
        "step": None,
        "passkeys_possible": True,
        "reset_available": False,
    }
    assert web.get("/api/status").status_code == 401
    assert web.post("/api/auth/setup", json={"username": "o", "password": "short"}).json() == {
        "error": "weak_password"
    }
    _setup(web, full=False)
    # A password alone is not enough: the session can only add a passkey or app.
    r = web.get("/api/status")
    assert r.status_code == 401 and r.json() == {"error": "protection_needed"}
    st = web.get("/api/auth/state").json()
    assert st["signed_in"] is False and st["step"] == "choose" and st["protection"] == "none"
    before = web.cookies.get(auth_routes.COOKIE)
    _add_passkey(web, SoftKey())
    assert web.cookies.get(auth_routes.COOKIE) != before  # a new, full session
    assert web.get("/api/auth/state").json()["signed_in"] is True
    assert web.get("/api/status").status_code == 200
    again = web.post("/api/auth/setup", json={"username": "x", "password": PW + "!"})
    assert again.status_code == 409 and again.json() == {"error": "already_set_up"}
    row = conn.execute("SELECT password FROM auth_account").fetchone()
    assert PW not in row["password"]


def test_login_needs_setup_first(web):
    r = web.post("/api/auth/login", json={"username": "owner", "password": PW})
    assert r.status_code == 409 and r.json() == {"error": "setup_needed"}


def test_responses_are_not_cached(web):
    _setup(web)
    r = web.post("/api/auth/totp/begin", json={"password": PW})
    assert r.headers["cache-control"] == "no-store"
    assert web.get("/api/auth/state").headers["cache-control"] == "no-store"


# -- password sign-in, sessions, sign-out --------------------------------------


def test_login_logout_and_cookie(web, cfg):
    key = _setup(web)
    web.post("/api/auth/logout")
    assert web.get("/api/status").status_code == 401
    bad = web.post("/api/auth/login", json={"username": "owner", "password": "nope nope nope"})
    assert bad.status_code == 401 and bad.json() == {"error": "wrong_sign_in"}
    wrong_user = web.post("/api/auth/login", json={"username": "other", "password": PW})
    assert wrong_user.json() == {"error": "wrong_sign_in"}
    ok = web.post("/api/auth/login", json={"username": "owner", "password": PW})
    assert ok.json() == {"signed_in": False, "step": "second", "methods": ["passkey"]}
    cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert "secure" not in cookie  # plain http on localhost
    assert web.get("/api/status").status_code == 401  # the password alone isn't enough
    assert _step_passkey(web, key).json() == {"signed_in": True}
    assert web.get("/api/status").status_code == 200


def test_cookie_is_secure_on_https(cfg, conn):
    raw = cfg.model_dump(mode="json")
    raw["api"]["public_url"] = "https://siftar.example.org"
    c2 = Config.model_validate(raw)
    http = TestClient(
        create_app(c2), base_url="http://siftar:8780", headers={"origin": c2.api.public_url}
    )
    r = http.post("/api/auth/setup", json={"username": "owner", "password": PW})
    assert r.status_code == 201
    assert "secure" in r.headers["set-cookie"].lower()


def test_session_token_is_stored_hashed(web, conn):
    _setup(web)
    token = web.cookies.get(auth_routes.COOKIE)
    ids = [r["id"] for r in conn.execute("SELECT id FROM auth_sessions")]
    assert token not in ids and hashlib.sha256(token.encode()).hexdigest() in ids


def test_lockout_after_ten_failures_and_unlock(web, conn, cfg):
    _setup(web)
    web.post("/api/auth/logout")
    for _ in range(store.FAIL_LIMIT):
        web.post("/api/auth/login", json={"username": "owner", "password": "wrong wrong wrong"})
    r = web.post("/api/auth/login", json={"username": "owner", "password": PW})
    assert r.status_code == 429 and r.json() == {"error": "too_many_attempts"}
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli.main(["--config", str(_write_cfg(cfg)), "auth", "unlock"]) == 0
    assert json.loads(buf.getvalue()) == {"unlocked": True}
    r = web.post("/api/auth/login", json={"username": "owner", "password": PW})
    assert r.json()["step"] == "second"


# -- two-factor ----------------------------------------------------------------


def test_totp_login_and_new_token_after_code(web, conn):
    _setup(web)
    secret, codes = _turn_on_totp(web)
    assert len(codes) == store.RECOVERY_CODES
    web.post("/api/auth/logout")
    r = web.post("/api/auth/login", json={"username": "owner", "password": PW})
    assert r.json() == {"signed_in": False, "step": "second", "methods": ["app", "passkey"]}
    pending = web.cookies.get(auth_routes.COOKIE)
    assert web.get("/api/status").status_code == 401  # a password alone isn't enough
    assert web.post("/api/auth/login/totp", json={"code": "000000"}).json() == {
        "error": "wrong_code"
    }
    # The code used to turn it on can't be used again; pretend it was a while ago.
    with tx(conn):
        conn.execute("UPDATE auth_totp SET last_step = last_step - 5")
    r = web.post("/api/auth/login/totp", json={"code": totp.code_at(secret, totp.current_step())})
    assert r.json() == {"signed_in": True}
    full = web.cookies.get(auth_routes.COOKIE)
    assert full != pending
    pending_id = hashlib.sha256(pending.encode()).hexdigest()
    assert (
        conn.execute("SELECT 1 FROM auth_sessions WHERE id = ?", (pending_id,)).fetchone() is None
    )
    assert web.get("/api/status").status_code == 200


def test_recovery_code_works_once(web):
    _setup(web)
    _, codes = _turn_on_totp(web)
    for expect in ({"signed_in": True, "recovery_codes_left": 9}, {"error": "wrong_code"}):
        web.post("/api/auth/logout")
        web.post("/api/auth/login", json={"username": "owner", "password": PW})
        assert web.post("/api/auth/login/totp", json={"code": codes[0]}).json() == expect


def test_code_step_needs_the_password_step(web):
    _setup(web)
    _turn_on_totp(web)
    web.post("/api/auth/logout")
    r = web.post("/api/auth/login/totp", json={"code": "123456"})
    assert r.status_code == 401 and r.json() == {"error": "start_again"}


# -- re-checking the password ----------------------------------------------------


@pytest.mark.parametrize("path", ["/api/auth/totp/begin", "/api/auth/passkey/register/begin"])
def test_adding_a_method_always_needs_the_password(web, conn, path):
    _setup(web)
    assert web.post(path, json={}).json() == {"error": "password_needed"}
    before = _failures(conn)
    r = web.post(path, json={"password": "not the password"})
    assert r.status_code == 403 and r.json() == {"error": "wrong_password"}
    assert _failures(conn) == before + 1
    assert web.post(path, json={"password": PW}).status_code == 200


def test_require_password_refuses_inside_a_transaction(conn):
    store.create_account(conn, "owner", PW)
    with tx(conn), pytest.raises(RuntimeError):
        store.require_password(conn, PW)
    store.require_password(conn, PW)
    with pytest.raises(store.AuthRefused) as exc:
        store.require_password(conn, "nope")
    assert exc.value.code == "wrong_password"
    assert _failures(conn) == 1


# -- passkeys ------------------------------------------------------------------


def test_passkey_register_and_login(web, conn):
    _setup(web)
    key = SoftKey()
    _add_passkey(web, key)
    web.post("/api/auth/logout")
    r = _passkey_login(web, key)
    assert r.json() == {"signed_in": True}, r.text
    assert web.get("/api/status").status_code == 200
    # A replayed answer is refused (the challenge is gone).
    begin = web.post("/api/auth/passkey/login/begin", json={}).json()
    answer = key.get(begin)
    assert web.post("/api/auth/passkey/login/finish", json=answer).status_code == 200
    again = web.post("/api/auth/passkey/login/finish", json=answer)
    assert again.json() == {"error": "challenge_expired"}


def test_passkey_checks(web):
    _setup(web)
    key = SoftKey()
    _add_passkey(web, key)
    # Same passkey twice.
    begin = web.post("/api/auth/passkey/register/begin", json={"password": PW}).json()
    assert wa.b64url(key.cred_id) in [c["id"] for c in begin["publicKey"]["excludeCredentials"]]
    dup = web.post("/api/auth/passkey/register/finish", json=key.create(begin))
    assert dup.json() == {"error": "passkey_exists"}
    web.post("/api/auth/logout")
    # A passkey for another site.
    other = SoftKey("evil.example")
    other.cred_id = key.cred_id
    other.key = key.key
    begin = web.post("/api/auth/passkey/login/begin", json={}).json()
    assert web.post("/api/auth/passkey/login/finish", json=other.get(begin)).json() == {
        "error": "wrong_site"
    }
    # No fingerprint, face or PIN.
    key.flags = 0x01
    assert _passkey_login(web, key).json() == {"error": "not_verified"}
    key.flags = 0x05
    # A counter that goes back means a copied passkey.
    assert _passkey_login(web, key).status_code == 200
    key.count = 0
    assert _passkey_login(web, key).json() == {"error": "counter_went_back"}
    # An unknown passkey.
    assert _passkey_login(web, SoftKey()).json() == {"error": "unknown_passkey"}


def test_passkey_login_works_during_lockout(web, conn):
    _setup(web)
    key = SoftKey()
    _add_passkey(web, key)
    web.post("/api/auth/logout")
    for _ in range(store.FAIL_LIMIT):
        web.post("/api/auth/login", json={"username": "owner", "password": "guess guess guess"})
    assert store.locked_out(conn)
    assert _passkey_login(web, key).json() == {"signed_in": True}
    assert not store.locked_out(conn)


def test_password_only_account_gets_no_full_session(web, conn):
    _setup(web, full=False)
    web.post("/api/auth/logout")
    r = web.post("/api/auth/login", json={"username": "owner", "password": PW})
    assert r.json() == {"signed_in": False, "step": "choose"}
    for path in ("/api/status", "/api/jobs", "/api/rules"):
        assert web.get(path).json() == {"error": "protection_needed"}
    # Adding the app turns it into a full session.
    secret = web.post("/api/auth/totp/begin", json={"password": PW}).json()["secret"]
    r = web.post("/api/auth/totp/enable", json={"code": totp.code_at(secret, totp.current_step())})
    assert r.json()["signed_in"] is True and len(r.json()["recovery_codes"]) == 10
    assert web.get("/api/status").status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 1


def test_passkey_only_account_needs_the_passkey_after_the_password(web, conn):
    key = _setup(web)
    web.post("/api/auth/logout")
    web.post("/api/auth/login", json={"username": "owner", "password": PW})
    assert web.get("/api/auth/state").json()["methods"] == ["passkey"]
    for path in ("/api/status", "/api/jobs", "/api/rules"):
        assert web.get(path).status_code == 401
    # A code can't stand in for it (there is no app).
    assert web.post("/api/auth/login/totp", json={"code": "123456"}).json() == {
        "error": "wrong_code"
    }
    pending = web.cookies.get(auth_routes.COOKIE)
    assert _step_passkey(web, key).json() == {"signed_in": True}
    assert web.cookies.get(auth_routes.COOKIE) != pending
    assert web.get("/api/status").status_code == 200


def test_passkey_step_challenges_stay_with_their_session(web, cfg):
    key = _setup(web)
    web.post("/api/auth/logout")
    web.post("/api/auth/login", json={"username": "owner", "password": PW})
    step = web.post("/api/auth/login/passkey/begin", json={}).json()
    # Not usable on the passwordless route...
    r = web.post("/api/auth/passkey/login/finish", json=key.get(step))
    assert r.json() == {"error": "challenge_expired"}
    # ...nor a passwordless challenge on the step route...
    login = web.post("/api/auth/passkey/login/begin", json={}).json()
    r = web.post("/api/auth/login/passkey/finish", json=key.get(login))
    assert r.json() == {"error": "challenge_expired"}
    # ...nor from another pending session.
    step = web.post("/api/auth/login/passkey/begin", json={}).json()
    other = _client(cfg)
    other.post("/api/auth/login", json={"username": "owner", "password": PW})
    r = other.post("/api/auth/login/passkey/finish", json=key.get(step))
    assert r.json() == {"error": "challenge_expired"}
    # And the step needs a password first.
    fresh = _client(cfg)
    assert fresh.post("/api/auth/login/passkey/begin", json={}).json() == {"error": "start_again"}


def test_state_says_which_second_check_is_set_up(web):
    _setup(web, full=False)
    assert web.get("/api/auth/state").json()["protection"] == "none"
    _add_passkey(web, SoftKey())
    assert web.get("/api/auth/state").json()["protection"] == "passkey"
    _turn_on_totp(web)
    assert web.get("/api/auth/state").json()["protection"] == "both"
    web.post("/api/auth/logout")
    assert "protection" not in web.get("/api/auth/state").json()


def test_passkey_skips_the_code_step(web):
    _setup(web)
    key = SoftKey()
    _add_passkey(web, key)
    _turn_on_totp(web)
    web.post("/api/auth/logout")
    assert _passkey_login(web, key).json() == {"signed_in": True}


# -- origin checks and reverse proxies -------------------------------------------


def test_origin_must_match_host(cfg, conn):
    http = TestClient(create_app(cfg), base_url=SITE, headers={"origin": "http://evil.example"})
    r = http.post("/api/auth/setup", json={"username": "owner", "password": PW})
    assert r.status_code == 403 and r.json() == {"error": "bad_origin"}
    # Scheme isn't compared (behind a proxy the app sees plain http).
    http2 = TestClient(create_app(cfg), base_url=SITE, headers={"origin": "https://localhost"})
    assert http2.post("/api/auth/setup", json={"username": "o", "password": PW}).status_code == 201


def test_public_url_sets_origin_and_passkey_site(cfg, conn):
    raw = cfg.model_dump(mode="json")
    raw["api"]["public_url"] = "https://Siftar.Example.org/"
    c2 = Config.model_validate(raw)
    assert c2.api.public_url == "https://siftar.example.org"
    inside = "http://siftar:8780"  # what the proxy passes on
    # (https here only so the test client sends back the Secure cookie.)
    http = TestClient(
        create_app(c2), base_url="https://siftar:8780", headers={"origin": c2.api.public_url}
    )
    st = http.get("/api/auth/state").json()
    assert st["passkeys_possible"] is True
    _setup(http, full=False)
    begin = http.post("/api/auth/passkey/register/begin", json={"password": PW}).json()
    assert begin["publicKey"]["rp"]["id"] == "siftar.example.org"
    key = SoftKey("siftar.example.org")
    r = http.post(
        "/api/auth/passkey/register/finish", json=key.create(begin, origin=c2.api.public_url)
    )
    assert r.status_code == 201, r.text
    # The inside address is refused as an origin once public_url is set.
    bad = TestClient(create_app(c2), base_url=inside, headers={"origin": inside})
    assert bad.post("/api/auth/logout").json() == {"error": "bad_origin"}


@pytest.mark.parametrize("url", ["ftp://x.org", "https://x.org/siftar", "https://u:p@x.org"])
def test_public_url_must_be_a_bare_address(cfg, url):
    raw = cfg.model_dump(mode="json")
    raw["api"]["public_url"] = url
    with pytest.raises(ValueError):
        Config.model_validate(raw)


# -- the server's reset ----------------------------------------------------------


def _write_cfg(cfg: Config):
    p = cfg.siftar.data_dir / "siftar.toml"
    p.write_text(
        f'[siftar]\ndata_dir = "{cfg.siftar.data_dir}"\nsecrets_dir = "{cfg.siftar.secrets_dir}"\n'
    )
    return p


def test_cli_reset_reopens_setup(web, cfg, conn):
    _setup(web)
    _add_passkey(web, SoftKey())
    path = _write_cfg(cfg)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli.main(["--config", str(path), "auth", "reset"]) == 2
        assert store.has_account(conn)
        assert cli.main(["--config", str(path), "auth", "reset", "--yes"]) == 0
    assert not store.has_account(conn)
    assert conn.execute("SELECT COUNT(*) FROM auth_passkeys").fetchone()[0] == 0
    assert web.get("/api/status").status_code == 401  # old sessions are gone
    assert web.get("/api/auth/state").json()["setup"] is True
    assert (
        conn.execute("SELECT action FROM audit WHERE actor = 'cli'").fetchone()[0] == "auth.reset"
    )


# -- privacy -----------------------------------------------------------------------


def test_sign_in_secrets_never_reach_logs_audit_or_errors(cfg, logbuf):
    http = _client(cfg)
    bodies: list[str] = []

    def post(path, body):
        r = http.post(path, json=body)
        bodies.append(r.text)
        return r

    post("/api/auth/setup", {"username": CANARY_USER, "password": "canary7f3a"})
    post("/api/auth/setup", {"username": CANARY_USER, "password": CANARY_PW})
    # The two answers that may hold the username, both for the signed-in
    # owner's own device: the authenticator app's QR link and the passkey
    # request (apps and browsers show it as the account name).
    secret = http.post("/api/auth/totp/begin", json={"password": CANARY_PW}).json()["secret"]
    post("/api/auth/totp/enable", {"code": "canary"})
    post("/api/auth/totp/enable", {"code": totp.code_at(secret, totp.current_step())})
    begin = http.post("/api/auth/passkey/register/begin", json={"password": CANARY_PW}).json()
    post("/api/auth/passkey/register/finish", SoftKey().create(begin, CANARY_PK))
    post("/api/auth/passkey/register/finish", {**SoftKey().create(begin), "name": CANARY_PK})
    http.post("/api/auth/logout")
    post("/api/auth/login", {"username": CANARY_USER, "password": CANARY_PW + "-wrong"})
    post("/api/auth/login", {"username": CANARY_USER, "password": CANARY_PW})
    post("/api/auth/login/totp", {"code": "canary-code-7f3a"})
    post("/api/auth/totp/begin", {"password": "canary-wrong-7f3a"})
    http.close()

    conn = connect(cfg.db_path)
    migrate(conn)
    audit = json.dumps([dict(r) for r in conn.execute("SELECT * FROM audit")])
    conn.close()
    for needle in ("canary", "7f3a"):
        assert needle not in logbuf.getvalue()
        assert needle not in audit
        assert [b for b in bodies if needle in b] == []
    assert secret not in logbuf.getvalue() and secret not in audit
