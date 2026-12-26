"""Tag your library: the steps run in order, stop at the preview, and say where they are."""

from __future__ import annotations

import shutil

import pytest
from starlette.testclient import TestClient
from test_scoring import install_model, png
from test_tagging import MAPPING

from siftar import steps
from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.instances import make_client
from siftar.models import store as ms
from siftar.models.manifest import dump_manifest
from siftar.tagging import scores
from siftar.testing.mock_immich import MockImmich
from siftar.worker import run_one

KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}
NAME = "example-tagger"


class Env:
    def __init__(self, cfg, conn, breaker, clock, tmp_path):
        self.conn, self.clock, self.breaker = conn, clock, breaker
        self.mapping = tmp_path / "mapping.toml"
        self.mapping.write_text(MAPPING)
        raw = cfg.model_dump(mode="json")
        raw["tagging"] = {"mapping": str(self.mapping)}
        raw["models"] = {"dir": str(tmp_path / "models")}
        raw["siftar"]["batch_size"] = 4
        self.cfg = Config.model_validate(raw)
        self.immich = MockImmich(n_images=6)
        # Bright blue: the tiny model says "sky".
        for aid in self.immich.asset_ids():
            self.immich.previews[aid] = png((0, 0, 255))
        self.http = TestClient(create_app(self.cfg, admin_key=KEY))

    def model(self, name: str = NAME, status: str = "active") -> None:
        if name == NAME:
            install_model(self.cfg.models.dir)
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO models(name, version, files, source, status, updated_at)"
                " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', ?, ?)",
                (name, status, utcnow()),
            )

    def client(self, cfg_, instance):
        return make_client(
            cfg_,
            cfg_.instance(instance),
            breaker=self.breaker,
            transport=self.immich.transport,
        )

    def work(self) -> int | None:
        return run_one(
            self.conn,
            self.cfg,
            client_factory=self.client,
            sleep=self.clock.sleep,
            clock=self.clock,
        )

    def work_all(self) -> list[tuple[str, str]]:
        done = []
        while (jid := self.work()) is not None:
            r = self.conn.execute("SELECT kind, state FROM jobs WHERE id = ?", (jid,)).fetchone()
            done.append((r["kind"], r["state"]))
            assert len(done) < 20
        return done

    def view(self, fresh: bool = True) -> dict:
        if fresh:  # tests change the database behind the page's back
            steps._counts.clear()
        r = self.http.get("/api/steps?instance=main", headers=AUTH)
        assert r.status_code == 200
        return r.json()

    def start(self):
        return self.http.post("/api/steps", headers=AUTH, json={"instance": "main"})


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path, logbuf):
    e = Env(cfg, conn, breaker, clock, tmp_path)
    yield e
    e.http.close()


def test_start_to_finish(env):
    env.model()
    v = env.view()
    assert v["next"] == "start" and v["found"] == {"at": None, "items": 0} and v["run"] is None

    r = env.start()
    assert r.status_code == 201 and r.json()["mode"] == "dry_run"
    assert env.view()["run"]["kind"] == "inventory"
    assert env.start().json() == {"error": "steps_running"}  # one run at a time

    env.work()  # the library check; the model is next
    v = env.view()
    assert v["next"] == "running" and v["run"]["kind"] == "score" and v["run"]["model"] == NAME
    assert v["found"]["items"] == 6
    assert (v["models"][0]["seen"], v["models"][0]["total"]) == (0, 6)

    assert env.work_all() == [("score", "done"), ("tag", "done")]
    v = env.view()
    assert v["next"] == "review" and v["preview"]["checked"] == 6
    assert v["preview"]["tags_added"] == 6 and v["preview"]["current"]
    assert v["models"][0]["seen"] == 6
    assert env.immich.writes == 0  # it stops at the preview

    env.http.post(f"/api/jobs/{v['preview']['job']}/write", headers=AUTH)
    assert env.view()["next"] == "writing"
    env.work()
    assert env.view()["next"] == "done" and env.immich.writes > 0

    # Again: nothing new, so nothing to write.
    env.start()
    assert [k for k, _ in env.work_all()] == ["inventory", "score", "tag"]
    v = env.view()
    assert v["next"] == "done" and v["preview"]["tags_added"] == 0


def test_undone_tags_ask_for_a_new_run(env):
    env.model()
    env.start()
    env.work_all()
    dry = env.view()["preview"]["job"]
    live = env.http.post(f"/api/jobs/{dry}/write", headers=AUTH).json()["job"]
    env.work()
    env.http.post(f"/api/jobs/{live}/undo", headers=AUTH, json={"live": True})
    env.work()
    v = env.view()
    assert v["preview"]["written"]["undone"] and v["next"] == "start"


def test_a_paused_step_holds_up_the_rest(env):
    env.model()
    first = env.start().json()["job"]
    env.http.post("/api/pause", headers=AUTH)
    assert env.work() == first and env.work() is None  # no preview on half the scores
    v = env.view()
    assert v["next"] == "paused" and v["run"]["job"] == first

    # Continue carries on with the steps after it.
    env.http.post("/api/resume", headers=AUTH)
    env.http.post(f"/api/jobs/{first}/continue", headers=AUTH, json={})
    assert [k for k, _ in env.work_all()] == ["inventory", "score", "tag"]


def test_starting_again_gives_up_a_paused_run(env):
    env.model()
    first = env.start().json()["job"]
    env.http.post("/api/pause", headers=AUTH)
    env.work()
    env.http.post("/api/resume", headers=AUTH)
    assert env.start().status_code == 201
    row = env.conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (first,)).fetchone()
    assert tuple(row) == ("failed", "operator")
    assert [k for k, _ in env.work_all()] == ["inventory", "score", "tag"]


def test_a_stopped_step_ends_the_run(env):
    env.model()
    env.start()
    env.work()
    job = env.view()["run"]["job"]
    env.http.post(f"/api/jobs/{job}/stop", headers=AUTH)
    assert env.work() is None
    v = env.view()
    assert v["next"] == "stopped" and [x["job"] for x in v["stopped"]] == [job]
    # Going on finishes the steps as if nothing happened.
    env.http.post(f"/api/jobs/{job}/continue", headers=AUTH, json={})
    assert env.view()["next"] == "running"
    assert [k for k, _ in env.work_all()] == ["score", "tag"]
    assert env.view()["next"] == "review"


def test_starting_the_steps_again_replaces_a_stopped_one(env):
    env.model()
    env.start()
    env.work()
    job = env.view()["run"]["job"]
    env.http.post(f"/api/jobs/{job}/stop", headers=AUTH)
    assert env.start().status_code == 201
    r = env.http.post(f"/api/jobs/{job}/continue", headers=AUTH, json={})
    assert (r.status_code, r.json()) == (409, {"error": "stopped_replaced"})


def test_ordinary_jobs_start_nothing_else(env):
    env.model()
    env.http.post("/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "main"})
    assert env.work_all() == [("inventory", "done")]


def test_every_model_in_the_mapping_looks_once(env):
    env.model()
    env.model("other-tagger")
    env.mapping.write_text(
        MAPPING + '[[labels]]\nmodel = "other-tagger"\nlabel = "sky"\ntag = "Scene/Sky"\n'
    )
    env.start()
    env.work()
    assert env.view()["run"]["model"] == NAME
    env.work()
    # The next one has no files here, so it fails, and no preview follows.
    assert env.view()["run"]["model"] == "other-tagger"
    assert env.work_all() == [("score", "failed")]
    v = env.view()
    assert v["next"] == "start"
    assert {m["name"]: m["seen"] for m in v["models"]} == {NAME: 6, "other-tagger": 0}


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        (lambda e: e.mapping.unlink(), "mapping_missing"),
        (lambda e: e.mapping.write_text("[["), "mapping_invalid"),
        (lambda e: None, "no_models"),
        (lambda e: e.model("other-tagger"), "models_not_mapped"),
    ],
)
def test_says_why_it_cannot_start(env, setup, code):
    setup(env)
    v = env.view()
    assert v["next"] == "blocked" and v["blocked"] == code
    r = env.start()
    assert r.status_code == 422 and r.json() == {"error": code}
    assert env.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_a_model_without_mapping_lines_is_named(env):
    env.model()
    env.model("other-tagger")
    assert env.view()["not_mapped"] == ["other-tagger"]


def test_preview_goes_out_of_date(env):
    env.model()
    env.start()
    env.work_all()
    assert env.view()["next"] == "review"
    env.mapping.write_text(MAPPING.replace("0.4", "0.5"))
    v = env.view()
    assert not v["preview"]["current"] and v["next"] == "start"


def test_unreadable_items_do_not_hold_up_the_steps(env):
    env.model()
    env.start()
    env.work_all()
    with tx(env.conn):
        env.conn.execute("DELETE FROM scores WHERE asset_id = ?", (env.immich.asset_ids()[0],))
    assert env.view()["next"] == "start"
    with tx(env.conn):
        env.conn.execute(
            "UPDATE assets SET status = 'parked' WHERE asset_id = ?", (env.immich.asset_ids()[0],)
        )
    v = env.view()
    assert v["models"][0]["failed"] == 1 and v["next"] == "review"


def test_items_gone_from_the_library_are_not_counted(env):
    env.model()
    env.start()
    env.work_all()
    with tx(env.conn):
        env.conn.execute(
            "INSERT INTO assets(instance, asset_id, type, seen_at)"
            " VALUES ('main', 'gone', 'image', '2000-01-01T00:00:00+00:00')"
        )
        scores.put(env.conn, "main", "gone", NAME, "1.0.0", {"sky": 0.9})
    v = env.view()
    assert v["found"]["items"] == 6 and v["models"][0]["total"] == v["models"][0]["seen"] == 6


def test_a_sound_model_counts_videos_only(env, monkeypatch):
    env.model()
    env.start()
    env.work_all()
    with tx(env.conn):
        env.conn.execute(
            "UPDATE assets SET type = 'video' WHERE asset_id = ?", (env.immich.asset_ids()[0],)
        )
        env.conn.execute("DELETE FROM kv WHERE key = ?", (steps.MODELS_KV,))
    monkeypatch.setattr("siftar.scoring.sound.is_sound", lambda m: True)
    steps.note_models(env.conn, env.cfg)
    m = env.view()["models"][0]
    assert m["videos_only"] and m["total"] == 1


def _safety_model(env) -> None:
    """A second model, not in the mapping, that says "child" for one picture."""
    m = install_model(env.cfg.models.dir, labels=["child", "grass", "sunset", "night", "snow", "x"])
    store = ms.ModelStore(env.cfg.models.dir)
    other = m.model_copy(update={"name": "other-tagger"})
    shutil.copytree(store.final_dir(m), store.final_dir(other))
    store.manifest_path("other-tagger", "1.0.0").write_text(dump_manifest(other))
    env.model()  # writes the ordinary labels back under its own name
    env.model("other-tagger")


def test_a_safety_model_outside_the_mapping_still_looks(env):
    # It says "child" for blue pictures; make all but one of them green.
    _safety_model(env)
    flagged, *rest = env.immich.asset_ids()
    for aid in rest:
        env.immich.previews[aid] = png((0, 255, 0))
    env.mapping.write_text(
        MAPPING + '[[labels]]\nmodel = "example-tagger"\nlabel = "grass"\ntag = "Scene/Grass"\n'
    )
    env.start()
    assert env.work_all() == [
        ("inventory", "done"),
        ("score", "done"),
        ("score", "done"),
        ("tag", "done"),
    ]
    v = env.view()
    assert v["next"] == "review" and v["not_mapped"] == []
    assert {m["name"]: (m["seen"], m["safety_only"]) for m in v["models"]} == {
        NAME: (6, False),
        "other-tagger": (6, True),
    }
    counts = env.http.get(f"/api/jobs/{v['preview']['job']}", headers=AUTH).json()["counts"]
    assert counts["assets_safety_skipped"] == 1 and counts["assets_changed"] == 5


def test_a_safety_model_alone_does_not_count_as_mapped(env):
    _safety_model(env)
    with tx(env.conn):
        env.conn.execute("UPDATE models SET status = 'retired' WHERE name = ?", (NAME,))
    steps.note_models(env.conn, env.cfg)
    assert env.view()["blocked"] == "models_not_mapped"


def test_a_model_that_cannot_be_read_counts_as_a_safety_model(env):
    env.model()
    env.model("other-tagger")
    steps.note_models(env.conn, env.cfg)
    v = env.view()
    assert v["not_mapped"] == [] and v["models"][1]["safety_only"]


def test_counts_are_kept_for_a_moment(env, monkeypatch):
    env.model()
    env.start()
    env.work()  # the library check; the model is queued
    now = [100.0]
    monkeypatch.setattr(steps.time, "monotonic", lambda: now[0])
    calls = []
    real = steps._looked
    monkeypatch.setattr(steps, "_looked", lambda *a: calls.append(1) or real(*a))
    env.view()
    env.view(fresh=False)
    assert len(calls) == 1
    now[0] += steps.COUNTS_S
    env.view(fresh=False)
    assert len(calls) == 2
    env.work()  # a job ended: counted again at once
    assert env.view(fresh=False)["models"][0]["seen"] == 6
    assert len(calls) == 3


def test_unknown_server_and_sign_in(env):
    assert env.http.get("/api/steps?instance=nope", headers=AUTH).status_code == 404
    assert env.http.get("/api/steps?instance=main").status_code == 401
    r = env.http.post("/api/steps", headers=AUTH, json={"instance": "nope"})
    assert r.status_code == 404
    assert ms.active_version(env.conn, NAME) is None


# -- dismissing a finished dry run ---------------------------------------------------


def _post(env, path: str, body: dict | None = None) -> tuple[int, dict]:
    r = env.http.post(f"/api/jobs/{path}", headers=AUTH, json=body or {})
    return r.status_code, r.json()


def _preview(env) -> int:
    env.model()
    env.start()
    env.work_all()
    v = env.view()
    assert v["next"] == "review" and not v["preview"]["dismissed"]
    return v["preview"]["job"]


def test_a_dismissed_preview_lets_you_start_again(env):
    job = _preview(env)
    at = env.http.get(f"/api/jobs/{job}", headers=AUTH).json()["updated_at"]
    assert _post(env, f"{job}/dismiss") == (200, {"job": job, "dismissed": True})
    assert _post(env, f"{job}/dismiss")[0] == 200  # a second click changes nothing
    v = env.view()
    assert v["next"] == "start" and v["preview"]["dismissed"]

    j = env.http.get(f"/api/jobs/{job}", headers=AUTH).json()
    assert j["dismissed"] and j["state"] == "done" and j["updated_at"] == at
    assert not env.http.get(f"/api/jobs/{job}/plan", headers=AUTH).json()["can_write"]
    assert _post(env, f"{job}/write") == (409, {"error": "dismissed"})
    assert env.work() is None and env.immich.writes == 0

    assert env.start().status_code == 201
    env.work_all()
    v = env.view()
    assert v["next"] == "review" and v["preview"]["job"] > job
    assert _post(env, f"{v['preview']['job']}/write")[0] == 201
    env.work()
    assert env.view()["next"] == "done" and env.immich.writes > 0


def test_a_dismissed_preview_can_be_put_back(env):
    job = _preview(env)
    _post(env, f"{job}/dismiss")
    assert _post(env, f"{job}/dismiss", {"dismissed": False}) == (
        200,
        {"job": job, "dismissed": False},
    )
    assert env.view()["next"] == "review"
    assert _post(env, f"{job}/write")[0] == 201
    # Written, or on its way: too late to dismiss.
    assert _post(env, f"{job}/dismiss") == (409, {"error": "already_written"})
    env.work()
    assert _post(env, f"{job}/dismiss") == (409, {"error": "already_written"})
    actions = [r["action"] for r in env.conn.execute("SELECT action FROM audit ORDER BY id")]
    assert [a for a in actions if a.startswith("dismiss")] == ["dismiss", "dismiss.back"]


def test_only_a_finished_dry_run_that_waits_can_be_dismissed(env):
    job = _preview(env)
    look = env.conn.execute("SELECT id FROM jobs WHERE kind = 'score'").fetchone()["id"]
    assert _post(env, f"{look}/dismiss") == (409, {"error": "not_dismissable"})
    live = _post(env, f"{job}/write")[1]["job"]
    assert _post(env, f"{live}/dismiss") == (409, {"error": "not_dismissable"})
    env.work()
    assert _post(env, f"{live}/dismiss") == (409, {"error": "not_dismissable"})
    assert _post(env, "999/dismiss")[0] == 404
    undo = _post(env, f"{live}/undo")[1]["job"]
    assert _post(env, f"{undo}/dismiss") == (409, {"error": "not_dismissable"})  # still queued
    env.work()
    assert _post(env, f"{undo}/dismiss")[0] == 200


def test_a_dismissed_dry_run_does_not_count_as_seen(env):
    from siftar import autotag
    from siftar.jobs import JobKind, recent_dry_run

    first = _preview(env)
    version = env.conn.execute("SELECT rules_version FROM jobs WHERE id = ?", (first,)).fetchone()[
        0
    ]

    def counts() -> tuple[bool, bool]:
        seen = autotag.passed_dry_run(
            env.conn, env.cfg, "main", autotag.fingerprint(env.conn, env.cfg, "main")
        )
        return recent_dry_run(env.conn, JobKind.TAG, "main", version, 72), seen is not None

    assert counts() == (True, True)
    _post(env, f"{first}/dismiss")
    assert counts() == (False, False)
    _post(env, f"{first}/dismiss", {"dismissed": False})
    assert counts() == (True, True)


def test_a_stopped_real_run_waits_for_its_dismissed_dry_run(env):
    from siftar.jobs import stop_now

    job = _preview(env)
    live = _post(env, f"{job}/write")[1]["job"]
    with tx(env.conn):
        row = env.conn.execute("SELECT * FROM jobs WHERE id = ?", (live,)).fetchone()
        stop_now(env.conn, row, keep=True)
    assert env.view()["next"] == "review"
    assert _post(env, f"{job}/dismiss")[0] == 200
    assert env.view()["next"] == "start"
    assert _post(env, f"{live}/continue") == (409, {"error": "stopped_dismissed"})
    _post(env, f"{job}/dismiss", {"dismissed": False})
    assert _post(env, f"{live}/continue")[0] == 200


def test_the_dismissed_migration(tmp_path, monkeypatch):
    import siftar.db as db
    from siftar.db.schema import MIGRATIONS

    c = db.connect(tmp_path / "old.db")
    monkeypatch.setattr(db, "MIGRATIONS", MIGRATIONS[:32])
    monkeypatch.setattr(db, "SCHEMA_VERSION", 32)
    assert db.migrate(c) == 32
    c.execute(
        "INSERT INTO jobs(kind, mode, state, created_at, updated_at)"
        " VALUES ('tag', 'dry_run', 'done', 'x', 'x')"
    )
    monkeypatch.undo()
    assert db.migrate(c) == len(MIGRATIONS) - 32
    assert c.execute("SELECT dismissed_at FROM jobs").fetchone()[0] is None
    c.close()
