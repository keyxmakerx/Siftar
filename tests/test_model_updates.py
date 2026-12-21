"""Model updates: find a newer commit, fetch and test it, switch on approval, undo.

Everything runs offline: a pretend Hugging Face (testing/mock_hf.py) and the
tiny colour-scoring ONNX model from test_scoring. Pictures are generated.
"""

from __future__ import annotations

import json
import shutil

import pytest
from starlette.testclient import TestClient
from test_scoring import LABELS, install_model

from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import kv_set, tx, utcnow
from siftar.models import store as ms
from siftar.models import switch as msw
from siftar.models.fetcher import Fetcher, FetchError
from siftar.models.manifest import Manifest, dump_manifest
from siftar.models.store import ModelStatus, ModelStore
from siftar.models.update import (
    CHECK_FILE,
    candidate_version,
    check_for_updates,
    read_check,
    request_path,
    watch,
)
from siftar.rails import PAUSE_KV
from siftar.testing.mock_hf import REPO, REVISION, MockHF

NAME = "example-tagger"
NEW = "abcdef0123456789abcdef0123456789abcdef01"
NEWER = "fedcba9876543210fedcba9876543210fedcba98"
KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}


def tiny_model(tmp_path, labels=LABELS) -> tuple[bytes, bytes]:
    """The tiny ONNX model and a labels file, as bytes a hub could serve."""
    root = tmp_path / "scratch"
    m = install_model(root, labels=labels)
    final = ModelStore(root).final_dir(m)
    return (final / "model.onnx").read_bytes(), (final / "labels.csv").read_bytes()


def base_manifest(track: str | None = "main") -> Manifest:
    src = {"repo": REPO, "revision": REVISION}
    if track:
        src["track"] = track
    return Manifest.model_validate(
        {
            "name": NAME,
            "version": "1.0.0",
            "task": "tag",
            "format": "onnx",
            "output": "multilabel",
            "license": "mit",
            "source": src,
            "files": [
                {"path": "model.onnx", "role": "model"},
                {"path": "labels.csv", "role": "labels"},
            ],
            "input": {"size": 32, "layout": "nhwc", "scale": 1 / 255, "activation": "sigmoid"},
            "labels": {"category": "category", "category_names": {"0": "general"}},
        }
    )


@pytest.fixture
def hub(tmp_path):
    onnx, labels = tiny_model(tmp_path)
    hf = MockHF(files={"model.onnx": onnx, "labels.csv": labels}, lfs={"model.onnx"})
    return hf, onnx, labels


@pytest.fixture
def env(cfg, tmp_path, hub):
    """A store with version 1.0.0 fetched from the hub, and a config pointing at it."""
    hf, *_ = hub
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    c2 = Config.model_validate(raw)
    store = ModelStore(tmp_path / "models")
    store.ensure()
    with Fetcher(store, transport=hf.transport) as f:
        locked = f.lock(base_manifest())
        store.manifest_path(NAME, "1.0.0").write_text(dump_manifest(locked))
        assert f.fetch(locked).ok
    return c2, store, hf


def fetcher(store, hf):
    return Fetcher(store, transport=hf.transport)


def make_active(conn, store, version="1.0.0"):
    m = store.get_manifest(NAME, version)
    ms.record(conn, m, ModelStatus.TESTED)
    ms.activate(conn, NAME, version)


# -- the manifest's followed branch ----------------------------------------------


def test_track_round_trips_and_is_checked():
    m = base_manifest()
    assert "track" in dump_manifest(m)
    assert "track" not in dump_manifest(base_manifest(track=None))
    for bad in ("../main", "/main", ".hidden", "a b", "x" * 40):
        raw = base_manifest().model_dump(mode="json")
        raw["source"]["track"] = bad
        with pytest.raises(ValueError):
            Manifest.model_validate(raw)


def test_candidate_version():
    assert candidate_version("1.0.0", NEW) == "1.0.0+abcdef01"
    assert candidate_version("1.0.0+abcdef01", NEWER) == "1.0.0+fedcba98"
    assert len(candidate_version("x" * 32, NEW)) <= 32


# -- the fetcher's check (no database) -------------------------------------------


def test_nothing_new(env):
    _, store, hf = env
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
    assert (rep.followed, rep.found, rep.up_to_date, rep.failed) == (1, 0, 1, 0)
    assert len(store.list_manifests()) == 1


def test_new_commit_found_locked_and_fetched(env, hub, logbuf):
    _, store, hf = env
    _, onnx, labels = hub
    hf.publish(NEW, {"model.onnx": onnx, "labels.csv": labels})
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
    assert (rep.found, rep.fetched, rep.failed) == (1, 1, 0)
    cand = store.get_manifest(NAME, "1.0.0+abcdef01")
    assert cand.source.revision == NEW and cand.source.track == "main" and cand.locked
    assert store.verify_dir(cand, store.final_dir(cand)).ok
    # A receipt for the controller, and the check's counts.
    assert (store.receipts / f"{cand.key}.json").exists()
    c = read_check(store.root)
    assert c["found"] == 1 and c["fetched"] == 1
    # Running again finds nothing more and downloads nothing.
    hf.requests.clear()
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
    assert (rep.found, rep.up_to_date) == (0, 1)
    assert not any("/resolve/" in u or "/blob/" in u for u in hf.requests)
    # The log holds counts and opaque ids only.
    assert NEW not in logbuf.getvalue() and "labels.csv" not in logbuf.getvalue()


def test_pinned_models_are_not_checked(tmp_path, hub):
    hf, *_ = hub
    store = ModelStore(tmp_path / "models")
    store.ensure()
    store.manifest_path(NAME, "1.0.0").write_text(dump_manifest(base_manifest(track=None)))
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
    assert rep.followed == 0 and hf.requests == []


def test_missing_file_at_new_commit_refused(env, hub):
    _, store, hf = env
    _, onnx, _ = hub
    hf.publish(NEW, {"model.onnx": onnx})  # the labels file went away
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
    assert rep.failed == 1 and rep.codes == {"refused_listing": 1}
    assert len(store.list_manifests()) == 1


def test_tampered_new_version_never_reaches_the_store(env, hub):
    _, store, hf = env
    _, onnx, labels = hub
    hf.publish(NEW, {"model.onnx": onnx, "labels.csv": labels})
    hf.tamper.add("model.onnx")
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
    assert rep.failed == 1 and rep.fetched == 0
    assert not store.final_dir(store.get_manifest(NAME, "1.0.0+abcdef01")).exists()


def test_not_enough_disk_space_skips(env, hub, monkeypatch):
    import shutil as _sh

    from siftar.models import update as upd

    _, store, hf = env
    _, onnx, labels = hub
    hf.publish(NEW, {"model.onnx": onnx, "labels.csv": labels})
    monkeypatch.setattr(upd.shutil, "disk_usage", lambda p: _sh._ntuple_diskusage(10, 10, 10))
    with fetcher(store, hf) as f:
        rep = check_for_updates(f)
    assert rep.skipped == 1 and rep.codes == {"disk_space": 1} and rep.fetched == 0


def test_bad_head_answer(env):
    import httpx

    _, store, _ = env
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={"sha": "not-a-commit"}))
    with Fetcher(store, transport=t) as f, pytest.raises(FetchError):
        f.head(store.get_manifest(NAME, "1.0.0"))


def test_watch_checks_on_schedule_and_on_request(env, hub):
    c2, store, hf = env
    clock = [1_000_000.0]
    n = watch(
        c2, lambda: fetcher(store, hf), sleep=lambda s: None, clock=lambda: clock[0], rounds=3
    )
    assert n == 1  # first round is due; the next two are not
    request_path(store.root).parent.mkdir(parents=True, exist_ok=True)
    request_path(store.root).write_text("now")
    n = watch(
        c2, lambda: fetcher(store, hf), sleep=lambda s: None, clock=lambda: clock[0], rounds=2
    )
    assert n == 1 and not request_path(store.root).exists()
    raw = c2.model_dump(mode="json")
    raw["models"]["update_policy"] = "off"
    off = Config.model_validate(raw)
    (store.root / CHECK_FILE).unlink()
    assert watch(off, lambda: fetcher(store, hf), sleep=lambda s: None, rounds=2) == 0


# -- testing against the active version ------------------------------------------


@pytest.fixture
def two(cfg, conn, tmp_path):
    """Version 1.0.0 active, a second version downloaded, both the tiny model."""

    def setup(labels=LABELS, threshold=0.95):
        raw = cfg.model_dump(mode="json")
        raw["models"]["dir"] = str(tmp_path / "m")
        raw["models"]["agreement_threshold"] = threshold
        c2 = Config.model_validate(raw)
        store = ModelStore(tmp_path / "m")
        m1 = install_model(store.root, version="1.0.0")
        ms.record(conn, m1, ModelStatus.TESTED)
        ms.activate(conn, NAME, "1.0.0")
        m2 = install_model(store.root, version="1.1.0", labels=labels)
        ms.record(conn, m2, ModelStatus.VERIFIED)
        return c2, store

    return setup


def test_same_answers_make_it_ready(two, conn, logbuf):
    c2, store = two()
    counts = msw.tend(conn, c2, store=store)
    assert counts["ready"] == 1 and counts["switched"] == 0
    assert ms.status(conn, NAME, "1.1.0") is ModelStatus.TESTED
    assert ms.active_version(conn, NAME) == "1.0.0"  # never switched on its own
    (u,) = msw.ready(conn, c2)
    assert u["from"] == "1.0.0" and u["to"] == "1.1.0" and u["agreement_pm"] == 1000


def test_low_agreement_holds(two, conn):
    # Same outputs, labels in another order: most found labels differ.
    c2, store = two(labels=["night", "snow", "sky", "cloud", "grass", "sunset"])
    counts = msw.tend(conn, c2, store=store)
    assert counts["held"] == 1 and msw.ready(conn, c2) == []
    (h,) = msw.held_updates(conn)
    assert h["agreement_pm"] < 950 and h["self_test_passed"]


def test_losing_a_safety_label_holds(two, conn, cfg, tmp_path):
    # The active version knows a minor-indicating label; the new one dropped it.
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "m")
    raw["models"]["agreement_threshold"] = 0.01
    c2 = Config.model_validate(raw)
    store = ModelStore(tmp_path / "m")
    old = ["sky", "grass", "sunset", "night", "child", "cloud"]
    m1 = install_model(store.root, version="1.0.0", labels=old)
    ms.record(conn, m1, ModelStatus.TESTED)
    ms.activate(conn, NAME, "1.0.0")
    m2 = install_model(store.root, version="1.1.0", labels=[*old[:4], "snow", "cloud"])
    ms.record(conn, m2, ModelStatus.VERIFIED)
    msw.tend(conn, c2, store=store)
    (h,) = msw.held_updates(conn)
    assert h["safety_labels_lost"] == 1 and msw.ready(conn, c2) == []


def test_broken_new_version_held(two, conn):
    c2, store = two()
    (store.final_dir(store.get_manifest(NAME, "1.1.0")) / "model.onnx").chmod(0o644)
    (store.final_dir(store.get_manifest(NAME, "1.1.0")) / "model.onnx").write_bytes(b"\x08bad")
    assert msw.tend(conn, c2, store=store)["held"] == 1


def test_retested_when_the_active_version_changes(two, conn):
    c2, store = two()
    msw.tend(conn, c2, store=store)
    m3 = install_model(store.root, version="1.2.0")
    ms.record(conn, m3, ModelStatus.TESTED)
    ms.activate(conn, NAME, "1.2.0")
    assert msw.ready(conn, c2) == []  # compared with another version: not ready
    assert msw.tend(conn, c2, store=store)["tested"] == 1
    assert msw.ready(conn, c2)[0]["from"] == "1.2.0"


# -- switching -------------------------------------------------------------------


def test_switch_needs_a_dry_run_then_undo(two, conn, logbuf):
    c2, store = two()
    msw.tend(conn, c2, store=store)
    with pytest.raises(msw.SwitchRefused) as e:
        msw.switch(conn, c2, NAME, "1.1.0", actor="test")
    assert e.value.why is msw.Refusal.NO_DRY_RUN
    jid, p = msw.plan_switch(conn, c2, NAME, "1.1.0", actor="test")
    assert p["from"] == "1.0.0" and ms.active_version(conn, NAME) == "1.0.0"  # dry run
    sid = msw.switch(conn, c2, NAME, "1.1.0", actor="test")
    assert ms.active_version(conn, NAME) == "1.1.0"
    assert ms.status(conn, NAME, "1.0.0") is ModelStatus.RETIRED  # kept on disk
    row = conn.execute("SELECT * FROM ledger WHERE job_id = ?", (sid,)).fetchone()
    assert row["action"] == "model.switch" and row["target"] == NAME
    assert conn.execute("SELECT COUNT(*) FROM audit WHERE action = 'models.switch'").fetchone()[0]
    assert msw.last_switch(conn)["to"] == "1.1.0"
    # Undo: dry run changes nothing, live switches back.
    out = msw.undo_switch(conn, c2, sid, live=False, actor="test")
    assert out["to"] == "1.0.0" and ms.active_version(conn, NAME) == "1.1.0"
    out = msw.undo_switch(conn, c2, sid, live=True, actor="test")
    assert ms.active_version(conn, NAME) == "1.0.0"
    assert msw.last_switch(conn)["undone"]
    with pytest.raises(msw.SwitchRefused) as e:
        msw.undo_switch(conn, c2, sid, live=True, actor="test")
    assert e.value.why is msw.Refusal.NOTHING
    # The switched-off version doesn't come back as "ready" by itself.
    assert msw.ready(conn, c2) == []
    assert "1.1.0" not in logbuf.getvalue()


def test_switch_rails(two, conn):
    c2, store = two()
    msw.tend(conn, c2, store=store)
    msw.plan_switch(conn, c2, NAME, "1.1.0", actor="test")
    with tx(conn):
        kv_set(conn, PAUSE_KV, "1")
    with pytest.raises(msw.SwitchRefused) as e:
        msw.switch(conn, c2, NAME, "1.1.0", actor="test")
    assert e.value.why is msw.Refusal.PAUSED
    with tx(conn):
        kv_set(conn, PAUSE_KV, None)
        conn.execute(
            "INSERT INTO jobs(kind, mode, state, created_at, updated_at)"
            " VALUES ('score', 'live', 'running', ?, ?)",
            (utcnow(), utcnow()),
        )
    with pytest.raises(msw.SwitchRefused) as e:
        msw.switch(conn, c2, NAME, "1.1.0", actor="test")
    assert e.value.why is msw.Refusal.BUSY
    assert ms.active_version(conn, NAME) == "1.0.0"
    with pytest.raises(msw.SwitchRefused) as e:
        msw.plan_switch(conn, c2, NAME, "9.9.9", actor="test")
    assert e.value.why is msw.Refusal.NOT_READY


def test_dry_run_for_another_starting_point_does_not_count(two, conn):
    c2, store = two()
    msw.tend(conn, c2, store=store)
    msw.plan_switch(conn, c2, NAME, "1.1.0", actor="test")
    m3 = install_model(store.root, version="1.2.0")
    ms.record(conn, m3, ModelStatus.TESTED)
    ms.activate(conn, NAME, "1.2.0")
    msw.tend(conn, c2, store=store)
    with pytest.raises(msw.SwitchRefused) as e:
        msw.switch(conn, c2, NAME, "1.1.0", actor="test")
    assert e.value.why is msw.Refusal.NO_DRY_RUN


def test_undo_refused_after_another_switch(two, conn):
    c2, store = two()
    msw.tend(conn, c2, store=store)
    msw.plan_switch(conn, c2, NAME, "1.1.0", actor="test")
    sid = msw.switch(conn, c2, NAME, "1.1.0", actor="test")
    ms.rollback(conn, NAME)  # someone switched by hand since
    with pytest.raises(msw.SwitchRefused) as e:
        msw.undo_switch(conn, c2, sid, live=True, actor="test")
    assert e.value.why is msw.Refusal.CHANGED


def test_auto_policy_switches_and_can_be_undone(two, conn, cfg, tmp_path):
    c2, store = two()
    raw = c2.model_dump(mode="json")
    raw["models"]["update_policy"] = "auto"
    auto = Config.model_validate(raw)
    assert msw.tend(conn, auto, store=store)["switched"] == 1
    assert ms.active_version(conn, NAME) == "1.1.0"
    last = msw.last_switch(conn)
    msw.undo_switch(conn, auto, last["job"], live=True, actor="test")
    assert ms.active_version(conn, NAME) == "1.0.0"


def test_keep_current_and_undo(two, conn):
    c2, store = two()
    msw.tend(conn, c2, store=store)
    msw.keep_current(conn, c2, NAME, "1.1.0", undo=False, actor="test")
    assert msw.ready(conn, c2) == [] and msw.held_updates(conn)[0]["kept_by_you"]
    msw.keep_current(conn, c2, NAME, "1.1.0", undo=True, actor="test")
    assert ms.status(conn, NAME, "1.1.0") is ModelStatus.VERIFIED
    msw.tend(conn, c2, store=store)
    assert msw.ready(conn, c2)[0]["to"] == "1.1.0"


# -- the whole way round, as the brief asks ---------------------------------------


def test_found_tested_ready_switched_and_switched_back(env, hub, conn, tmp_path, logbuf):
    c2, store, hf = env
    _, onnx, labels = hub
    # 1.0.0 is in use.
    assert ms.sync_receipts(conn, store)["verified"] == 1
    make_active(conn, store)
    # Upstream publishes a new commit with the same model: the fetcher finds it.
    hf.publish(NEW, {"model.onnx": onnx, "labels.csv": labels})
    with fetcher(store, hf) as f:
        assert check_for_updates(f).fetched == 1
    # The worker records it, tests it and marks it ready. Nothing switches.
    counts = msw.tend(conn, c2, store=store)
    assert counts["verified"] == 1 and counts["ready"] == 1
    new = "1.0.0+abcdef01"
    assert ms.active_version(conn, NAME) == "1.0.0"

    http = TestClient(create_app(c2, admin_key=KEY))
    body = http.get("/api/models", headers=AUTH).json()["updates"]
    assert body["ready"][0]["to"] == new and body["last_check"]["found"] == 1
    # Switching needs the dry run first, then the live switch.
    r = http.post(
        "/api/models/switch", json={"name": NAME, "version": new, "live": True}, headers=AUTH
    )
    assert r.status_code == 409 and r.json()["error"] == "dry_run_first"
    r = http.post("/api/models/switch", json={"name": NAME, "version": new}, headers=AUTH)
    assert r.status_code == 201 and r.json()["preview"]["agreement_pm"] == 1000
    r = http.post(
        "/api/models/switch", json={"name": NAME, "version": new, "live": True}, headers=AUTH
    )
    assert r.status_code == 201
    sid = r.json()["job"]
    assert ms.active_version(conn, NAME) == new
    hist = http.get("/api/history", headers=AUTH).json()["batches"]
    assert hist[0]["job"] == sid and hist[0]["changes"] == {"model.switch": 1}
    # Switch back through the usual undo route.
    r = http.post(f"/api/jobs/{sid}/undo", json={"live": False}, headers=AUTH)
    assert r.status_code == 200 and r.json()["to"] == "1.0.0"
    assert ms.active_version(conn, NAME) == new
    r = http.post(f"/api/jobs/{sid}/undo", json={"live": True}, headers=AUTH)
    assert r.status_code == 201 and ms.active_version(conn, NAME) == "1.0.0"
    assert http.get("/api/models", headers=AUTH).json()["updates"]["last_switch"]["undone"]
    http.close()
    for secret in (NEW, "labels.csv", "model.onnx", str(tmp_path)):
        assert secret not in logbuf.getvalue()


def test_check_now_from_the_web_page(env, conn):
    c2, store, _ = env
    http = TestClient(create_app(c2, admin_key=KEY))
    r = http.post("/api/models/check", headers=AUTH)
    assert r.status_code == 202 and request_path(store.root).exists()
    assert http.get("/api/models", headers=AUTH).json()["updates"]["checking"]
    r = http.post("/api/models/keep", json={"name": NAME, "version": "1.0.0"}, headers=AUTH)
    assert r.status_code == 409 and r.json()["error"] == "not_ready"
    r = http.post("/api/models/switch", json={"name": "Bad Name", "version": "1"}, headers=AUTH)
    assert r.status_code == 422
    http.close()


def test_check_now_without_a_writable_folder(env, conn, monkeypatch):
    from siftar.models import update as upd

    c2, *_ = env

    def nope(root):
        raise PermissionError

    monkeypatch.setattr(msw, "request_check", nope)
    http = TestClient(create_app(c2, admin_key=KEY))
    r = http.post("/api/models/check", headers=AUTH)
    assert r.status_code == 503 and r.json() == {"error": "fetcher_unreachable"}
    http.close()
    del upd


def test_cli_switch_flow(two, conn, cfg, tmp_path, monkeypatch, capsys):
    from siftar import cli

    c2, store = two()
    path = tmp_path / "siftar.toml"
    path.write_text(
        f'[siftar]\ndata_dir = "{cfg.siftar.data_dir}"\nsecrets_dir = "{cfg.siftar.secrets_dir}"\n'
        f'[models]\ndir = "{store.root}"\n'
        '[[instances]]\nname = "main"\nurl = "http://immich-server:2283"\nkey_file = "main.key"\n'
    )

    def run(*argv):
        code = cli.main(["--config", str(path), "models", *argv])
        return code, json.loads(capsys.readouterr().out)

    assert run("tend")[1]["ready"] == 1
    assert run("updates")[1]["ready"][0]["to"] == "1.1.0"
    assert run("switch", f"{NAME}@1.1.0", "--live") == (2, {"refused": "dry_run_first"})
    code, out = run("switch", f"{NAME}@1.1.0")
    assert code == 0 and out["mode"] == "dry_run"
    code, out = run("switch", f"{NAME}@1.1.0", "--live")
    assert code == 0
    assert ms.active_version(conn, NAME) == "1.1.0"
    code, out = run("undo-switch", str(out["job"]), "--live")
    assert code == 0 and ms.active_version(conn, NAME) == "1.0.0"


def test_switch_off_needs_a_dry_run_and_can_be_switched_back(two, conn, logbuf):
    c2, store = two()
    with conn:  # it passed its self-test before it was switched on
        conn.execute("UPDATE models SET test_result = '{\"passed\": true}' WHERE version = '1.0.0'")
    with pytest.raises(msw.SwitchRefused) as e:
        msw.switch_off(conn, c2, NAME, live=True, actor="test")
    assert e.value.why is msw.Refusal.NO_DRY_RUN
    out = msw.switch_off(conn, c2, NAME, live=False, actor="test")
    assert out["mode"] == "dry_run" and out["from"] == "1.0.0"
    assert ms.active_version(conn, NAME) == "1.0.0"  # the dry run changed nothing
    sid = msw.switch_off(conn, c2, NAME, live=True, actor="test")["job"]
    assert ms.active_version(conn, NAME) is None
    assert ms.status(conn, NAME, "1.0.0") is ModelStatus.TESTED
    row = conn.execute("SELECT * FROM ledger WHERE job_id = ?", (sid,)).fetchone()
    assert row["action"] == "model.switch" and row["after"] is None
    assert msw.last_switch(conn)["to"] is None
    # It can be switched on again by hand, as a first version.
    assert [(u["name"], u["from"], u["to"]) for u in msw.ready(conn, c2)][:1] == [
        (NAME, None, "1.0.0")
    ]
    with pytest.raises(msw.SwitchRefused) as e:
        msw.switch_off(conn, c2, NAME, live=False, actor="test")
    assert e.value.why is msw.Refusal.NOT_ACTIVE
    # Undo (Switch back in History) switches it on again.
    assert msw.undo_switch(conn, c2, sid, live=False, actor="test")["to"] == "1.0.0"
    msw.undo_switch(conn, c2, sid, live=True, actor="test")
    assert ms.active_version(conn, NAME) == "1.0.0"
    assert "1.0.0" not in logbuf.getvalue()


@pytest.mark.parametrize("child_labels", [True, False])
def test_switch_off_says_when_it_is_the_last_safety_model(two, conn, child_labels):
    labels = [*LABELS[:-1], "child"] if child_labels else LABELS
    c2, store = two()
    # The version in use knows (or doesn't) a label on the child-safety list.
    install_model(store.root, version="1.0.0", labels=labels)
    c = TestClient(create_app(c2, admin_key=KEY))
    r = c.post("/api/models/switch-off", headers=AUTH, json={"name": NAME, "live": False})
    assert r.status_code == 201 and r.json()["last_safety"] is child_labels
    # Unknown or already off: refused with a code.
    r = c.post("/api/models/switch-off", headers=AUTH, json={"name": "not-a-model"})
    assert r.status_code == 409 and r.json()["error"] == "not_active"
    c.close()


def test_switch_off_is_not_the_last_with_another_safety_model_mapped(two, conn, tmp_path):
    c2, store = two()
    child = [*LABELS[:-1], "child"]
    install_model(store.root, version="1.0.0", labels=child)
    # A second tagger with the same labels, on and in the mapping.
    first = store.get_manifest(NAME, "1.0.0")
    other = first.model_copy(update={"name": "second-tagger"})
    shutil.copytree(store.final_dir(first), store.final_dir(other))
    store.manifest_path("second-tagger", "1.0.0").write_text(dump_manifest(other))
    ms.record(conn, other, ModelStatus.TESTED)
    ms.activate(conn, "second-tagger", "1.0.0")
    raw = c2.model_dump(mode="json")
    raw["tagging"]["mapping"] = str(tmp_path / "map.toml")
    c3 = Config.model_validate(raw)
    rule = '[[labels]]\nmodel = "{}"\nlabel = "sky"\ntag = "Scene/Sky"\n'
    (tmp_path / "map.toml").write_text(rule.format(NAME) + rule.format("second-tagger"))
    assert msw.switch_off(conn, c3, NAME, live=False, actor="test")["last_safety"] is False
    # Not in the mapping: the tag plan never reads it, so it doesn't count.
    (tmp_path / "map.toml").write_text(rule.format(NAME))
    assert msw.switch_off(conn, c3, NAME, live=False, actor="test")["last_safety"] is True


def test_undoing_a_first_switch_on_also_says_so(two, conn):
    c2, store = two()
    install_model(store.root, version="1.0.0", labels=[*LABELS[:-1], "child"])
    with conn:
        conn.execute("UPDATE models SET test_result = '{\"passed\": true}' WHERE version = '1.0.0'")
    msw.switch_off(conn, c2, NAME, live=False, actor="test")
    msw.switch_off(conn, c2, NAME, live=True, actor="test")
    msw.plan_switch(conn, c2, NAME, "1.0.0", actor="test")
    on = msw.switch(conn, c2, NAME, "1.0.0", actor="test")
    out = msw.undo_switch(conn, c2, on, live=False, actor="test")
    assert out["to"] is None and out["last_safety"] is True
