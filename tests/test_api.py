"""The control API and the worker: auth, reads, queued dry runs, write, undo, pause."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_tagging import MAPPING, MODEL

from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.instances import make_client
from siftar.tagging import scores
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.worker import run_one

KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}


@pytest.fixture
def api(cfg, conn, breaker, clock, tmp_path, logbuf):
    mapping = tmp_path / "mapping.toml"
    mapping.write_text(MAPPING)
    raw = cfg.model_dump(mode="json")
    raw["tagging"] = {"mapping": str(mapping)}
    raw["siftar"]["batch_size"] = 4
    c2 = Config.model_validate(raw)
    immich = MockImmich(n_images=6)

    def factory(cfg_, instance):
        return make_client(
            cfg_, cfg_.instance(instance), breaker=breaker, transport=immich.transport
        )

    def work():
        return run_one(conn, c2, client_factory=factory, sleep=clock.sleep, clock=clock)

    http = TestClient(create_app(c2, admin_key=KEY))
    yield http, work, immich, c2, mapping
    http.close()


def _seed(conn, immich):
    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
            (MODEL, utcnow()),
        )
        for aid in immich.asset_ids():
            scores.put(conn, "main", aid, MODEL, "1.0.0", {"sky": 0.9})


def test_auth_required(api):
    http, *_ = api
    assert http.get("/api/status").status_code == 401
    assert http.get("/api/status", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert http.get("/api/status", headers=AUTH).status_code == 200


def test_short_admin_key_refused(cfg):
    with pytest.raises(ValueError):
        create_app(cfg, admin_key="short")


def test_bad_requests(api):
    http, *_ = api
    r = http.post("/api/jobs", headers=AUTH, json={"kind": "tag", "instance": "main", "x": 1})
    assert r.status_code == 422 and r.json() == {"error": "invalid", "fields": ["x"]}
    assert (
        http.post("/api/jobs", headers=AUTH, json={"kind": "tag", "instance": "nope"}).status_code
        == 404
    )
    assert http.post("/api/jobs", headers=AUTH, content=b"[1]").json() == {"error": "bad_json"}
    assert http.get("/api/jobs/999", headers=AUTH).status_code == 404
    assert http.post(
        "/api/jobs", headers=AUTH, json={"kind": "score", "instance": "main"}
    ).json() == {"error": "model_required"}


def test_full_flow(api, conn):
    http, work, immich, cfg, mapping = api
    # Inventory, queued from the web page and run by the worker.
    r = http.post("/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "main"})
    assert r.status_code == 201
    assert work() == r.json()["job"]
    _seed(conn, immich)

    # A tag job always starts as a dry run.
    r = http.post("/api/jobs", headers=AUTH, json={"kind": "tag", "instance": "main"})
    dry = r.json()["job"]
    assert r.json()["mode"] == "dry_run"
    assert http.post(f"/api/jobs/{dry}/write", headers=AUTH).status_code == 409  # not run yet
    work()
    plan = http.get(f"/api/jobs/{dry}/plan", headers=AUTH).json()
    assert plan["can_write"] and plan["job"]["counts"]["tags_added"] == 6
    # By group, named as in the mapping; the job's own counts hold no names.
    assert plan["groups"] == [["Scene", 6]]
    assert not [k for k in plan["job"]["counts"] if k.startswith("tags_added.")]
    assert {c["name"] for c in plan["checks"]} >= {"safety_filter", "same_tag"}
    assert immich.writes == 0

    live = http.post(f"/api/jobs/{dry}/write", headers=AUTH).json()["job"]
    work()
    assert http.get(f"/api/jobs/{live}", headers=AUTH).json()["state"] == "done"
    assert http.get(f"/api/jobs/{live}/plan", headers=AUTH).json()["groups"] == [["Scene", 6]]
    assert all("Siftar/Scene/Sky" in immich.tag_values(a) for a in immich.asset_ids())

    hist = http.get("/api/history", headers=AUTH).json()["batches"]
    assert sum(b["changes"].get("tag.add", 0) for b in hist) == 6

    status = http.get("/api/status", headers=AUTH).json()
    assert (
        status["totals"]["items_with_siftar_tags"] == 6 and status["totals"]["undoable_jobs"] == 1
    )

    # Undo: dry run first, then live.
    u = http.post(f"/api/jobs/{live}/undo", headers=AUTH, json={}).json()
    assert u["mode"] == "dry_run"
    work()
    u = http.post(f"/api/jobs/{live}/undo", headers=AUTH, json={"live": True}).json()
    work()
    assert http.get(f"/api/jobs/{u['job']}", headers=AUTH).json()["counts"]["tags_removed"] == 6
    assert not any("Siftar/Scene/Sky" in immich.tag_values(a) for a in immich.asset_ids())
    assert http.post(f"/api/jobs/{dry}/undo", headers=AUTH, json={}).status_code == 409
    assert http.get(f"/api/jobs/{u['job']}", headers=AUTH).json()["target"] == live
    # Created tags stay on undo, so the tag batches count as fully undone.
    done = http.get("/api/history?undone=1", headers=AUTH).json()["batches"]
    assert {b["job"] for b in done} == {live}
    assert http.get("/api/status", headers=AUTH).json()["totals"]["undoable_jobs"] == 0

    audit = [r["action"] for r in conn.execute("SELECT action FROM audit ORDER BY id")]
    assert audit[:3] == ["create.inventory", "create.tag", "write.tag"]

    # Nothing from the library reaches any response.
    for path in (
        "/api/status",
        "/api/jobs",
        "/api/history",
        "/api/models",
        f"/api/jobs/{dry}/plan",
    ):
        body = http.get(path, headers=AUTH).text
        assert CANARY not in body and "Siftar/" not in body


def test_changed_mapping_pauses_the_live_run(api, conn):
    http, work, immich, cfg, mapping = api
    http.post("/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "main"})
    work()
    _seed(conn, immich)
    dry = http.post("/api/jobs", headers=AUTH, json={"kind": "tag", "instance": "main"}).json()[
        "job"
    ]
    work()
    mapping.write_text(MAPPING + "\n# changed\n")
    live = http.post(f"/api/jobs/{dry}/write", headers=AUTH).json()["job"]
    work()
    j = http.get(f"/api/jobs/{live}", headers=AUTH).json()
    assert j["state"] == "paused" and j["reason"] == "rules_changed"
    assert immich.writes == 0
    assert http.post(f"/api/jobs/{live}/stop", headers=AUTH).json()["state"] == "stopped"


def test_pause_everything(api, conn):
    http, work, *_ = api
    assert http.post("/api/pause", headers=AUTH).json() == {"paused": True}
    assert http.get("/api/status", headers=AUTH).json()["paused"]
    job = http.post(
        "/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "main"}
    ).json()["job"]
    work()
    j = http.get(f"/api/jobs/{job}", headers=AUTH).json()
    assert j["state"] == "paused" and j["reason"] == "kill_switch"
    assert http.post("/api/resume", headers=AUTH).json() == {"paused": False}
    assert (
        http.post(f"/api/jobs/{job}/continue", headers=AUTH, json={}).json()["state"] == "pending"
    )
    work()
    assert http.get(f"/api/jobs/{job}", headers=AUTH).json()["state"] == "done"
    assert http.post(f"/api/jobs/{job}/continue", headers=AUTH, json={}).status_code == 409


def test_web_page_served_with_security_headers(api):
    http, *_ = api
    page = http.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "app.js" in page.text
    for path in ("/app.js", "/accuracy.js", "/app.css", "/icon.svg", "/fonts/overpass-latin.woff2"):
        assert http.get(path).status_code == 200, path
    for r in (page, http.get("/api/status", headers=AUTH), http.get("/api/status")):
        assert "default-src 'self'" in r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-frame-options"] == "DENY"
    assert http.get("/api/status", headers=AUTH).headers["cache-control"] == "no-store"
