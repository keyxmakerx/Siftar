"""Immich servers set up on the web page: sealed keys, tests, save, remove, undo."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from siftar import keyring as kr_mod
from siftar import server_settings as ss
from siftar.api.app import create_app
from siftar.db import tx
from siftar.instances import make_client
from siftar.keyring import Keyring, KeyringError
from siftar.testing.mock_immich import MockImmich
from siftar.worker import run_one

ADMIN = "a" * 24
AUTH = {"authorization": f"Bearer {ADMIN}"}
NEW_KEY = "archive-key-0123456789"
URL = "http://immich-archive:2283"


@pytest.fixture(autouse=True)
def keyring_dir(tmp_path, monkeypatch):
    # Like compose: a folder of its own, outside the data folder.
    monkeypatch.setenv("SIFTAR_KEYRING_DIR", str(tmp_path / "keyring"))


@pytest.fixture
def ring(cfg, conn):
    k = Keyring.for_config(cfg)
    assert k.publish(conn)
    return k


@pytest.fixture
def web(cfg, conn, ring, breaker, clock, logbuf):
    immich = MockImmich(n_images=3, api_key=NEW_KEY)

    def checks():
        return ss.run_checks(conn, cfg, keyring=ring, transport=immich.transport)

    def factory(cfg_, instance):
        return make_client(
            cfg_, cfg_.instance(instance), breaker=breaker, transport=immich.transport
        )

    def work():
        return run_one(conn, cfg, client_factory=factory, sleep=clock.sleep, clock=clock)

    http = TestClient(create_app(cfg, admin_key=ADMIN))
    yield http, checks, work, immich
    http.close()


def _add(http, checks, name="archive", roles=("target",), key=NEW_KEY, url=URL):
    r = http.post(
        "/api/servers/check",
        headers=AUTH,
        json={"name": name, "adding": True, "url": url, "api_key": key},
    )
    if r.status_code != 202:
        return None, r
    cid = r.json()["check"]
    assert checks() == 1
    return cid, http.post(
        "/api/servers", headers=AUTH, json={"name": name, "check": cid, "roles": list(roles)}
    )


# -- keyring ---------------------------------------------------------------------


def test_seal_and_open(cfg, conn, ring):
    pub = kr_mod.public_key(conn)
    bind = kr_mod.binding("archive", URL)
    sealed = kr_mod.seal(pub, "secret-value-1", bind=bind)
    assert "secret-value-1" not in sealed
    assert ring.open(sealed, bind=bind) == "secret-value-1"
    # Each seal is different, and a tampered one won't open.
    assert kr_mod.seal(pub, "secret-value-1", bind=bind) != sealed
    with pytest.raises(KeyringError):
        ring.open(sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB"), bind=bind)
    # Tied to its server: another name or URL won't open it.
    for other_bind in (kr_mod.binding("main", URL), kr_mod.binding("archive", URL + "0")):
        with pytest.raises(KeyringError):
            ring.open(sealed, bind=other_bind)
    # A different keyring can't open it either.
    other = Keyring(cfg.siftar.data_dir / "other-ring")
    with pytest.raises(KeyringError):
        other.open(sealed, bind=bind)


def test_keyring_file_is_private(cfg, conn, ring):
    assert ring.path.stat().st_mode & 0o777 == 0o600
    ring.path.chmod(0o644)
    with pytest.raises(KeyringError):
        Keyring(cfg.keyring_path).public()


def test_keyring_folder_from_env(cfg, monkeypatch, tmp_path):
    monkeypatch.setenv("SIFTAR_KEYRING_DIR", str(tmp_path / "kr"))
    assert cfg.keyring_path == tmp_path / "kr"
    monkeypatch.delenv("SIFTAR_KEYRING_DIR")
    assert str(cfg.keyring_path) == "/keyring"  # never inside the data folder


def test_keyring_inside_the_data_folder_is_refused(cfg, conn, monkeypatch, logbuf):
    # The web service mounts the data folder, so a key there could be read by it.
    for inside in (cfg.siftar.data_dir, cfg.siftar.data_dir / "keyring"):
        monkeypatch.setenv("SIFTAR_KEYRING_DIR", str(inside))
        k = Keyring.for_config(cfg)
        assert not k.publish(conn)
        with pytest.raises(KeyringError):
            k.open("v1.x.y", bind=b"")
        assert not (cfg.siftar.data_dir / "keyring").exists()
    assert kr_mod.public_key(conn) is None
    assert "keyring.unavailable" in logbuf.getvalue()


# -- the web page ------------------------------------------------------------------


def test_add_a_server_and_use_it(web, cfg, conn, logbuf):
    http, checks, work, immich = web
    cid, r = _add(http, checks)
    assert r.status_code == 201, r.text
    view = http.get(f"/api/servers/checks/{cid}", headers=AUTH).json()
    assert view["state"] == "ok" and view["server_version"] == "2.5.0"

    servers = http.get("/api/servers", headers=AUTH)
    names = {s["id"]: s for s in servers.json()["servers"]}
    assert names["archive"]["source"] == "web" and names["archive"]["key"] == "saved"
    assert names["archive"]["pinned"] and names["main"]["source"] == "file"
    status = http.get("/api/status", headers=AUTH).json()
    assert [i["id"] for i in status["instances"]] == ["main", "archive"]

    # The key never comes back, sealed or not, and never reaches the logs or audit.
    sealed = conn.execute("SELECT key_sealed FROM servers").fetchone()[0]
    for text in (servers.text, http.get("/api/status", headers=AUTH).text, logbuf.getvalue()):
        assert NEW_KEY not in text and sealed not in text
    assert URL not in logbuf.getvalue()
    actions = [r[0] for r in conn.execute("SELECT action FROM audit")]
    assert actions == ["server.check", "server.add"]

    # The database file holds no plain key.
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    assert NEW_KEY.encode() not in cfg.db_path.read_bytes()

    # The worker picks up the new server for a job without a restart.
    r = http.post("/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "archive"})
    assert r.status_code == 201
    assert work() == r.json()["job"]
    assert conn.execute("SELECT state FROM jobs").fetchone()[0] == "done"


def test_bad_key_or_url(web):
    http, checks, *_ = web
    cid, r = _add(http, checks, key="wrong-key-1234")
    assert http.get(f"/api/servers/checks/{cid}", headers=AUTH).json()["code"] == "http_auth"
    assert r.status_code == 409 and r.json()["error"] == "check_not_passed"
    for url in ("http://photos.example.com", "ftp://immich-archive", "http://u:p@immich-archive"):
        r = http.post(
            "/api/servers/check",
            headers=AUTH,
            json={"name": "archive", "adding": True, "url": url, "api_key": NEW_KEY},
        )
        assert r.json() == {"error": "url_policy"}
    base = {"name": "archive", "adding": True, "url": URL}
    r = http.post("/api/servers/check", headers=AUTH, json={**base, "api_key": "has space"})
    assert r.status_code == 422 and r.json()["fields"] == ["api_key"]
    r = http.post("/api/servers/check", headers=AUTH, json={**base, "api_key": "short"})
    assert r.status_code == 422 and NEW_KEY not in r.text and "short" not in r.text


def test_save_rails(web, conn):
    http, checks, *_ = web
    cid, r = _add(http, checks)
    # A test is used once.
    again = http.post(
        "/api/servers", headers=AUTH, json={"name": "archive", "check": cid, "roles": ["tag"]}
    )
    assert again.json()["error"] == "check_used"
    # A test is for one server only.
    again = http.post(
        "/api/servers", headers=AUTH, json={"name": "other", "check": cid, "roles": ["tag"]}
    )
    assert again.json()["error"] == "check_other_server"
    # An old test doesn't count.
    r = http.post("/api/servers/check", headers=AUTH, json={"name": "archive"})
    cid = r.json()["check"]
    checks()
    with tx(conn):
        conn.execute("UPDATE server_checks SET finished_at = '2000-01-01T00:00:00+00:00'")
    r = http.post(
        "/api/servers", headers=AUTH, json={"name": "archive", "check": cid, "roles": ["tag"]}
    )
    assert r.json()["error"] == "check_too_old"
    # A new server can't take a name that's in use.
    _, r = _add(http, checks, name="archive")
    assert r.json()["error"] == "name_taken"
    # A new URL needs the key typed: a saved key is tied to its URL.
    r = http.post("/api/servers/check", headers=AUTH, json={"name": "archive", "url": URL + "1"})
    assert r.json()["error"] == "key_required"


def test_edit_to_another_account_needs_the_name(web, conn):
    http, checks, _, immich = web
    _add(http, checks)
    immich.owner_id = "0c0c0c0c-0000-4000-8000-000000000002"
    r = http.post("/api/servers/check", headers=AUTH, json={"name": "archive"})
    cid = r.json()["check"]
    checks()
    view = http.get(f"/api/servers/checks/{cid}", headers=AUTH).json()
    assert view["same"] == {"account": False, "version": True}
    body = {"name": "archive", "check": cid, "roles": ["target", "source"]}
    assert http.post("/api/servers", headers=AUTH, json=body).json()["error"] == "new_account"
    body["confirm_name"] = "archive"
    assert http.post("/api/servers", headers=AUTH, json=body).status_code == 201
    owner = conn.execute("SELECT key_owner FROM instances WHERE id = 'archive'").fetchone()[0]
    assert owner == immich.owner_id


def test_remove_and_undo(web, conn):
    http, checks, *_ = web
    _, r = _add(http, checks)
    added = r.json()["change"]
    assert (
        http.post("/api/servers/archive/remove", headers=AUTH, json={}).json()["error"]
        == "confirm_name"
    )
    # Not while a job still needs it.
    http.post("/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "archive"})
    r = http.post("/api/servers/archive/remove", headers=AUTH, json={"confirm_name": "archive"})
    assert r.json()["error"] == "in_use"
    with tx(conn):
        conn.execute("UPDATE jobs SET state = 'done'")
    r = http.post("/api/servers/archive/remove", headers=AUTH, json={"confirm_name": "archive"})
    removed = r.json()["change"]
    ids = [s["id"] for s in http.get("/api/servers", headers=AUTH).json()["servers"]]
    assert ids == ["main"]
    # Undoing the add is refused: the server changed since.
    r = http.post(f"/api/servers/changes/{added}/undo", headers=AUTH)
    assert r.json()["error"] == "server_changed_since"
    # Undoing the remove brings it back with its key and pin.
    assert http.post(f"/api/servers/changes/{removed}/undo", headers=AUTH).status_code == 200
    listing = http.get("/api/servers", headers=AUTH).json()
    back = {s["id"]: s for s in listing["servers"]}["archive"]
    assert back["key"] == "saved" and back["pinned"]
    assert http.post(f"/api/servers/changes/{removed}/undo", headers=AUTH).status_code == 409
    # Files servers are removed in the file.
    r = http.post("/api/servers/main/remove", headers=AUTH, json={"confirm_name": "main"})
    assert r.json()["error"] == "set_in_file"


def test_take_over_a_file_server_and_undo(web, cfg, conn):
    http, checks, _, immich = web
    # Pin "main" from its key file first, as a job would.
    immich.api_key = "test-key"
    r = http.post("/api/servers/check", headers=AUTH, json={"name": "main"})
    checks()
    assert (
        http.get(f"/api/servers/checks/{r.json()['check']}", headers=AUTH).json()["state"] == "ok"
    )
    from siftar.immich.client import Identity
    from siftar.instances import pin

    pin(conn, "main", Identity("2.5.0", immich.owner_id))
    # Moving it to the web page needs the key typed.
    immich.api_key = NEW_KEY
    r = http.post(
        "/api/servers/check", headers=AUTH, json={"name": "main", "url": URL, "api_key": NEW_KEY}
    )
    cid = r.json()["check"]
    checks()
    r = http.post(
        "/api/servers", headers=AUTH, json={"name": "main", "check": cid, "roles": ["tag"]}
    )
    assert r.status_code == 201
    change = r.json()["change"]
    main = {s["id"]: s for s in http.get("/api/servers", headers=AUTH).json()["servers"]}["main"]
    assert main["source"] == "web" and main["url"] == URL
    assert ss.effective(cfg, conn).instance("main").from_web
    # Undo: back to the file's settings, pin intact.
    assert http.post(f"/api/servers/changes/{change}/undo", headers=AUTH).status_code == 200
    main = {s["id"]: s for s in http.get("/api/servers", headers=AUTH).json()["servers"]}["main"]
    assert main["source"] == "file" and main["pinned"]
    assert not ss.effective(cfg, conn).instance("main").from_web


def test_no_keyring_yet(cfg, conn, logbuf):
    http = TestClient(create_app(cfg, admin_key=ADMIN))
    assert http.get("/api/servers", headers=AUTH).json()["keyring"] == "missing"
    body = {"name": "archive", "adding": True, "url": URL, "api_key": NEW_KEY}
    r = http.post("/api/servers/check", headers=AUTH, json=body)
    assert r.json() == {"error": "keyring_missing"}


def test_lost_keyring_asks_for_the_key_again(web, cfg, conn):
    http, checks, work, _ = web
    _add(http, checks)
    Keyring(cfg.keyring_path).path.unlink()
    assert Keyring(cfg.keyring_path).publish(conn)  # a new pair
    s = {s["id"]: s for s in http.get("/api/servers", headers=AUTH).json()["servers"]}
    assert s["archive"]["key"] == "needs_new"
    assert http.get("/api/servers", headers=AUTH).json()["keyring_changed_at"]
    # A job on it waits for the key instead of failing or crashing.
    r = http.post("/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "archive"})
    assert work() == r.json()["job"]
    row = conn.execute("SELECT state, pause_reason FROM jobs").fetchone()
    assert tuple(row) == ("paused", "waiting_for_key")


def test_health_dot_comes_from_recent_calls(web, cfg, conn, ring):
    http, checks, _, immich = web
    _add(http, checks)
    immich.api_key = "test-key"  # main's key file; archive's sealed key now fails
    assert ss.ping_all(conn, cfg, keyring=ring, transport=immich.transport) == 2
    st = {i["id"]: i["health"] for i in http.get("/api/status", headers=AUTH).json()["instances"]}
    assert st == {"main": "ok", "archive": "failing"}
    # Old results don't count: the dot goes back to unknown, never stays green.
    with tx(conn):
        conn.execute(
            "UPDATE server_health SET ok_at = '2000-01-01T00:00:00+00:00',"
            " fail_at = '2000-01-01T00:00:00+00:00'"
        )
    st = {i["id"]: i["health"] for i in http.get("/api/status", headers=AUTH).json()["instances"]}
    assert st == {"main": "unknown", "archive": "unknown"}


def test_canary_key_and_url_stay_out_of_logs_audit_and_errors(web, cfg, conn, logbuf):
    http, checks, _, immich = web
    canary_key = "CANARYKEY-7f3a9c2e5b"
    canary_url = "http://canary-immich-7f3a:2283"
    immich.api_key = canary_key
    bodies = []
    cid, r = _add(http, checks, key=canary_key, url=canary_url)
    bodies.append(r.text)
    # Errors on the way: a bad key, a refused URL, a short key.
    bodies.append(
        http.post(
            "/api/servers/check",
            headers=AUTH,
            json={"name": "archive", "url": canary_url + "/x", "api_key": canary_key + " x"},
        ).text
    )
    bodies.append(
        http.post(
            "/api/servers/check",
            headers=AUTH,
            json={
                "name": "other",
                "adding": True,
                "url": "http://canary.example.com",
                "api_key": canary_key,
            },
        ).text
    )
    bodies.append(
        http.post(
            "/api/servers/check",
            headers=AUTH,
            json={
                "name": "other",
                "adding": True,
                "url": canary_url,
                "api_key": "CANARY1",
                "x": canary_key,
            },
        ).text
    )
    immich.api_key = "something-else"
    ss.ping_all(conn, cfg, transport=immich.transport)
    for path in ("/api/servers", "/api/status", f"/api/servers/checks/{cid}"):
        bodies.append(http.get(path, headers=AUTH).text)
    audit = " ".join(r[0] for r in conn.execute("SELECT action FROM audit"))
    changes = " ".join(
        f"{r[0]} {r[1]}" for r in conn.execute("SELECT before, after FROM server_changes")
    )
    for text in [logbuf.getvalue(), audit, *bodies[:4]]:
        assert canary_key not in text and canary_url not in text and "canary" not in text.lower()
    for text in [changes, *bodies[4:]]:
        assert canary_key not in text  # the URL is the operator's own setting, shown to them


# -- the address for opening a server in a browser ---------------------------------

OPEN = "https://photos.example.com"


def _link(http, name, url):
    return http.post(f"/api/servers/{name}/link", headers=AUTH, json={"open_url": url})


def _opens(http):
    """Per server: what Settings shows, and where links on the page go."""
    saved = http.get("/api/servers", headers=AUTH).json()["servers"]
    status = http.get("/api/status", headers=AUTH).json()["instances"]
    return {s["id"]: (s["open_url"], i["open_url"]) for s, i in zip(saved, status, strict=True)}


def test_browser_address_for_a_file_server_and_undo(web, cfg, conn):
    http, _, _, _ = web
    own = cfg.instance("main").url
    assert _opens(http) == {"main": (None, own)}
    # Pasted from the browser's address bar: only the server's part is kept.
    r = _link(http, "main", f" {OPEN}/photos/abc?at=1#x ")
    assert r.status_code == 200
    first = r.json()["change"]
    assert _opens(http) == {"main": (OPEN, OPEN)}
    # Siftar's own calls still go to the server's own address.
    assert ss.effective(cfg, conn).instance("main").url == own
    assert _link(http, "main", OPEN).json()["change"] is None  # no change, no record

    second = _link(http, "main", "").json()["change"]
    assert _opens(http) == {"main": (None, own)}
    r = http.post(f"/api/servers/changes/{first}/undo", headers=AUTH, json={})
    assert r.status_code == 409 and r.json()["error"] == "server_changed_since"
    r = http.post(f"/api/servers/changes/{second}/undo", headers=AUTH, json={})
    assert r.status_code == 200
    assert _opens(http) == {"main": (OPEN, OPEN)}
    kinds = [
        (c["kind"], c["link"]) for c in http.get("/api/servers", headers=AUTH).json()["changes"]
    ]
    assert kinds == [("undo", True), ("link", True), ("link", True)]


def test_browser_address_rules(web, conn, logbuf):
    http, _, _, _ = web
    bad = (
        "javascript:alert(1)",
        "photos.example.com",
        "https://",
        "https://user:hunter2@photos.example.com",
        "https://photos.example.com:99999",
        "https://photos example.com",
    )
    for url in bad:
        r = _link(http, "main", url)
        assert r.status_code == 409 and r.json() == {"error": "open_url_policy"}, url
    assert _link(http, "nope", OPEN).status_code == 404
    assert not conn.execute("SELECT * FROM server_changes").fetchall()
    # Plain http is fine for any name: only a browser goes there.
    for url in ("http://photos.example.com:8080", "http://[fd00::1]:2283"):
        assert _link(http, "main", url).status_code == 200
        assert _opens(http)["main"] == (url, url)
        assert url not in logbuf.getvalue()


def test_browser_address_when_adding_and_its_own_undo(web, conn):
    http, checks, _, _ = web
    cid = http.post(
        "/api/servers/check",
        headers=AUTH,
        json={"name": "archive", "adding": True, "url": URL, "api_key": NEW_KEY},
    ).json()["check"]
    checks()
    body = {"name": "archive", "check": cid, "roles": ["target"]}
    r = http.post("/api/servers", headers=AUTH, json={**body, "open_url": "ftp://x"})
    assert r.status_code == 409 and r.json()["error"] == "open_url_policy"
    r = http.post("/api/servers", headers=AUTH, json={**body, "open_url": OPEN})
    assert r.status_code == 201
    added = r.json()["change"]
    assert _opens(http)["archive"] == (OPEN, OPEN)

    # An edit leaves the address alone.
    cid = http.post("/api/servers/check", headers=AUTH, json={"name": "archive"}).json()["check"]
    checks()
    r = http.post(
        "/api/servers", headers=AUTH, json={"name": "archive", "check": cid, "roles": ["tag"]}
    )
    edited = r.json()["change"]
    assert _opens(http)["archive"] == (OPEN, OPEN)

    # A newer browser address doesn't stand in the way of undoing the edit, or the reverse.
    link = _link(http, "archive", "").json()["change"]
    for change in (edited, link):
        r = http.post(f"/api/servers/changes/{change}/undo", headers=AUTH, json={})
        assert r.status_code == 200, r.text
    assert _opens(http)["archive"] == (OPEN, OPEN)
    assert conn.execute("SELECT roles FROM servers").fetchone()[0] == '["target"]'
    r = http.post(f"/api/servers/changes/{added}/undo", headers=AUTH, json={})
    assert r.json()["error"] == "server_changed_since"


def test_every_link_into_immich_uses_the_browser_address():
    from pathlib import Path

    import siftar.web

    folder = Path(siftar.web.__path__[0])
    for f in folder.glob("*.js"):
        text = f.read_text()
        assert "?.url" not in text and "inst.url" not in text, f.name
        for line in text.splitlines():
            if "/photos/${" in line or "/people/${" in line or "/${PATH[" in line:
                assert "`${url}/" in line, f.name


def test_browser_address_migration(tmp_path, monkeypatch):
    import siftar.db as db
    from siftar.db.schema import MIGRATIONS

    c = db.connect(tmp_path / "old.db")
    monkeypatch.setattr(db, "MIGRATIONS", MIGRATIONS[:31])
    monkeypatch.setattr(db, "SCHEMA_VERSION", 31)
    assert db.migrate(c) == 31
    c.execute("INSERT INTO instances(id) VALUES ('main')")
    monkeypatch.undo()
    assert db.migrate(c) == len(MIGRATIONS) - 31
    assert ss.open_urls(c) == {}
    c.close()
