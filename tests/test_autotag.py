"""Tag new uploads: the switch, the dry-run gate, polling, batches, rails, undo.

Immich is the in-memory mock. The model is the tiny colour-scoring ONNX graph
from test_scoring, and every picture is a generated flat colour. Nothing here
is a real photo.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil

import httpx
import pytest
from starlette.testclient import TestClient
from test_scoring import install_model, png

from siftar import autotag
from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import connect, kv_set, tx, utcnow
from siftar.immich.client import Identity
from siftar.instances import make_client, pin
from siftar.inventory import run_inventory
from siftar.jobs import JobState, job_row
from siftar.ledger import Action
from siftar.models.manifest import dump_manifest
from siftar.models.store import ModelStore
from siftar.rails import PAUSE_KV, PauseReason
from siftar.scoring.job import run_score_job
from siftar.server_settings import set_patches
from siftar.tagging.job import run_tag_job
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.undo import run_undo
from siftar.worker import run_one, tend_autotag

NAME = "example-tagger"
# Every generated picture scores "cloud" at about 0.38, so it always lands.
MAPPING = f"""
[families.Scene]
threshold = 0.3
max = 3
[[labels]]
model = "{NAME}"
label = "sky"
tag = "Scene/Sky"
[[labels]]
model = "{NAME}"
label = "grass"
tag = "Scene/Grass"
[[labels]]
model = "{NAME}"
label = "cloud"
tag = "Scene/{CANARY}"
"""
KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}


def _later(minutes: float) -> str:
    t = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=minutes)
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Env:
    def __init__(self, cfg: Config, conn, breaker, clock, immich: MockImmich) -> None:
        self.cfg = cfg
        self.conn = conn
        self.breaker = breaker
        self.clock = clock
        self.immich = immich
        self.client = self.factory(cfg, "main")

    def factory(self, cfg: Config, name: str):
        return make_client(
            cfg, cfg.instance(name), breaker=self.breaker, transport=self.immich.transport
        )

    def kw(self) -> dict:
        return {"sleep": self.clock.sleep, "clock": self.clock}

    def backfill(self) -> None:
        """The full first run: check the library, score, tag dry run, tag for real."""
        run_inventory(self.conn, self.cfg, "main", self.client, **self.kw())
        run_score_job(self.conn, self.cfg, "main", self.client, NAME, **self.kw())
        self.dry_run()
        run_tag_job(self.conn, self.cfg, "main", self.client, live=True, **self.kw())

    def dry_run(self) -> int:
        jid, res = run_tag_job(self.conn, self.cfg, "main", self.client, live=False, **self.kw())
        assert res.state is JobState.DONE
        return jid

    def tend(self) -> None:
        autotag.tend(self.conn, self.cfg, self.factory, force=True)

    def work(self) -> list[int]:
        """Run every queued job, as the worker would."""
        ran = []
        while (
            jid := run_one(self.conn, self.cfg, client_factory=self.factory, **self.kw())
        ) is not None:
            ran.append(jid)
        return ran

    def view(self) -> dict:
        return autotag.view(self.conn, self.cfg, "main")

    def tags(self, asset_id: str) -> set[str]:
        return {t for t in self.immich.tag_values(asset_id) if t.startswith("Siftar/")}


def _cfg(cfg: Config, tmp_path, **over) -> Config:
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["tagging"]["mapping"] = str(tmp_path / "mapping.toml")
    raw["siftar"]["batch_size"] = 4
    raw["video"] = {"enabled": False}
    for section, values in over.items():
        raw.setdefault(section, {}).update(values)
    (tmp_path / "mapping.toml").write_text(MAPPING)
    return Config.model_validate(raw)


def _activate(conn, version: str) -> None:
    with tx(conn):
        conn.execute("UPDATE models SET status = 'retired' WHERE name = ?", (NAME,))
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, ?, '[]', 'hf:x/y@0', 'active', ?)"
            " ON CONFLICT(name, version) DO UPDATE SET status = 'active'",
            (NAME, version, utcnow()),
        )


def _make_env(cfg, conn, breaker, clock, tmp_path, **over) -> Env:
    c = _cfg(cfg, tmp_path, **over)
    install_model(tmp_path / "models")
    _activate(conn, "1.0.0")
    return Env(c, conn, breaker, clock, MockImmich(n_images=6))


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    e = _make_env(cfg, conn, breaker, clock, tmp_path)
    yield e
    e.client.close()


@pytest.fixture
def on(env):
    env.backfill()
    autotag.switch_on(env.conn, env.cfg, "main")
    return env


# -- the switch and its gate --------------------------------------------------------


def test_off_by_default(env):
    env.backfill()
    v = env.view()
    assert v["on"] is False and v["state"] == "off"
    env.immich.add_uploads(2, updated_at=_later(1))
    calls = env.immich.calls
    env.tend()
    assert env.conn.execute("SELECT COUNT(*) FROM autotag_queue").fetchone()[0] == 0
    assert env.immich.calls == calls  # nothing asked of Immich for an off server


def test_switch_on_needs_a_dry_run_of_these_models(env):
    with pytest.raises(autotag.CannotSwitchOn) as exc:
        autotag.switch_on(env.conn, env.cfg, "main")
    assert exc.value.reason is autotag.Refused.DRY_RUN_REQUIRED
    env.dry_run()
    # A dry run alone isn't enough: tagging must have run once in full.
    with pytest.raises(autotag.CannotSwitchOn) as exc:
        autotag.switch_on(env.conn, env.cfg, "main")
    assert exc.value.reason is autotag.Refused.NEEDS_BACKFILL
    assert env.view()["refused"] == "needs_backfill"
    env.backfill()
    st = autotag.switch_on(env.conn, env.cfg, "main")
    assert st["on"] and st["cursor"]
    assert env.view()["state"] == "watching"


def test_old_dry_runs_do_not_count(env):
    env.backfill()
    with tx(env.conn):
        env.conn.execute("UPDATE jobs SET updated_at = '2020-01-01T00:00:00+00:00'")
    with pytest.raises(autotag.CannotSwitchOn) as exc:
        autotag.switch_on(env.conn, env.cfg, "main")
    assert exc.value.reason is autotag.Refused.DRY_RUN_REQUIRED


def test_no_mapping_refused(env, tmp_path):
    (tmp_path / "mapping.toml").unlink()
    with pytest.raises(autotag.CannotSwitchOn) as exc:
        autotag.switch_on(env.conn, env.cfg, "main")
    assert exc.value.reason is autotag.Refused.MAPPING_MISSING


def test_starts_where_the_backfill_started(env):
    env.backfill()
    inv = env.conn.execute(
        "SELECT created_at FROM jobs WHERE kind = 'inventory' ORDER BY id LIMIT 1"
    ).fetchone()["created_at"]
    st = autotag.switch_on(env.conn, env.cfg, "main")
    assert autotag._ts(st["cursor"]) == autotag._ts(inv)


# -- polling and batches ------------------------------------------------------------


def test_new_uploads_are_tagged_in_live_batches(on):
    new = on.immich.add_uploads(3, updated_at=_later(1))
    on.tend()
    v = on.view()
    assert v["found_last"] == 3 and v["in_batch"] == 3 and v["state"] == "working"
    ran = on.work()
    assert len(ran) == 1
    r = job_row(on.conn, ran[0])
    assert r["mode"] == "live" and r["state"] == JobState.DONE.value
    assert json.loads(r["params"])["auto"] == 1
    for a in new:
        assert on.tags(a)  # every generated picture gets at least the cloud tag
    n = on.conn.execute(
        "SELECT COUNT(DISTINCT asset_id) FROM ledger WHERE job_id = ? AND action = 'tag.add'",
        (ran[0],),
    ).fetchone()[0]
    assert n == 3
    on.tend()  # the finished batch leaves the queue
    assert on.conn.execute("SELECT COUNT(*) FROM autotag_queue").fetchone()[0] == 0
    assert on.view()["state"] == "watching"


def test_new_uploads_that_are_left_alone_get_no_tags(on):
    """On the leave-alone list, or showing someone who was under 18 (see test_leave.py)."""
    from siftar.leave import store as leave

    who = on.immich.person(on.immich.asset_ids()[:1], born="1980-06-01")
    leave.add(on.conn, "main", leave.Kind.PERSON, who, "Siftar")
    new = on.immich.add_uploads(3, updated_at=_later(1))
    on.immich._by_id[new[0]]["_people"] = [{"id": who, "birthDate": "1980-06-01"}]
    on.immich.person([new[1]], born="2015-06-01")
    on.tend()
    on.work()
    assert [bool(on.tags(a)) for a in new] == [False, False, True]


def test_own_tag_writes_do_not_loop(on):
    """Siftar's tag writes bump updatedAt in Immich. That must not queue the item again."""
    new = on.immich.add_uploads(2, updated_at=_later(1))
    on.tend()
    on.work()
    for a in new:
        on.immich.touch(a, _later(2))  # what Immich does after a tag is added
    on.tend()
    assert on.view()["found_last"] == 0
    assert on.conn.execute("SELECT COUNT(*) FROM autotag_queue").fetchone()[0] == 0
    assert on.work() == []


def test_an_edited_file_is_tagged_again(on):
    new = on.immich.add_uploads(1, updated_at=_later(1))
    on.tend()
    on.work()
    on.immich.touch(new[0], _later(3), new_file=True)
    on.tend()
    assert on.view()["found_last"] == 1
    assert (
        on.conn.execute("SELECT COUNT(*) FROM scores WHERE asset_id = ?", (new[0],)).fetchone()[0]
        == 0
    )
    assert len(on.work()) == 1
    assert (
        on.conn.execute("SELECT COUNT(*) FROM scores WHERE asset_id = ?", (new[0],)).fetchone()[0]
        == 1
    )


def test_backfilled_items_are_not_queued(on):
    for a in on.immich.asset_ids():
        on.immich.touch(a, _later(1))
    on.tend()
    assert on.view()["found_last"] == 0


def test_cursor_survives_a_restart(on, cfg, monkeypatch):
    monkeypatch.setattr(autotag, "PAGE_SIZE", 2)
    on.immich.add_uploads(5, updated_at=_later(1))
    before = autotag.load(on.conn, "main")["cursor"]
    searches = {"n": 0}

    def fail_second_page(req: httpx.Request):
        if req.url.path == "/api/search/metadata":
            searches["n"] += 1
            if searches["n"] == 2:
                return httpx.Response(503)
        return None

    on.immich.hook = fail_second_page
    with pytest.raises(Exception):  # noqa: B017 - the check stops halfway
        autotag.check(on.conn, on.cfg, "main", on.client)
    assert autotag.load(on.conn, "main")["cursor"] == before  # not moved halfway
    on.immich.hook = None

    # A restart: a fresh connection to the same database, a fresh client.
    on.conn.close()
    on.conn = connect(on.cfg.db_path)
    on.client.close()
    on.client = on.factory(on.cfg, "main")
    counts = autotag.check(on.conn, on.cfg, "main", on.client)
    assert counts["queued"] == 3  # the 2 from the first page were kept
    assert on.conn.execute("SELECT COUNT(*) FROM autotag_queue").fetchone()[0] == 5
    after = autotag.load(on.conn, "main")["cursor"]
    assert autotag._ts(after) > autotag._ts(before)
    # And the next check starts from there: only the overlap is read again.
    again = autotag.check(on.conn, on.cfg, "main", on.client)
    assert again["queued"] == 0 and again["seen"] == 5


def test_one_job_per_server_at_a_time(on):
    on.immich.add_uploads(2, updated_at=_later(1))
    from siftar.jobs import JobKind, JobMode, create_job

    create_job(on.conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance="main")  # ...queued
    on.tend()
    assert on.view()["in_batch"] == 0 and on.view()["waiting"] == 2
    on.work()  # the manual job runs; then the next tend makes the batch
    on.tend()
    assert on.view()["in_batch"] == 2


def test_daily_cap_leaves_the_rest_waiting(cfg, conn, breaker, clock, tmp_path):
    e = _make_env(cfg, conn, breaker, clock, tmp_path, autotag={"max_items_per_day": 2})
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.immich.add_uploads(3, updated_at=_later(1))
    e.tend()
    e.work()
    e.tend()
    v = e.view()
    assert v["items_today"] == 2 and v["waiting"] == 1
    assert v["waiting_over_limit"] == 1 and v["state"] == "daily_cap"
    first = e.conn.execute(
        "SELECT MIN(created_at) FROM jobs WHERE params LIKE '%auto%'"
    ).fetchone()[0]
    assert autotag._ts(v["limit_frees_at"]) == autotag._ts(first) + dt.timedelta(hours=24)
    assert e.work() == []


def test_kill_switch_stops_checks(on):
    on.immich.add_uploads(2, updated_at=_later(1))
    with tx(on.conn):
        kv_set(on.conn, PAUSE_KV, "1")
    calls = on.immich.calls
    on.tend()
    assert on.immich.calls == calls
    assert on.view()["state"] == "paused"


def test_batch_paused_by_kill_switch_goes_on_after_resume(on):
    on.immich.add_uploads(2, updated_at=_later(1))
    on.tend()
    with tx(on.conn):
        kv_set(on.conn, PAUSE_KV, "1")
    on.work()
    r = on.conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
    assert r["state"] == "paused" and r["pause_reason"] == PauseReason.KILL_SWITCH.value
    with tx(on.conn):
        kv_set(on.conn, PAUSE_KV, None)
    on.tend()  # continues it, no question asked
    assert on.view()["state"] != "waiting_for_you"
    on.work()
    assert job_row(on.conn, r["id"])["state"] == JobState.DONE.value


def test_switch_off_stops_queued_batches(on):
    on.immich.add_uploads(2, updated_at=_later(1))
    on.tend()
    jid = on.conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0]
    autotag.switch_off(on.conn, "main")
    assert job_row(on.conn, jid)["pause_reason"] == "operator"
    assert on.work() == []
    assert on.view()["waiting"] == 2  # kept for when it's switched on again


# -- a change of models -------------------------------------------------------------


def test_model_change_pauses_until_a_new_dry_run_is_approved(on, tmp_path):
    on.immich.add_uploads(2, updated_at=_later(1))
    on.tend()
    queued = on.conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0]
    install_model(tmp_path / "models", version="1.1.0")
    _activate(on.conn, "1.1.0")

    on.work()  # the queued batch was made for the old version: it doesn't run
    r = job_row(on.conn, queued)
    assert r["state"] == "paused" and r["pause_reason"] == PauseReason.RULES_CHANGED.value
    on.immich.add_uploads(1, updated_at=_later(2))
    on.tend()
    v = on.view()
    assert v["state"] == "waiting_for_you" and v["waiting_reason"] == "models_changed"
    assert v["found_last"] == 1  # still counting what's new
    assert on.work() == []
    with pytest.raises(autotag.CannotSwitchOn) as exc:
        autotag.switch_on(on.conn, on.cfg, "main")
    assert exc.value.reason is autotag.Refused.DRY_RUN_REQUIRED

    on.dry_run()
    autotag.switch_on(on.conn, on.cfg, "main")
    assert job_row(on.conn, queued)["pause_reason"] == "operator"  # old batch let go
    on.tend()
    assert on.view()["state"] == "working"
    on.work()
    assert on.view()["waiting"] == 0 and on.view()["in_batch"] == 0
    on.tend()
    assert on.conn.execute("SELECT COUNT(*) FROM autotag_queue").fetchone()[0] == 0


def test_mapping_change_pauses(on, tmp_path):
    (tmp_path / "mapping.toml").write_text(MAPPING.replace("threshold = 0.3", "threshold = 0.32"))
    on.immich.add_uploads(1, updated_at=_later(1))
    on.tend()
    assert on.view()["waiting_reason"] == "models_changed"
    assert on.work() == []


# -- rails --------------------------------------------------------------------------


def test_runaway_tag_check_spans_batches(cfg, conn, breaker, clock, tmp_path, logbuf):
    e = _make_env(cfg, conn, breaker, clock, tmp_path, autotag={"batch_size": 2})
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    raw = e.cfg.model_dump(mode="json")
    raw["rails"].update(same_tag_min_assets=4, same_tag_ratio=0.9)
    e.cfg = Config.model_validate(raw)
    e.immich.add_uploads(6, updated_at=_later(1))
    e.tend()
    e.work()  # batch 1: 2 items, all with the same tag; not enough to judge
    e.tend()
    ran = e.work()  # batch 2: the window fills and trips before the 4th item is written
    r = job_row(e.conn, ran[0])
    assert r["state"] == "paused" and r["pause_reason"] == PauseReason.SAME_TAG.value
    e.tend()
    v = e.view()
    assert v["state"] == "waiting_for_you" and v["waiting_reason"] == "batch_paused"
    assert v["batch"] == ran[0] and v["batch_reason"] == "same_tag"
    # The window holds short hashes only, never the tag names.
    rows = e.conn.execute("SELECT tag_keys FROM autotag_window").fetchall()
    assert rows and all(CANARY not in r["tag_keys"] and "Scene" not in r["tag_keys"] for r in rows)
    assert CANARY not in logbuf.getvalue()


def test_minor_safety_filter_applies(cfg, conn, breaker, clock, tmp_path):
    e = _make_env(cfg, conn, breaker, clock, tmp_path)
    (tmp_path / "mapping.toml").write_text(
        MAPPING.replace('tag = "Scene/Sky"', 'tag = "Scene/Child"')
    )
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    new = e.immich.add_uploads(4, updated_at=_later(1))
    e.tend()
    e.work()
    for a in new:
        assert not any("Child" in t for t in e.tags(a))


# -- undo ---------------------------------------------------------------------------


def test_undo_an_auto_batch(on):
    new = on.immich.add_uploads(3, updated_at=_later(1))
    on.tend()
    (jid,) = on.work()
    assert all(on.tags(a) for a in new)
    _, res = run_undo(on.conn, on.cfg, "main", on.client, jid, live=True, **on.kw())
    assert res.state is JobState.DONE
    for a in new:
        assert not on.tags(a)
    left = on.conn.execute(
        "SELECT COUNT(*) FROM ledger WHERE job_id = ? AND action = ? AND undone_by IS NULL",
        (jid, Action.TAG_ADD.value),
    ).fetchone()[0]
    assert left == 0


def test_undo_a_day_newest_first(cfg, conn, breaker, clock, tmp_path):
    e = _make_env(cfg, conn, breaker, clock, tmp_path, autotag={"batch_size": 2})
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    new = e.immich.add_uploads(4, updated_at=_later(1))
    batches = []
    for _ in range(2):
        e.tend()
        batches += e.work()
    day = job_row(e.conn, batches[0])["created_at"][:10]
    assert autotag.day_batches(e.conn, "main", day) == sorted(batches, reverse=True)
    with pytest.raises(autotag.CannotSwitchOn):
        autotag.undo_day(e.conn, "main", day, live=True)  # a dry run comes first
    dry = autotag.undo_day(e.conn, "main", day, live=False)
    e.work()
    assert all(job_row(e.conn, j)["state"] == "done" for j in dry)
    assert all(e.tags(a) for a in new)  # the dry run changed nothing
    live = autotag.undo_day(e.conn, "main", day, live=True)
    targets = [json.loads(job_row(e.conn, j)["params"])["target"] for j in live]
    assert targets == sorted(batches, reverse=True)
    e.work()
    assert not any(e.tags(a) for a in new)
    from siftar.api import views

    hist = views.history(e.conn)["batches"]
    undo_rows = [b for b in hist if b.get("auto") and b["kind"] == "undo"]
    assert len(undo_rows) == 1 and len(undo_rows[0]["jobs"]) == 2
    with pytest.raises(autotag.NothingToUndo):
        autotag.undo_day(e.conn, "main", day, live=False)


# -- the worker and the page --------------------------------------------------------


def test_worker_tend_step(on):
    on.immich.add_uploads(1, updated_at=_later(1))
    tend_autotag(on.conn, on.cfg, client_factory=on.factory)
    assert on.view()["in_batch"] == 1
    # Not due again yet: no second question to Immich.
    calls = on.immich.calls
    tend_autotag(on.conn, on.cfg, client_factory=on.factory)
    assert on.immich.calls == calls


def test_check_failure_is_counted_not_raised(on):
    on.immich.down = True
    on.tend()
    assert on.view()["error"]


def test_api_switch_and_status(env):
    app = create_app(env.cfg, admin_key=KEY)
    with TestClient(app) as http:
        r = http.post("/api/autotag/main", json={"on": True}, headers=AUTH)
        assert r.status_code == 409 and r.json() == {"error": "dry_run_required"}
        assert http.post("/api/autotag/nope", json={"on": True}, headers=AUTH).status_code == 404
        assert http.post("/api/autotag/main", json={"on": True}).status_code == 401
        env.backfill()
        r = http.post("/api/autotag/main", json={"on": True}, headers=AUTH)
        assert r.status_code == 200 and r.json()["on"] is True
        st = http.get("/api/status", headers=AUTH).json()
        at = st["instances"][0]["autotag"]
        assert at["on"] and at["state"] == "watching" and at["daily_cap"] == 2000
        r = http.post("/api/autotag/main", json={"on": False}, headers=AUTH)
        assert r.json()["state"] == "off"
        r = http.post("/api/autotag/main/undo-day", json={"day": "2026-01-01"}, headers=AUTH)
        assert r.status_code == 409 and r.json()["error"] == "nothing_to_undo"
    acts = [r["action"] for r in env.conn.execute("SELECT action FROM audit")]
    assert "autotag.on" in acts and "autotag.off" in acts


def test_history_groups_auto_batches_by_day(cfg, conn, breaker, clock, tmp_path):
    from siftar.api import views

    e = _make_env(cfg, conn, breaker, clock, tmp_path, autotag={"batch_size": 1})
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.immich.add_uploads(3, updated_at=_later(1))
    for _ in range(3):
        e.tend()
        e.work()
    hist = views.history(e.conn)["batches"]
    auto = [b for b in hist if b.get("auto")]
    assert len(auto) == 1 and len(auto[0]["jobs"]) == 3
    assert auto[0]["changes"]["tag.add"] >= 3
    assert any(not b.get("auto") for b in hist)  # the backfill keeps its own rows


def test_status_says_what_waits(on, tmp_path):
    from siftar.api import views

    _activate(on.conn, "1.1.0")
    install_model(tmp_path / "models", version="1.1.0")
    on.tend()
    st = views.status(on.conn, on.cfg)
    assert {"reason": "autotag_models_changed", "instance": "main", "servers": 1} in st["waiting"]


def test_found_by_a_library_check_but_never_tagged(on):
    """A manual library check can see a new upload first; it is still queued."""
    new = on.immich.add_uploads(1, updated_at=_later(1))
    run_inventory(on.conn, on.cfg, "main", on.client, **on.kw())
    on.tend()
    assert on.view()["found_last"] == 1
    on.work()
    assert on.tags(new[0])


def test_a_model_switch_does_not_queue_old_items(on, tmp_path):
    new = on.immich.add_uploads(2, updated_at=_later(1))
    on.tend()
    on.work()
    install_model(tmp_path / "models", version="1.1.0")
    _activate(on.conn, "1.1.0")
    on.tend()  # the overlap reads the two again: scored before, so not queued
    assert on.view()["found_last"] == 0
    assert all(on.tags(a) for a in new)


def test_cli(on, capsys, tmp_path):
    from siftar import cli

    c = on.cfg
    path = tmp_path / "siftar.toml"
    path.write_text(
        f'[siftar]\ndata_dir = "{c.siftar.data_dir}"\nsecrets_dir = "{c.siftar.secrets_dir}"\n'
        f'[models]\ndir = "{c.models.dir}"\n[tagging]\nmapping = "{c.tagging.mapping}"\n'
        '[[instances]]\nname = "main"\nurl = "http://immich-server:2283"\nkey_file = "main.key"\n'
    )

    def run(*argv):
        code = cli.main(["--config", str(path), "autotag", *argv])
        return code, json.loads(capsys.readouterr().out)

    code, out = run("status", "main")
    assert code == 0 and out["on"] is True
    code, out = run("off", "main")
    assert code == 0 and out["state"] == "off"
    with tx(on.conn):
        on.conn.execute("UPDATE jobs SET updated_at = '2020-01-01T00:00:00+00:00'")
    assert run("on", "main") == (2, {"refused": "dry_run_required"})


def test_changed_identity_waits_until_it_matches_again(on):
    on.immich.add_uploads(1, updated_at=_later(1))
    on.immich.owner_id = "0b0b0b0b-0000-4000-8000-000000000002"  # a different key owner
    on.tend()
    v = on.view()
    assert v["state"] == "waiting_for_you" and v["waiting_reason"] == "identity_changed"
    assert v["waiting"] == 0  # nothing was read
    # Waiting: only who the server is gets asked, never its items.
    searches = {"n": 0}

    def count(req: httpx.Request):
        if req.url.path == "/api/search/metadata":
            searches["n"] += 1
        return None

    on.immich.hook = count
    on.tend()
    assert searches["n"] == 0 and on.view()["waiting_reason"] == "identity_changed"
    on.immich.owner_id = MockImmich.OWNER_ID  # back as pinned
    on.tend()  # clears the wait
    on.tend()  # and checks again
    assert on.view()["waiting_reason"] is None and on.view()["in_batch"] == 1


@pytest.mark.parametrize("small", [True, False])
def test_uploads_go_on_after_an_immich_update(on, small):
    owner = on.immich.owner_id
    pin(on.conn, "main", Identity("4.0.0", owner))
    on.immich.version = (4, 1, 0)
    on.immich.add_uploads(1, updated_at=_later(1))
    on.tend()
    assert on.view()["waiting_reason"] == "identity_changed"
    if small:  # already waiting, and now only a patch away
        pin(on.conn, "main", Identity("4.0.0", owner))
        on.immich.version = (4, 0, 1)
        set_patches(on.conn, True)
    else:
        pin(on.conn, "main", Identity("4.1.0", owner))  # accepted
    on.tend()
    on.tend()
    assert on.view()["waiting_reason"] is None and on.view()["in_batch"] == 1


def test_errors_back_off(on):
    on.immich.down = True
    autotag.tend(on.conn, on.cfg, on.factory)  # due: first try
    calls = on.immich.calls
    autotag.tend(on.conn, on.cfg, on.factory)  # not again until poll_minutes pass
    assert on.immich.calls == calls


def test_window_keys_are_keyed_per_install(on):
    stop = autotag.WindowStop(on.conn, "main", 0.9, 10)
    plain = __import__("hashlib").sha256(b"Siftar/Scene/Sky").hexdigest()[:12]
    assert stop.hashed("Siftar/Scene/Sky") != plain
    assert stop.hashed("Siftar/Scene/Sky") == autotag.WindowStop(on.conn, "main", 0.9, 10).hashed(
        "Siftar/Scene/Sky"
    )


def test_servers_added_on_the_page_are_watched(on, monkeypatch):
    """tend() reads the server list through effective(cfg, conn)."""
    from siftar import server_settings

    seen = []

    def factory(cfg, name):
        seen.append(name)
        return on.factory(on.cfg, "main")

    extra = on.cfg.instance("main").model_copy(update={"name": "archive"})
    monkeypatch.setattr(
        server_settings,
        "effective",
        lambda cfg, conn: cfg.model_copy(update={"instances": [*cfg.instances, extra]}),
    )
    with tx(on.conn):
        kv_set(on.conn, "autotag:archive", json.dumps({"on": True, "cursor": _later(-60)}))
    autotag.tend(on.conn, on.cfg, factory, force=True)
    assert "archive" in seen


def test_a_safety_model_outside_the_mapping_looks_at_new_uploads(on):
    # "other-tagger" knows a child-safety label and isn't in the mapping.
    m = install_model(on.cfg.models.dir, labels=["child", "grass", "sunset", "night", "snow", "x"])
    store = ModelStore(on.cfg.models.dir)
    other = m.model_copy(update={"name": "other-tagger"})
    shutil.copytree(store.final_dir(m), store.final_dir(other))
    store.manifest_path("other-tagger", "1.0.0").write_text(dump_manifest(other))
    install_model(on.cfg.models.dir)
    with tx(on.conn):
        on.conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES ('other-tagger', '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
            (utcnow(),),
        )
    flagged, fine = on.immich.add_uploads(2, updated_at=_later(1))
    on.immich.previews[flagged] = png((0, 0, 255))
    on.immich.previews[fine] = png((0, 255, 0))
    on.tend()
    on.work()
    assert not on.tags(flagged) and on.tags(fine)
