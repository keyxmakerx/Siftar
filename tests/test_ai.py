"""AI access: who gets in, what each permission opens, hidden tags, and the
ways around them that must not work."""

from __future__ import annotations

import base64
import datetime as _dt
import json

import pytest
from starlette.testclient import TestClient
from test_api import AUTH, KEY, _seed
from test_tagging import MAPPING, MODEL

from siftar import worker
from siftar.ai import counts, names, store
from siftar.ai.hidden import Hidden, Scope, fold
from siftar.ai.permissions import Permission, Setting, read
from siftar.api import mcp
from siftar.api.app import create_app
from siftar.auth import store as auth_store
from siftar.config import Config
from siftar.db import kv_get, tx, utcnow
from siftar.instances import make_client
from siftar.ledger import Action, Change, record
from siftar.tagging import scores
from siftar.testing.mock_immich import CANARY, MockImmich

PW = "correct horse battery staple"
ALL = {p.value: "allowed" for p in Permission}
SKY = "Siftar/Scene/Sky"
SEA = "Siftar/Scene/Sea"
OWN = "Private"  # a tag the operator made in Immich


class Env:
    def __init__(self, conn, cfg, immich, http, breaker):
        self.conn, self.cfg, self.immich, self.http = conn, cfg, immich, http
        self.breaker = breaker
        self.ids = immich.asset_ids()

    def factory(self, cfg, instance):
        return make_client(
            cfg, cfg.instance(instance), breaker=self.breaker, transport=self.immich.transport
        )

    def post(self, path, body=None, status=None):
        r = self.http.post(f"/api/ai{path}", headers=AUTH, json=body or {})
        if status is not None:
            assert r.status_code == status, r.json()
        return r.json()

    def on(self):
        self.post("", {"on": True, "password": PW}, 200)

    def connect(self, permissions=None, name="Test app"):
        r = self.post(
            "/connections",
            {
                "name": name,
                "instance": "main",
                "permissions": ALL if permissions is None else permissions,
                "password": PW,
            },
            201,
        )
        return r["connection"], r["key"]

    def rpc(self, key, method, params=None, *, headers=None, rid=1):
        return self.http.post(
            "/mcp",
            headers={"authorization": f"Bearer {key}", **(headers or {})},
            json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
        )

    def call(self, key, tool, **args):
        r = self.rpc(key, "tools/call", {"name": tool, "arguments": args})
        assert r.status_code == 200, r.json()
        return r.json()["result"]["structuredContent"]

    def count(self):
        worker.tend_ai(self.conn, self.cfg, client_factory=self.factory)

    def tag(self, asset_id, value):
        """Siftar put this tag on, by its ledger and in Immich."""
        self.immich._upsert([value])
        tid = self.immich.tag_id(value)
        with tx(self.conn):
            self.conn.execute(
                "INSERT OR IGNORE INTO tag_ids(instance, value, tag_id, created_at)"
                " VALUES ('main', ?, ?, ?)",
                (value, tid, utcnow()),
            )
            record(self.conn, self.job, 1, Change("main", asset_id, Action.TAG_ADD, tid))
        self.by_hand(asset_id, value)

    def by_hand(self, asset_id, value):
        self.immich._upsert([value])
        tid = self.immich.tag_id(value)
        self.immich._by_id[asset_id]["tags"].append(dict(self.immich.tags[tid]))


@pytest.fixture
def env(cfg, conn, breaker, tmp_path, logbuf, monkeypatch):
    mapping = tmp_path / "mapping.toml"
    mapping.write_text(MAPPING)
    raw = cfg.model_dump(mode="json")
    raw["tagging"] = {"mapping": str(mapping)}
    raw["rules"] = {**raw["rules"], "file": str(tmp_path / "rules.toml")}
    c2 = Config.model_validate(raw)
    immich = MockImmich(n_images=6)
    auth_store.create_account(conn, "owner", PW)
    http = TestClient(create_app(c2, admin_key=KEY))
    e = Env(conn, c2, immich, http, breaker)
    # The mapped model carries the child-safety labels and has scored everything.
    from siftar.check import gate
    from siftar.jobs import JobKind, JobMode, create_job

    monkeypatch.setattr(gate, "safety_set", lambda cfg, versions: {MODEL: "1.0.0"})
    with tx(conn):
        for aid in e.ids:
            conn.execute(
                "INSERT OR IGNORE INTO instances(id) VALUES ('main')",
            )
            conn.execute(
                "INSERT INTO assets(instance, asset_id, type, seen_at)"
                " VALUES ('main', ?, 'image', ?)",
                (aid, utcnow()),
            )
    _seed(conn, immich)
    e.job = create_job(conn, JobKind.TAG, JobMode.LIVE, instance="main")
    yield e
    http.close()


# -- getting in ----------------------------------------------------------------


def test_off_by_default_and_off_again_at_once(env):
    assert env.http.post("/mcp", json={}).status_code == 404
    env.on()
    _, key = env.connect()
    assert env.rpc(key, "ping").status_code == 200
    env.post("", {"on": False}, 200)
    assert env.rpc(key, "ping").status_code == 404


def test_only_a_live_connections_key_works(env):
    env.on()
    cid, key = env.connect()
    r = env.http.post("/mcp", json={})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    for bad in ("", KEY, key + "x", key[:-1], "siftar_ai_", auth_store.sha(key)):
        assert env.rpc(bad, "ping").status_code == 401
    assert env.http.post(f"/mcp?key={key}", json={}).status_code == 401
    assert env.rpc(key, "ping").status_code == 200
    env.post(f"/connections/{cid}/disconnect", {}, 200)
    assert env.rpc(key, "ping").status_code == 401


def test_a_page_session_does_not_open_mcp(env):
    env.on()
    with tx(env.conn):
        token = auth_store.new_session(env.conn, "full")
    env.http.cookies.set("siftar_session", token)
    assert env.http.get("/api/status").status_code == 200
    assert env.http.post("/mcp", json={}).status_code == 401
    env.http.cookies.clear()


def test_the_key_works_nowhere_but_mcp(env):
    env.on()
    _, key = env.connect()
    auth = {"authorization": f"Bearer {key}"}
    seen = 0
    for route in env.http.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or path.startswith("/api/auth/"):
            continue
        for m in route.methods - {"HEAD"}:
            url = path
            for name in ("id", "name", "channel"):
                url = url.replace("{" + name + "}", "1")
            if "{" in url:
                continue
            r = env.http.request(m, url, headers=auth, json={} if m == "POST" else None)
            assert r.status_code == 401, (m, path)
            seen += 1
    assert seen > 50


def test_key_is_shown_once_and_kept_as_a_hash(env, logbuf):
    env.on()
    _, key = env.connect()
    assert key.startswith("siftar_ai_") and len(key) > 50
    page = env.http.get("/api/ai", headers=AUTH)
    assert key not in page.text and auth_store.sha(key) not in page.text
    dump = "\n".join(env.conn.iterdump())
    assert key not in dump
    assert key not in logbuf.getvalue()


def test_a_foreign_origin_is_refused_even_with_the_key(env):
    env.on()
    _, key = env.connect()
    r = env.rpc(key, "ping", headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert env.rpc(key, "ping", headers={"origin": "http://testserver"}).status_code == 200


def test_calls_and_wrong_keys_are_limited(env, monkeypatch):
    env.on()
    _, key = env.connect()
    codes = [env.rpc(key, "ping").status_code for _ in range(mcp.PER_MINUTE + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {200}
    codes = [env.rpc("siftar_ai_x", "ping").status_code for _ in range(mcp.BAD_KEYS_PER_MINUTE + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {401}


def test_others_wrong_keys_never_lock_a_right_one_out(env):
    env.on()
    _, key = env.connect()
    for _ in range(mcp.BAD_KEYS_PER_MINUTE + 5):
        last = env.rpc("siftar_ai_x", "ping").status_code
    assert last == 429
    assert env.rpc(key, "ping").status_code == 200


def test_rate_limit_window_moves():
    t = [0.0]
    rl = mcp.RateLimit(2, clock=lambda: t[0])
    assert [rl.take(1), rl.take(1), rl.take(1), rl.take(2)] == [True, True, False, True]
    t[0] = 61
    assert rl.take(1)


# -- what needs the password ---------------------------------------------------


def test_giving_more_needs_the_password_taking_away_does_not(env):
    assert env.post("", {"on": True}, 401) == {"error": "password_needed"}
    assert env.post("", {"on": True, "password": "nope"}, 403) == {"error": "wrong_password"}
    env.on()
    body = {"name": "x", "instance": "main", "permissions": ALL}
    env.post("/connections", body, 401)
    cid, _ = env.connect({"see_tags": "ask"})
    path = f"/connections/{cid}/permissions"
    for wider in ({"see_tags": "allowed"}, {"see_counts": "ask"}):
        env.post(path, {"permissions": wider}, 401)
    # Hidden inside a change that also takes something away.
    env.post(path, {"permissions": {"see_tags": "denied", "see_albums": "ask"}}, 401)
    env.post(path, {"permissions": {"see_tags": "denied"}}, 200)
    env.post("/hidden", {"tag": "Private"}, 200)
    hid = env.http.get("/api/ai", headers=AUTH).json()["hidden"][0]["id"]
    env.post("/hidden", {"tag": "private", "scope": "name"}, 401)
    env.post(f"/hidden/{hid}/show", {}, 401)
    env.post(f"/hidden/{hid}/show", {"password": PW}, 200)


def test_unknown_missing_or_damaged_permissions_are_denied(env):
    for raw in (
        None,
        "",
        "[]",
        "nonsense",
        '{"see_tags": "yes"}',
        '{"write_everything": "allowed"}',
    ):
        assert set(read(raw).values()) == {Setting.DENIED}
    env.on()
    _, key = env.connect({})
    for tool in ("list_tags", "count_tags", "list_albums"):
        assert env.call(key, tool)["status"] == "denied"
    env.post(
        "/connections",
        {"name": "x", "instance": "main", "permissions": {"admin": "allowed"}, "password": PW},
        422,
    )


# -- asking --------------------------------------------------------------------


def test_ask_me_waits_then_works_for_an_hour(env):
    env.tag(env.ids[0], SKY)
    env.on()
    _, key = env.connect({"see_tags": "ask"})
    assert env.call(key, "list_tags")["status"] == "waiting_for_owner"
    assert env.call(key, "list_tags")["status"] == "waiting_for_owner"
    (req,) = env.http.get("/api/ai", headers=AUTH).json()["requests"]  # asked once, not twice
    waits = env.http.get("/api/status", headers=AUTH).json()["waiting"]
    assert {"reason": "ai_requests", "requests": 1} in waits
    env.post(f"/requests/{req['id']}", {"answer": "once"}, 200)
    assert SKY in env.call(key, "list_tags")["tags"]
    # Approving tag names approved nothing else.
    assert env.call(key, "list_albums")["status"] == "denied"
    late = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    with tx(env.conn):
        env.conn.execute("UPDATE ai_requests SET expires_at = ?", (late,))
    assert env.call(key, "list_tags")["status"] == "waiting_for_owner"


def test_a_no_holds_and_an_answer_counts_once(env):
    env.on()
    _, key = env.connect({"see_tags": "ask"})
    env.call(key, "list_tags")
    rid = env.http.get("/api/ai", headers=AUTH).json()["requests"][0]["id"]
    env.post(f"/requests/{rid}", {"answer": "deny"}, 200)
    assert env.call(key, "list_tags")["status"] == "denied"
    env.post(f"/requests/{rid}", {"answer": "once"}, 404)
    assert env.http.get("/api/ai", headers=AUTH).json()["requests"] == []


def test_one_apps_approval_is_not_anothers(env):
    env.on()
    _, a = env.connect({"see_tags": "ask"}, "A")
    _, b = env.connect({"see_tags": "ask"}, "B")
    env.call(a, "list_tags")
    rid = env.http.get("/api/ai", headers=AUTH).json()["requests"][0]["id"]
    env.post(f"/requests/{rid}", {"answer": "once"}, 200)
    assert env.call(a, "list_tags")["status"] == "ok"
    assert env.call(b, "list_tags")["status"] == "waiting_for_owner"


def test_asking_for_a_permission(env):
    env.on()
    cid, key = env.connect({"see_tags": "ask", "see_albums": "denied"})
    ask = {"reason": "To sort\nyour\u202e tags\x00"}
    # Denied means denied: it can't even ask.
    assert env.call(key, "request_permission", permission="see_albums", **ask)["status"] == "denied"
    got = env.call(key, "request_permission", permission="see_tags", **ask)
    assert got["status"] == "waiting_for_owner"
    (req,) = env.http.get("/api/ai", headers=AUTH).json()["requests"]
    assert req["reason"] == "To sort your tags" and req["kind"] == "permission"
    env.post(f"/requests/{req['id']}", {"answer": "once"}, 409)
    env.post(f"/requests/{req['id']}", {"answer": "always"}, 401)
    assert env.call(key, "list_tags")["status"] == "waiting_for_owner"
    env.post(f"/requests/{req['id']}", {"answer": "always", "password": PW}, 200)
    assert env.call(key, "list_tags")["status"] == "ok"
    # Taking it back drops what was approved before.
    env.post(f"/connections/{cid}/permissions", {"permissions": {"see_tags": "ask"}}, 200)
    assert env.call(key, "list_tags")["status"] == "waiting_for_owner"


def test_requests_cannot_pile_up(env, monkeypatch):
    monkeypatch.setattr(store, "MAX_WAITING", 1)
    env.on()
    _, key = env.connect({"see_tags": "ask", "see_albums": "ask"})
    env.call(key, "list_tags")
    assert env.call(key, "list_albums")["status"] == "denied"
    assert len(env.http.get("/api/ai", headers=AUTH).json()["requests"]) == 1


# -- hidden tags ---------------------------------------------------------------


@pytest.mark.parametrize(
    "typed",
    [
        SKY,
        "Scene/Sky",
        "scene/SKY",
        " Scene / Sky ",
        "/Scene/Sky/",
        "Scene",
        "Siftar/Scene",
        "Ｓcene/Sky",
    ],
)
def test_a_hidden_tag_is_never_named(env, typed):
    env.tag(env.ids[0], SKY)
    env.on()
    _, key = env.connect()
    assert SKY in env.call(key, "list_tags")["tags"]
    env.post("/hidden", {"tag": typed}, 200)
    assert SKY not in env.call(key, "list_tags")["tags"]
    assert SKY not in env.http.get("/api/ai/preview?instance=main", headers=AUTH).json()["tags"]


def test_hiding_does_not_catch_names_that_only_look_alike():
    h = Hidden(((fold("Scene/Sky"), Scope.ITEMS),), "siftar", ())
    assert h.name(SKY) and h.name(SKY + "/Blue")
    assert not h.name("Siftar/Scene/Skyline") and not h.name("Siftar/Scene")


def test_a_tag_merged_with_a_hidden_one_is_hidden_too():
    merges = (("a/one", "a/all"), ("a/two", "a/all"))
    for hidden_tag in ("a/one", "a/all"):
        h = Hidden(((hidden_tag, Scope.ITEMS),), "siftar", merges)
        assert all(h.items(f"Siftar/A/{t}") for t in ("One", "Two", "All"))
        assert not h.items("Siftar/A/Other")


def test_an_answer_never_says_something_is_hidden(env):
    env.on()
    _, key = env.connect()
    env.post("/hidden", {"tag": "Private"}, 200)
    text = env.rpc(key, "tools/call", {"name": "siftar_access", "arguments": {}}).text
    text += env.rpc(key, "tools/call", {"name": "list_tags", "arguments": {}}).text
    assert "hidden" not in text.lower() and "Private" not in text


def test_names_that_suggest_a_minor_are_dropped_always(env):
    env.tag(env.ids[0], "Siftar/Scene/Child")
    env.tag(env.ids[0], "Siftar/Scene/15 years old")
    got = names.tags(env.conn, env.cfg, "main")
    assert not any("Child" in t or "15" in t for t in got)


def test_albums_that_give_a_hidden_tag_away_are_left_out(env):
    with tx(env.conn):
        for i, t in enumerate(
            ("Siftar: Sky days", "Siftar: Mixed", "Siftar: Skyline", "~transfer/x")
        ):
            env.conn.execute(
                "INSERT INTO album_ids(instance, value, album_id, created_at)"
                " VALUES ('main', ?, ?, ?)",
                (t, str(i), utcnow()),
            )
    env.on()
    _, key = env.connect()
    assert len(env.call(key, "list_albums")["albums"]) == 3
    env.post("/hidden", {"tag": "Scene/Sky", "scope": "name"}, 200)
    assert env.call(key, "list_albums")["albums"] == []  # no rules file to tell from
    env.cfg.rules.file.write_text(
        '[[rules]]\ntitle = "m"\nwhen = {any = ["Scene/Sky"]}\nthen = {album = "Mixed"}\n'
    )
    assert env.call(key, "list_albums")["albums"] == ["Siftar: Skyline"]


# -- counts --------------------------------------------------------------------


def _ready(env, key):
    assert env.call(key, "count_tags")["status"] == "counting"
    env.count()
    got = env.call(key, "count_tags")
    assert got["status"] == "ok"
    return {x["tag"]: x["items"] for x in got["items"]}


def test_counts_leave_out_items_with_a_hidden_tag(env):
    for a in env.ids[:4]:
        env.tag(a, SKY)
    env.tag(env.ids[1], SEA)
    # The operator's own tag, put on by hand, one level down: only Immich knows.
    env.by_hand(env.ids[0], f"{OWN}/Trip")
    env.on()
    _, key = env.connect()
    assert _ready(env, key) == {SKY: 4, SEA: 1}
    env.post("/hidden", {"tag": OWN}, 200)  # the old count is gone at once
    assert _ready(env, key) == {SKY: 3, SEA: 1}
    env.post("/hidden", {"tag": SEA}, 200)
    assert _ready(env, key) == {SKY: 2}
    page = env.http.get("/api/ai", headers=AUTH).json()["hidden"]
    assert {x["tag"]: x["matched"] for x in page} == {OWN: 2, SEA: 1}


def test_name_only_keeps_the_items_in_counts(env):
    for a in env.ids[:2]:
        env.tag(a, SKY)
    env.tag(env.ids[0], SEA)
    env.on()
    _, key = env.connect()
    env.post("/hidden", {"tag": SEA, "scope": "name"}, 200)
    assert _ready(env, key) == {SKY: 2}


def test_held_flagged_and_unscored_items_never_count(env):
    from siftar.tagging import safety

    for a in env.ids[:5]:
        env.tag(a, SKY)
    with tx(env.conn):
        safety.hold(env.conn, "main", env.ids[0], "ocr")
        scores.put(env.conn, "main", env.ids[1], "old-model", "0.1.0", {"child": 0.9})
        env.conn.execute("DELETE FROM scores WHERE asset_id = ?", (env.ids[2],))
    env.on()
    _, key = env.connect()
    assert _ready(env, key) == {SKY: 2}
    with tx(env.conn):
        safety.hold(env.conn, "main", env.ids[3], "ocr")
    assert env.call(key, "count_tags")["status"] == "counting"


def test_items_the_last_library_check_did_not_see_never_count(env):
    from siftar.jobs import JobKind, JobMode, JobState, create_job, set_state

    for a in env.ids[:3]:
        env.tag(a, SKY)
    env.on()
    _, key = env.connect()
    assert _ready(env, key) == {SKY: 3}
    with tx(env.conn):
        env.conn.execute(
            "UPDATE assets SET seen_at = '2020-01-01T00:00:00+00:00' WHERE asset_id = ?",
            (env.ids[0],),
        )
    job = create_job(env.conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance="main")
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET created_at = '2021-01-01T00:00:00+00:00' WHERE id = ?", (job,)
        )
        set_state(env.conn, job, JobState.DONE)
    assert _ready(env, key) == {SKY: 2}  # and the old count was gone at once


def test_no_safety_model_no_counts(env, monkeypatch):
    from siftar.check import gate

    monkeypatch.setattr(gate, "safety_set", lambda cfg, versions: None)
    env.tag(env.ids[0], SKY)
    env.on()
    _, key = env.connect()
    assert _ready(env, key) == {}


def test_when_immich_cannot_be_asked_there_is_no_count(env):
    env.tag(env.ids[0], SKY)
    env.on()
    _, key = env.connect()
    env.post("/hidden", {"tag": OWN}, 200)
    env.call(key, "count_tags")
    env.immich.down = True
    env.count()  # must not raise, or the worker would stop
    assert env.call(key, "count_tags")["status"] == "counting"


def test_a_swapped_server_does_not_stop_the_worker(env):
    env.on()
    _, key = env.connect()
    with tx(env.conn):
        env.conn.execute("UPDATE instances SET key_owner = 'someone', server_version = '1.0.0'")
    env.call(key, "count_tags")
    env.count()
    assert env.call(key, "count_tags")["status"] == "counting"


def test_counts_need_both_permissions_and_ask_nothing_of_the_worker_without(env):
    env.on()
    _, key = env.connect({"see_counts": "allowed"})
    assert env.call(key, "count_tags")["status"] == "denied"
    assert kv_get(env.conn, counts.WANTED_KV + "main") is None


def test_old_counts_are_not_served(env):
    env.tag(env.ids[0], SKY)
    env.on()
    _, key = env.connect()
    _ready(env, key)
    old = (_dt.datetime.now(_dt.UTC) - counts.MAX_AGE - _dt.timedelta(minutes=1)).isoformat()
    with tx(env.conn):
        env.conn.execute("UPDATE ai_counts SET at = ?", (old,))
    assert env.call(key, "count_tags")["status"] == "counting"


# -- privacy ---------------------------------------------------------------------


def test_nothing_private_in_logs_or_audit_and_no_library_names_out(env, logbuf):
    env.tag(env.ids[0], SKY)
    env.on()
    cid, key = env.connect({**ALL, "see_albums": "ask"}, name="Secretname")
    env.post("/hidden", {"tag": "Secrettag"}, 200)
    env.call(key, "request_permission", permission="see_albums", reason="Secretreason")
    _ready(env, key)
    out = "".join(
        env.rpc(key, "tools/call", {"name": t, "arguments": {}}).text
        for t in ("siftar_access", "list_tags", "count_tags", "list_albums")
    )
    assert CANARY not in out and not any(a in out for a in env.ids)
    audit = json.dumps([tuple(r) for r in env.conn.execute("SELECT action FROM audit")])
    log = json.dumps([tuple(r) for r in env.conn.execute("SELECT tool, outcome, n FROM ai_log")])
    for text in (audit, log, logbuf.getvalue()):
        for w in ("Secretname", "Secrettag", "Secretreason", "Sky", CANARY, key):
            assert w not in text
    assert CANARY not in "\n".join(env.conn.iterdump())


def test_answers_are_never_cached(env):
    env.on()
    _, key = env.connect()
    assert env.rpc(key, "ping").headers["cache-control"] == "no-store"


# -- the protocol ------------------------------------------------------------------


def _modern(method, name=None, version=mcp.MODERN, **over):
    h = {"mcp-protocol-version": version, "mcp-method": method}
    if name:
        h["mcp-name"] = name
    return {**h, **over}


def _meta(version=mcp.MODERN):
    return {mcp.META + "protocolVersion": version, mcp.META + "clientCapabilities": {}}


def test_old_clients_say_hello_first(env):
    env.on()
    _, key = env.connect()
    r = env.rpc(key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    assert r.json()["result"]["protocolVersion"] == "2025-06-18"
    r = env.rpc(key, "initialize", {"protocolVersion": "1999-01-01"})
    assert r.json()["result"]["protocolVersion"] == "2025-11-25"
    r = env.http.post(
        "/mcp",
        headers={"authorization": f"Bearer {key}"},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert r.status_code == 202 and r.content == b""
    tools = env.rpc(key, "tools/list", headers={"mcp-protocol-version": "2025-11-25"}).json()
    assert [t["name"] for t in tools["result"]["tools"]] == list(mcp.TOOLS)
    assert "resultType" not in tools["result"]


def test_new_clients_carry_their_version(env):
    env.on()
    _, key = env.connect()
    r = env.rpc(key, "server/discover", {"_meta": _meta()}, headers=_modern("server/discover"))
    res = r.json()["result"]
    assert mcp.MODERN in res["supportedVersions"] and res["resultType"] == "complete"
    assert res["cacheScope"] == "private"
    call = {"name": "siftar_access", "arguments": {}, "_meta": _meta()}
    r = env.rpc(key, "tools/call", call, headers=_modern("tools/call", "siftar_access"))
    assert r.json()["result"]["isError"] is False
    coded = "=?base64?" + base64.b64encode(b"siftar_access").decode() + "?="
    assert env.rpc(key, "tools/call", call, headers=_modern("tools/call", coded)).status_code == 200


def test_headers_that_do_not_match_the_body_are_refused(env):
    env.on()
    _, key = env.connect()
    call = {"name": "list_tags", "arguments": {}, "_meta": _meta()}
    for headers in (
        {},
        _modern("tools/list", "list_tags"),
        _modern("tools/call", "siftar_access"),
        _modern("tools/call"),
        _modern("tools/call", "list_tags", version="2025-11-25"),
    ):
        r = env.rpc(key, "tools/call", call, headers=headers)
        assert r.status_code == 400 and r.json()["error"]["code"] == -32020, headers
    r = env.rpc(
        key,
        "tools/list",
        {"_meta": _meta("2099-01-01")},
        headers=_modern("tools/list", version="2099-01-01"),
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == -32022
    assert mcp.MODERN in r.json()["error"]["data"]["supported"]
    r = env.rpc(key, "nope", {"_meta": _meta()}, headers=_modern("nope"))
    assert r.status_code == 404 and r.json()["error"]["code"] == -32601


def test_bad_requests_get_plain_errors(env):
    env.on()
    _, key = env.connect()
    auth = {"authorization": f"Bearer {key}"}
    for raw in (b"{", b"[]", b"[{}]", b'"x"', b"{}", b"[" * 60_000):
        assert env.http.post("/mcp", headers=auth, content=raw).status_code == 400
    assert env.http.post("/mcp", headers=auth, content=b" " * 70_000).status_code == 413
    assert env.http.get("/mcp", headers=auth).status_code == 405
    for params in (
        {"name": "nope"},
        {"name": ["list_tags"]},
        {"name": "list_tags", "arguments": {"hidden": True}},
        {"name": "list_tags", "arguments": {"page": 0}},
        {"name": "list_tags", "arguments": {"page": True}},
        {"name": "request_permission", "arguments": {"permission": "admin", "reason": "x"}},
        {"name": "request_permission", "arguments": {"permission": "see_tags"}},
    ):
        r = env.rpc(key, "tools/call", params)
        assert r.json()["error"]["code"] == -32602, params


def test_every_tool_and_permission_has_words_on_the_page():
    from siftar.api.app import WEB_DIR

    js = (WEB_DIR / "ai.js").read_text()
    for word in [*mcp.TOOLS, *(p.value for p in Permission)]:
        assert f"\n    {word}: " in js, word
