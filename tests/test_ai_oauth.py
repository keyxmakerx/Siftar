"""AI apps that sign in: who can be linked, when, and what a token opens."""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import threading
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient
from test_ai import ALL, AUTH, PW, env  # noqa: F401 - env is a fixture
from test_api import KEY

from siftar.ai import oauth
from siftar.api.app import create_app
from siftar.auth import store as auth_store
from siftar.config import Config
from siftar.db import connect, tx

SITE = "https://siftar.example.com"
VERIFIER = "v" * 20 + "0123456789-._~" + "w" * 20
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
STATE = "state-CANARY-5b1d&x=1"


class Web:
    def __init__(self, e):
        self.e, self.conn = e, e.conn
        raw = e.cfg.model_dump(mode="json")
        raw["api"]["public_url"] = SITE
        self.cfg = Config.model_validate(raw)
        e.http = TestClient(
            create_app(self.cfg, admin_key=KEY), base_url=SITE, follow_redirects=False
        )
        self.http = e.http
        e.on()

    def connect(self, permissions=None):
        r = self.e.post(
            "/connections",
            {
                "name": "Claude app",
                "instance": "main",
                "permissions": permissions or ALL,
                "signs_in": True,
                "password": PW,
            },
            201,
        )
        assert "key" not in r
        self.cid = r["connection"]
        self.client = self.link()["client_id"]
        return self.client

    def link(self):
        conns = self.http.get("/api/ai", headers=AUTH).json()["connections"]
        return next(c["link"] for c in conns if c["id"] == self.cid)

    def ask(self, **over):
        return {
            "client_id": self.client,
            "redirect_uri": oauth.REDIRECT,
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "resource": f"{SITE}/mcp",
            "state": STATE,
            **over,
        }

    def authorize(self, **over):
        q = {k: v for k, v in self.ask(**over).items() if v is not None}
        return self.http.get("/oauth/authorize", params=q)

    def allow(self, status=200, password=PW, **over):
        r = self.http.post(
            "/api/ai/oauth/allow", headers=AUTH, json={**self.ask(**over), "password": password}
        )
        assert r.status_code == status, r.json()
        return r.json()

    def code(self):
        return query(self.allow()["go"])["code"]

    def token(self, **form):
        return self.http.post("/oauth/token", data={"client_id": self.client, **form})

    def exchange(self, code, **over):
        return self.token(
            **{
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": VERIFIER,
                "redirect_uri": oauth.REDIRECT,
                "resource": f"{SITE}/mcp",
                **over,
            }
        )

    def refresh(self, token, **over):
        return self.token(**{"grant_type": "refresh_token", "refresh_token": token, **over})

    def linked(self):
        self.connect()
        r = self.exchange(self.code())
        assert r.status_code == 200, r.json()
        return r.json()

    def again(self):
        self.e.post(f"/connections/{self.cid}/link", {"password": PW}, 200)

    def works(self, token):
        return self.e.rpc(token, "ping").status_code == 200

    def later(self, monkeypatch, **delta):
        at = oauth._now() + _dt.timedelta(**delta)
        monkeypatch.setattr(oauth, "_now", lambda: at)

    def audits(self):
        return [r["action"] for r in self.conn.execute("SELECT action FROM audit ORDER BY id")]


def query(url):
    assert url.startswith(oauth.REDIRECT + "?")
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


@pytest.fixture
def web(env):  # noqa: F811
    return Web(env)


# -- the whole way ---------------------------------------------------------------------


def test_the_whole_way_and_what_the_token_opens(web):
    web.connect()
    r = web.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    where = r.headers["www-authenticate"].split('resource_metadata="')[1].rstrip('"')
    about = web.http.get(urlsplit(where).path).json()
    assert about["resource"] == f"{SITE}/mcp" and "scopes_supported" not in about
    assert about["authorization_servers"] == [SITE]
    meta = web.http.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == SITE and meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["token_endpoint_auth_methods_supported"] == ["none"]
    assert "registration_endpoint" not in meta and "scopes_supported" not in meta

    r = web.authorize()
    assert r.status_code == 302 and r.headers["location"].startswith(f"{SITE}/link#/link/")
    packed = r.headers["location"].rsplit("/", 1)[1]
    ask = json.loads(base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)))
    assert ask == web.ask()
    look = web.http.post("/api/ai/oauth/look", headers=AUTH, json=ask).json()
    assert (look["name"], look["instance"], look["to"]) == ("Claude app", "main", "claude.ai")

    back = query(web.allow()["go"])
    assert back["state"] == STATE and back["iss"] == SITE
    r = web.exchange(back["code"])
    got = r.json()
    assert r.headers["cache-control"] == "no-store" and got["token_type"] == "Bearer"
    assert got["expires_in"] == 3600 and got["refresh_token"]
    assert web.works(got["access_token"]) and web.link()["linked"]
    assert "Siftar/Scene/Sky" in web.e.call(got["access_token"], "list_tags")["tags"]
    assert web.audits()[-2:] == ["ai.link_allowed", "ai.linked"]


def test_permissions_and_hidden_tags_hold_like_for_a_key(web):
    web.connect({**ALL, "see_counts": "denied"})
    token = web.exchange(web.code()).json()["access_token"]
    assert web.e.call(token, "count_tags")["status"] == "denied"
    web.e.post("/hidden", {"tag": "Scene/Sky"}, 200)
    assert "Siftar/Scene/Sky" not in web.e.call(token, "list_tags")["tags"]


def test_a_key_still_works_and_opens_nothing_at_the_token_address(web):
    web.connect()
    _, key = web.e.connect()
    assert web.works(key)
    assert web.refresh(key).json() == {"error": "invalid_grant"}
    assert web.exchange(key).json() == {"error": "invalid_grant"}
    r = web.http.post(
        "/oauth/token",
        headers={"authorization": f"Bearer {key}"},
        data={"grant_type": "client_credentials"},
    )
    assert r.status_code == 400 and r.json() == {"error": "unsupported_grant_type"}


def test_a_token_opens_only_mcp(web):
    got = web.linked()
    for t in (got["access_token"], got["refresh_token"]):
        r = web.http.get("/api/ai", headers={"authorization": f"Bearer {t}"})
        assert r.status_code == 401
    assert not web.works(got["refresh_token"]) and not web.works(web.client)


# -- the request ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"client_id": "siftar-" + "x" * 32},
        {"client_id": None},
        {"redirect_uri": "https://evil.example.com/cb"},
        {"redirect_uri": oauth.REDIRECT + "/"},
        {"redirect_uri": None},
    ],
)
def test_an_unknown_client_or_address_is_never_sent_anywhere(web, over):
    web.connect()
    r = web.authorize(**over)
    assert r.headers["location"] == f"{SITE}/link#/link/closed"
    ask = {k: v for k, v in web.ask(**over).items() if v is not None}
    for path in ("look", "allow", "deny"):
        r = web.http.post(
            f"/api/ai/oauth/{path}",
            headers=AUTH,
            json=ask | ({"password": PW} if path == "allow" else {}),
        )
        assert (r.status_code, r.json()) == (409, {"error": "ai_link_closed"})


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"resource": "https://other.example.com/mcp"}, "invalid_target"),
        ({"resource": f"{SITE}/mcp?x=1"}, "invalid_target"),
        ({"resource": None}, "invalid_target"),
    ],
)
def test_other_mistakes_go_back_to_the_app(web, over, error):
    web.connect()
    ask = {k: v for k, v in web.ask(**over).items() if v is not None}
    want = {"error": error, "iss": SITE, "state": STATE}
    assert query(web.authorize(**over).headers["location"]) == want
    # The page's answer is checked again from scratch, and gives no code.
    r = web.http.post("/api/ai/oauth/allow", headers=AUTH, json={**ask, "password": PW})
    assert query(r.json()["go"]) == want


def test_a_doubled_value_is_refused(web):
    web.connect()
    pairs = [*web.ask().items(), ("redirect_uri", "https://evil.example.com/")]
    r = web.http.get("/oauth/authorize", params=pairs)
    assert r.headers["location"] == f"{SITE}/link#/link/closed"


def test_saying_no_tells_the_app_and_keeps_the_window(web):
    web.connect()
    r = web.http.post("/api/ai/oauth/deny", headers=AUTH, json=web.ask())
    assert query(r.json()["go"])["error"] == "access_denied"
    assert web.link()["open_until"] and not web.link()["linked"]


def test_allow_needs_the_session_the_page_and_the_password(web):
    web.connect()
    ask = {**web.ask(), "password": PW}
    assert web.http.post("/api/ai/oauth/allow", json=ask).status_code == 401
    r = web.http.post(
        "/api/ai/oauth/allow", headers={**AUTH, "origin": "https://claude.ai"}, json=ask
    )
    assert r.json() == {"error": "bad_origin"}
    assert web.allow(401, password=None) == {"error": "password_needed"}
    assert web.allow(403, password="wrong") == {"error": "wrong_password"}
    assert web.link()["open_until"]  # none of that used the window up


def test_an_app_waiting_for_its_second_step_cannot_allow(web):
    web.connect()
    with tx(web.conn):
        half = auth_store.new_session(web.conn, "second")
    web.http.cookies.set("siftar_session", half)
    r = web.http.post("/api/ai/oauth/allow", json={**web.ask(), "password": PW})
    assert r.status_code == 401


# -- the window ----------------------------------------------------------------------------


def test_a_connection_is_linked_once_per_window(web):
    got = web.linked()
    assert web.link()["open_until"] is None
    assert web.authorize().headers["location"].endswith("/closed")
    assert web.allow(409) == {"error": "ai_link_closed"}
    assert web.e.post(f"/connections/{web.cid}/link", {}, 401) == {"error": "password_needed"}
    web.again()
    code = web.code()
    assert web.allow(409) == {"error": "ai_link_closed"}
    # The old link holds until the new one is complete.
    assert web.works(got["access_token"])
    new = web.exchange(code).json()
    assert web.works(new["access_token"]) and not web.works(got["access_token"])
    assert web.refresh(got["refresh_token"]).json() == {"error": "invalid_grant"}
    assert web.works(new["access_token"])  # an old link's token can't end the new one


def test_the_window_closes_after_an_hour(web, monkeypatch):
    web.connect()
    web.later(monkeypatch, minutes=61)
    assert web.allow(409) == {"error": "ai_link_closed"} and web.link()["open_until"] is None


def test_only_a_connection_that_signs_in_can_be_opened(web):
    cid, _ = web.e.connect()
    web.e.post(f"/connections/{cid}/link", {"password": PW}, 404)


def test_client_ids_are_long_and_random(web):
    ids = {oauth.new_client_id() for _ in range(50)}
    assert len(ids) == 50 and all(len(i.removeprefix("siftar-")) == 32 for i in ids)


# -- codes -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"code_verifier": "x" * 50},
        {"code_verifier": ""},
        {"redirect_uri": "https://claude.ai/other"},
        {"redirect_uri": ""},
        {"client_id": "siftar-other"},
        {"resource": "https://other.example.com/mcp"},
    ],
)
def test_a_code_is_bound_to_all_it_was_made_for(web, over):
    web.connect()
    code = web.code()
    r = web.exchange(code, **over)
    assert r.status_code == 400
    assert r.json()["error"] == ("invalid_target" if "resource" in over else "invalid_grant")
    assert web.exchange(code).status_code == 200  # a stranger's try didn't use it up


def test_another_connections_client_cannot_use_a_code(web):
    web.connect()
    code = web.code()
    web.connect()
    assert web.exchange(code).json() == {"error": "invalid_grant"}


def test_a_code_lasts_a_minute(web, monkeypatch):
    web.connect()
    code = web.code()
    web.later(monkeypatch, seconds=61)
    assert web.exchange(code).json() == {"error": "invalid_grant"}


def test_a_code_used_twice_ends_the_link(web):
    web.connect()
    code = web.code()
    got = web.exchange(code).json()
    assert web.exchange(code).json() == {"error": "invalid_grant"}
    assert not web.works(got["access_token"]) and not web.link()["linked"]
    assert web.refresh(got["refresh_token"]).status_code == 400
    assert "ai.link_reused" in web.audits()


# -- tokens ------------------------------------------------------------------------------------


def test_an_access_token_lasts_an_hour_and_refreshing_gives_a_new_pair(web, monkeypatch):
    got = web.linked()
    web.later(monkeypatch, minutes=61)
    r = web.e.rpc(got["access_token"], "ping")
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
    r = web.refresh(got["refresh_token"])
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json()["refresh_token"] != got["refresh_token"] and web.works(r.json()["access_token"])


def test_a_lost_answer_may_be_asked_for_once_more(web, monkeypatch):
    got = web.linked()
    a, b = web.refresh(got["refresh_token"]).json(), web.refresh(got["refresh_token"]).json()
    assert web.works(a["access_token"]) and web.works(b["access_token"])
    # A third time gives nothing, and breaks nothing: an app may refresh in parallel.
    assert web.refresh(got["refresh_token"]).json() == {"error": "invalid_grant"}
    assert web.works(a["access_token"]) and web.works(b["access_token"])
    assert web.audits()[-1] == "ai.linked"
    # The minute counts from the first use, however often it was sent since.
    web.later(monkeypatch, seconds=61)
    assert web.refresh(got["refresh_token"]).json() == {"error": "invalid_grant"}
    assert not web.works(a["access_token"]) and not web.works(b["access_token"])
    assert web.refresh(b["refresh_token"]).status_code == 400
    assert web.audits()[-1] == "ai.link_reused"


def test_an_old_refresh_token_ends_the_link(web, monkeypatch):
    got = web.linked()
    new = web.refresh(got["refresh_token"]).json()
    web.later(monkeypatch, seconds=61)
    assert web.refresh(got["refresh_token"]).json() == {"error": "invalid_grant"}
    assert not web.works(new["access_token"]) and web.audits()[-1] == "ai.link_reused"


def test_an_unused_link_ends_after_sixty_days(web, monkeypatch):
    got = web.linked()
    web.later(monkeypatch, days=59)
    got = web.refresh(got["refresh_token"]).json()
    web.later(monkeypatch, days=59)  # counted from the last use
    got = web.refresh(got["refresh_token"]).json()
    web.later(monkeypatch, days=61)
    assert web.refresh(got["refresh_token"]).json() == {"error": "invalid_grant"}


def test_three_refreshes_at_the_same_moment(web):
    got = web.linked()
    gate, out = threading.Barrier(3), []

    def go():
        conn = connect(web.cfg.db_path)
        try:
            gate.wait()
            out.append(oauth.refresh(conn, client_id=web.client, token=got["refresh_token"]))
        except oauth.TokenRefused:
            out.append(None)
        finally:
            conn.close()

    threads = [threading.Thread(target=go) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Two get a pair and the third nothing, whatever the order; both pairs work.
    pairs = [x for x in out if x]
    assert len(out) == 3 and len(pairs) == 2
    assert all(web.works(x["access_token"]) for x in pairs)


@pytest.mark.parametrize("how", ["disconnect", "off"])
def test_taking_access_away_works_at_once(web, how):
    got = web.linked()
    if how == "off":
        web.e.post("", {"on": False}, 200)
    else:
        web.e.post(f"/connections/{web.cid}/disconnect", {}, 200)
        assert web.conn.execute("SELECT COUNT(*) FROM ai_tokens").fetchone()[0] == 0
    assert not web.works(got["access_token"])
    assert web.refresh(got["refresh_token"]).status_code == (404 if how == "off" else 400)


# -- around it ---------------------------------------------------------------------------------


PATHS = (
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/oauth/authorize",
)


def test_a_sign_in_window_keeps_its_tie_to_the_app(web):
    """Only the two addresses it passes through go without the opener policy,
    and they keep every other header."""
    web.connect()
    home = web.http.get("/")
    kept = ("content-security-policy", "x-frame-options", "referrer-policy")
    for r in (web.authorize(), web.authorize(client_id="siftar-unknown"), web.http.get("/link")):
        assert "cross-origin-opener-policy" not in r.headers
        assert r.headers["cache-control"] == "no-store"
        assert all(r.headers[k] == home.headers[k] for k in kept)
    assert web.http.get("/link").text == home.text
    others = (
        "/",
        "/index.html",
        "/link/",
        "/link/x",
        "/app.js",
        "/oauth/token",
        "/api/ai",
        PATHS[0],
    )
    for path in others:
        assert web.http.get(path).headers["cross-origin-opener-policy"] == "same-origin", path


def test_nothing_is_there_while_ai_access_is_off(web):
    web.e.post("", {"on": False}, 200)
    assert all(web.http.get(p).status_code == 404 for p in PATHS)
    assert web.http.post("/oauth/token", data={}).status_code == 404


@pytest.mark.parametrize("url", [None, "http://siftar.example.com"])
def test_it_needs_an_https_address(web, url):
    raw = web.cfg.model_dump(mode="json")
    raw["api"]["public_url"] = url
    http = TestClient(create_app(Config.model_validate(raw), admin_key=KEY))
    assert all(http.get(p).status_code == 404 for p in PATHS)
    assert not http.get("/api/ai", headers=AUTH).json()["can_sign_in"]
    body = {"name": "x", "instance": "main", "permissions": ALL, "signs_in": True, "password": PW}
    r = http.post("/api/ai/connections", headers=AUTH, json=body)
    assert (r.status_code, r.json()) == (409, {"error": "ai_needs_https"})
    r = http.post("/mcp", json={})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


def test_wrong_tries_are_slowed_but_never_lock_a_right_one_out(web):
    got = web.linked()
    codes = {web.refresh("siftar_rt_wrong").status_code for _ in range(40)}
    assert codes == {400, 429}
    assert web.authorize(client_id="nobody").status_code == 429
    assert web.refresh(got["refresh_token"]).status_code == 200


def test_the_token_address_takes_forms_only(web):
    web.connect()
    assert web.http.post("/oauth/token", json={"grant_type": "x"}).status_code == 400
    r = web.http.post(
        "/oauth/token",
        headers={"content-type": "application/x-www-form-urlencoded"},
        content="grant_type=refresh_token&grant_type=authorization_code",
    )
    assert r.json() == {"error": "invalid_request"}
    r = web.http.post("/oauth/token", data={"code": "x" * 20_000})
    assert r.status_code == 413


def test_answers_cannot_be_framed_cached_or_passed_on(web):
    web.connect()
    for r in (web.authorize(), web.http.get(PATHS[0]), web.token()):
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-frame-options"] == "DENY"
        assert "access-control-allow-origin" not in r.headers


def test_no_secret_is_kept_or_logged(web, logbuf):
    web.connect()
    web.authorize()
    code = web.code()
    got = web.exchange(code).json()
    new = web.refresh(got["refresh_token"]).json()
    web.refresh("siftar_rt_wrong")
    secrets = [code, VERIFIER, STATE, "CANARY-5b1d", got["access_token"], got["refresh_token"]]
    secrets += [new["access_token"], new["refresh_token"]]
    logs = logbuf.getvalue()
    assert not any(s in logs for s in [*secrets, web.client, "Claude app"])
    dump = "\n".join(web.conn.iterdump())
    assert not any(s in dump for s in secrets)
    shown = web.http.get("/api/ai", headers=AUTH).text
    assert not any(s in shown for s in secrets)
