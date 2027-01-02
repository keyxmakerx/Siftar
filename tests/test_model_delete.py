"""Deleting a model: dry run, rails, the fetcher's removal, and what stays."""

from __future__ import annotations

import json
import os

import pytest
from starlette.testclient import TestClient
from test_model_updates import AUTH, KEY, NAME, env, fetcher, hub  # noqa: F401

from siftar.api.app import create_app
from siftar.db import kv_set, tx, utcnow
from siftar.models import catalogue
from siftar.models import delete as md
from siftar.models import store as ms
from siftar.models import switch as msw
from siftar.models.store import ModelStatus
from siftar.models.update import check_for_updates, watch
from siftar.rails import PAUSE_KV
from siftar.tagging import scores

V = "1.0.0"
Refusal = msw.Refusal


@pytest.fixture
def on(env, conn):  # noqa: F811
    """Version 1.0.0 fetched, recorded, tested and switched on."""
    c2, store, hf = env
    msw.tend(conn, c2, store=store)
    msw.plan_switch(conn, c2, NAME, V, actor="test")
    msw.switch(conn, c2, NAME, V, actor="test")
    return c2, store, hf


def delete(conn, c2, *, live):
    return md.delete(conn, c2, NAME, V, live=live, actor="test")


def refusal(conn, c2, *, live=True):
    with pytest.raises(msw.SwitchRefused) as e:
        delete(conn, c2, live=live)
    return e.value.why


def running(conn, kind):
    with tx(conn):
        conn.execute("DELETE FROM jobs WHERE state = 'running'")
        conn.execute(
            "INSERT INTO jobs(kind, mode, state, counters, params, created_at, updated_at)"
            " VALUES (?, 'live', 'running', '{}', '{}', ?, ?)",
            (kind, utcnow(), utcnow()),
        )


def test_the_whole_way_round(on, conn, logbuf):
    c2, store, hf = on
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
        conn.execute(
            "INSERT INTO assets(instance, asset_id, type, seen_at)"
            " VALUES ('main', 'a1', 'image', ?)",
            (utcnow(),),
        )
        scores.put(conn, "main", "a1", NAME, V, {"child": 0.99})
    assert scores.safety_flagged(conn, "main", "a1")
    http = TestClient(create_app(c2, admin_key=KEY))

    def post(live):
        return http.post(
            "/api/models/delete", json={"name": NAME, "version": V, "live": live}, headers=AUTH
        )

    r = post(True)
    assert r.status_code == 409 and r.json()["error"] == "dry_run_first"
    out = post(False).json()
    assert out["on"] and out["bytes"] > 0 and out["assets_scored"] == 1
    assert out["can_add_again"] is False
    assert ms.active_version(conn, NAME) == V and not md.waiting(store.root)

    job = post(True).json()["job"]
    assert ms.status(conn, NAME, V) is ModelStatus.DELETING
    assert post(False).json()["error"] == "model_deleted"
    assert http.get("/api/models", headers=AUTH).json()["models"][0]["status"] == "deleting"
    # The worker neither records it again from its receipt nor drops it too soon.
    msw.tend(conn, c2, store=store)
    assert ms.status(conn, NAME, V) is ModelStatus.DELETING

    assert watch(c2, lambda: fetcher(store, hf), rounds=1, clock=lambda: 0.0) == 0
    for d in (store.store, store.staging, store.manifests, store.receipts):
        assert list(d.iterdir()) == [], d.name
    assert not md.waiting(store.root)
    # Gone from the page at once, even while the worker is busy with a long job.
    assert http.get("/api/models", headers=AUTH).json()["models"] == []
    msw.tend(conn, c2, store=store)
    assert ms.status(conn, NAME, V) is None
    # What the model stopped stays stopped.
    assert scores.safety_flagged(conn, "main", "a1")

    hist = http.get("/api/history", headers=AUTH).json()["batches"]
    assert hist[0]["job"] == job and hist[0]["changes"] == {"model.delete": 1}
    assert hist[0]["undoable"] == 0
    r = http.post(f"/api/jobs/{job}/undo", json={"live": True}, headers=AUTH)
    assert r.status_code == 409 and r.json()["error"] == "cannot_undo"
    http.close()
    assert "model.onnx" not in logbuf.getvalue() and "labels.csv" not in logbuf.getvalue()


def test_rails(on, conn):
    c2, *_ = on
    delete(conn, c2, live=False)
    running(conn, "tag")
    assert refusal(conn, c2) is Refusal.BUSY
    running(conn, "caption")
    assert refusal(conn, c2) is Refusal.BUSY
    with tx(conn):
        conn.execute("DELETE FROM jobs WHERE state = 'running'")
        kv_set(conn, PAUSE_KV, "1")
    assert refusal(conn, c2) is Refusal.PAUSED
    with tx(conn):
        conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KV,))
    # Switched off since the dry run: that one showed something else.
    msw.switch_off(conn, c2, NAME, live=False, actor="test")
    off = msw.switch_off(conn, c2, NAME, live=True, actor="test")["job"]
    assert refusal(conn, c2) is Refusal.NO_DRY_RUN
    # A scoring job can't be using a model that is off.
    running(conn, "score")
    assert delete(conn, c2, live=False)["on"] is False
    delete(conn, c2, live=True)
    # Nothing to switch back to, and the page doesn't offer it.
    with pytest.raises(msw.SwitchRefused) as e:
        msw.undo_switch(conn, c2, off, live=False, actor="test")
    assert e.value.why is Refusal.DELETED
    assert msw.last_switch(conn)["can_switch_back"] is False


def test_nothing_changes_if_the_note_cannot_be_left(on, conn, monkeypatch):
    c2, store, _ = on
    delete(conn, c2, live=False)
    monkeypatch.setattr(md, "_note", lambda *a: store.manifest_path(NAME, V) / "x" / "y")
    http = TestClient(create_app(c2, admin_key=KEY))
    body = {"name": NAME, "version": V, "live": True}
    r = http.post("/api/models/delete", json=body, headers=AUTH)
    assert r.status_code == 503 and r.json()["error"] == "fetcher_unreachable"
    http.close()
    assert ms.active_version(conn, NAME) == V
    assert conn.execute("SELECT 1 FROM ledger WHERE action = 'model.delete'").fetchone() is None


def test_a_removal_that_fails_is_tried_again(on, conn, monkeypatch):
    c2, store, _ = on
    delete(conn, c2, live=False)
    delete(conn, c2, live=True)

    def nope(folder):
        raise PermissionError

    with monkeypatch.context() as mp:
        mp.setattr(ms, "rmtree_read_only", nope)
        assert md.take_deletes(store) == 0
    assert md.waiting(store.root) == {(NAME, V)} and md.reap(conn, store.root) == 0
    assert md.take_deletes(store) == 1 and md.reap(conn, store.root) == 1


@pytest.mark.skipif(os.geteuid() != 0, reason="drops from root to an ordinary user")
def test_read_only_folders_are_removed_by_an_ordinary_user(tmp_path):
    d = tmp_path / "v"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "f").write_text("x")
    for p in (tmp_path, d / "sub" / "f", d / "sub", d):
        os.chown(p, 1000, 1000)
    (d / "sub").chmod(0o555)
    d.chmod(0o555)
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.chdir(tmp_path)
            os.setuid(1000)
            ms.rmtree_read_only(type(d)("v"))
            code = 0
        finally:
            os._exit(code)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0 and not d.exists()


def test_only_well_formed_notes_count(on):
    _, store, _ = on
    d = store.root / "requests"
    d.mkdir(exist_ok=True)
    for bad in ("delete-..@1", "delete-x", "delete-x@", "delete-x@..", "delete-X@1"):
        (d / bad).write_text("")
    assert md.waiting(store.root) == set() and md.take_deletes(store) == 0


def test_a_deleted_newest_version_is_not_fetched_again(on, conn, hub):  # noqa: F811
    _, store, hf = on
    _, onnx, labels = hub
    new = "abcdef0123456789abcdef0123456789abcdef01"
    hf.publish(new, {"model.onnx": onnx, "labels.csv": labels})
    with fetcher(store, hf) as f:
        assert check_for_updates(f).fetched == 1
    md._note(store.root, NAME, "1.0.0+abcdef01").parent.mkdir(exist_ok=True)
    md._note(store.root, NAME, "1.0.0+abcdef01").write_text("")
    assert md.take_deletes(store) == 1
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
        assert (rep.found, rep.fetched, rep.up_to_date) == (0, 0, 1)
        # A newer one still comes.
        hf.publish("f" * 40, {"model.onnx": onnx, "labels.csv": labels})
        assert check_for_updates(f).fetched == 1


def test_a_catalogue_model_can_be_added_again(cfg, conn, tmp_path):
    c2 = cfg.model_copy(update={"models": cfg.models.model_copy(update={"dir": tmp_path / "m"})})
    store = ms.ModelStore(tmp_path / "m")
    e = catalogue.entries()[0]
    name, version = e.name, e.manifest.version
    catalogue.add(store, name)
    ms.record(conn, e.manifest, ModelStatus.HELD)
    fetched = {name: {"version": version, "state": "fetched", "at": "2026-01-01T00:00:00+00:00"}}
    catalogue._write_status(store.root, fetched)
    with tx(conn):  # the worker's older copy
        kv_set(conn, msw.CATALOGUE_KV, json.dumps(fetched))

    def state():
        return next(x for x in catalogue.overview(conn, store.root) if x["name"] == name)["state"]

    assert md.delete(conn, c2, name, version, live=False, actor="test")["can_add_again"]
    md.delete(conn, c2, name, version, live=True, actor="test")
    assert state() == "deleting"
    http = TestClient(create_app(c2, admin_key=KEY))
    r = http.post("/api/models/catalogue", json={"name": name}, headers=AUTH)
    assert r.status_code == 409 and r.json()["error"] == "model_deleting"
    md.take_deletes(store)
    assert state() == "not_added"
    r = http.post("/api/models/catalogue", json={"name": name}, headers=AUTH)
    assert r.status_code == 202 and state() == "waiting"
    http.close()
    catalogue.take_requests(store)
    md.reap(conn, store.root)
    assert ms.status(conn, name, version) is None and store.get_manifest(name, version)


def test_keep_current_holds_while_the_worker_tends(on, conn):
    c2, store, _ = on
    msw.switch_off(conn, c2, NAME, live=False, actor="test")
    msw.switch_off(conn, c2, NAME, live=True, actor="test")
    assert msw.ready(conn, c2)[0]["switched_off"] is True
    msw.keep_current(conn, c2, NAME, V, undo=False, actor="test")
    msw.tend(conn, c2, store=store)
    assert ms.status(conn, NAME, V) is ModelStatus.HELD
    msw.keep_current(conn, c2, NAME, V, undo=True, actor="test")
    msw.tend(conn, c2, store=store)
    assert ms.status(conn, NAME, V) is ModelStatus.TESTED


@pytest.fixture
def outvoted(on, conn):
    """1.0.0 is on and stopped an item that 1.1.0 scored later and didn't flag."""
    c2, store, _ = on
    raw = store.get_manifest(NAME, V).model_copy(update={"version": "1.1.0"})
    ms.record(conn, raw, ModelStatus.RETIRED)
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
        conn.execute(
            "INSERT INTO assets(instance, asset_id, type, seen_at)"
            " VALUES ('main', 'a1', 'image', ?)",
            (utcnow(),),
        )
        scores.put(conn, "main", "a1", NAME, V, {"child": 0.99})
        scores.put(conn, "main", "a1", NAME, "1.1.0", {"child": 0.0})
        conn.execute("UPDATE scores SET created_at = '2020' WHERE model_version = ?", (V,))
    assert scores.safety_flagged(conn, "main", "a1")
    return c2, store


def test_deleting_keeps_an_item_a_later_version_did_not_flag(outvoted, conn):
    c2, store = outvoted
    delete(conn, c2, live=False)
    delete(conn, c2, live=True)
    assert scores.safety_flagged(conn, "main", "a1")
    md.take_deletes(store)
    md.reap(conn, store.root)
    assert ms.status(conn, NAME, V) is None and scores.safety_flagged(conn, "main", "a1")


def test_switching_off_keeps_it_too(outvoted, conn):
    c2, _ = outvoted
    msw.switch_off(conn, c2, NAME, live=False, actor="test")
    off = msw.switch_off(conn, c2, NAME, live=True, actor="test")["job"]
    assert scores.safety_flagged(conn, "main", "a1")
    msw.undo_switch(conn, c2, off, live=True, actor="test")
    assert scores.safety_flagged(conn, "main", "a1")


def test_undoing_the_switch_on_keeps_it_too(outvoted, conn):
    c2, _ = outvoted
    on_job = msw.last_switch(conn)["job"]
    msw.undo_switch(conn, c2, on_job, live=True, actor="test")
    assert ms.active_version(conn, NAME) is None
    assert scores.safety_flagged(conn, "main", "a1")
