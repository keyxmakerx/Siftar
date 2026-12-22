"""Continue a job that was stopped: nothing twice, nothing left out, and only
if the rest would still match the part that is done."""

from __future__ import annotations

import datetime as _dt
import json
import threading
from collections import Counter

import pytest
from starlette.testclient import TestClient
from test_api import AUTH, KEY
from test_scoring import install_model, png
from test_tagging import MAPPING, MODEL

from siftar import carry_on, worker
from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import kv_set, tx, utcnow
from siftar.instances import make_client
from siftar.jobs import COVERED, JobKind, JobMode, JobRunner, ask_stop, create_job, job_row
from siftar.leave import store as leave_store
from siftar.rails import PauseReason
from siftar.tagging import scores
from siftar.testing.mock_immich import MockImmich

RULES = """
[[rules]]
title = "Sky album"
when = { all = ["Scene/Sky"] }
then = { album = "Sky" }
"""
TRASH = """
[[rules]]
title = "Dogs"
when = { all = ["Animal/Dog"] }
then = { trash = true }
"""
N = 10


class Env:
    def __init__(self, cfg, conn, breaker, clock, tmp_path):
        self.conn, self.breaker, self.clock = conn, breaker, clock
        self.mapping = tmp_path / "mapping.toml"
        self.mapping.write_text(MAPPING)
        self.rules = tmp_path / "rules.toml"
        self.rules.write_text(RULES)
        raw = cfg.model_dump(mode="json")
        raw["tagging"] = {"mapping": str(self.mapping)}
        raw["rules"] = {"file": str(self.rules), "allow_trash": True}
        raw["models"] = {"dir": str(tmp_path / "models")}
        raw["siftar"]["batch_size"] = 4
        raw["rails"]["large_change_ratio"] = 1.0
        self.cfg = Config.model_validate(raw)
        self.immich = MockImmich(n_images=N)
        self.ids = sorted(self.immich.asset_ids())
        with tx(conn):
            conn.execute(
                "INSERT INTO models(name, version, files, source, status, updated_at)"
                " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
                (MODEL, utcnow()),
            )
        self.http = TestClient(create_app(self.cfg, admin_key=KEY))
        self.seen: list[str] = []  # every item any job looked at
        self.stop_after: int | None = None

    def client(self, cfg_, instance):
        return make_client(
            cfg_, cfg_.instance(instance), breaker=self.breaker, transport=self.immich.transport
        )

    def score(self, sc=None):
        with tx(self.conn):
            for aid in self.ids:
                scores.put(self.conn, "main", aid, MODEL, "1.0.0", sc or {"sky": 0.9})

    def work(self, stop_after: int | None = None) -> str:
        """Run the next job; ask it to stop after that many items. Its state."""
        self.seen.clear()
        self.stop_after = stop_after
        jid = worker.run_one(
            self.conn,
            self.cfg,
            client_factory=self.client,
            sleep=self.clock.sleep,
            clock=self.clock,
        )
        return job_row(self.conn, jid)["state"]

    def post(self, path, **body):
        return self.http.post(f"/api/{path}", headers=AUTH, json=body)

    def dry(self, kind="tag") -> int:
        return self.post("jobs", kind=kind, instance="main").json()["job"]

    def write(self, dry: int, **body) -> int:
        return self.post(f"jobs/{dry}/write", **body).json()["job"]

    def go_on(self, jid: int, **body):
        r = self.post(f"jobs/{jid}/continue", **body)
        return r.status_code if r.status_code == 200 else r.json()["error"]

    def doc(self, jid: int) -> dict:
        return self.http.get(f"/api/jobs/{jid}", headers=AUTH).json()

    def counts(self, jid: int) -> dict:
        return json.loads(job_row(self.conn, jid)["counters"])

    def cut_off(self, jid: int) -> None:
        """As if the worker was killed while it ran this job."""
        with tx(self.conn):
            self.conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (jid,))
            kv_set(self.conn, worker.CLAIMED_KV, str(jid))
        worker.recover(self.conn)


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path, logbuf, monkeypatch):
    e = Env(cfg, conn, breaker, clock, tmp_path)
    one = JobRunner._one

    def watched(self, asset_id, *a):
        one(self, asset_id, *a)
        e.seen.append(asset_id)
        if len(e.seen) == e.stop_after:
            with tx(self.conn):
                ask_stop(self.conn, self.job_id)

    monkeypatch.setattr(JobRunner, "_one", watched)
    e.dry("inventory")
    assert e.work() == "done"
    e.score()
    yield e
    e.http.close()


@pytest.mark.parametrize("n", [1, 2, 4, 6, 9])
def test_a_dry_run_looks_at_every_item_once(env, n):
    whole = env.dry()
    assert env.work() == "done"

    job = env.dry()
    assert env.work(stop_after=n) == "failed"
    first = list(env.seen)
    assert first == env.ids[:n]
    d = env.doc(job)
    assert d["can_continue"] and d["no_continue"] is None and d["progress"]["done"] == n
    assert COVERED not in d["progress"]  # the ids stay in the database

    assert env.go_on(job) == 200
    assert env.work() == "done"
    assert first + env.seen == env.ids
    assert env.counts(job) == env.counts(whole)
    p = env.doc(job)["progress"]
    assert p["done"] == p["total"] == N
    assert not env.doc(job)["can_continue"]
    assert COVERED not in job_row(env.conn, job)["progress"]
    # It counts as the dry run a real run needs.
    env.write(job)
    assert env.work() == "done"


def test_stopped_again_and_again(env):
    whole = env.dry()
    env.work()
    job = env.dry()
    env.work(stop_after=1)
    seen = list(env.seen)
    for _ in range(N - 2):
        assert env.go_on(job) == 200
        assert env.work(stop_after=1) == "failed"
        seen += env.seen
    assert env.go_on(job) == 200
    assert env.work() == "done"
    assert seen + env.seen == env.ids
    assert env.counts(job) == env.counts(whole)


def test_cut_off_right_after_continuing_counts_nothing_twice(env, monkeypatch):
    whole = env.dry()
    env.work()
    job = env.dry()
    env.work(stop_after=6)
    assert env.go_on(job) == 200

    # The server loses power one item into the batch: nothing more is saved.
    class Killed(BaseException):
        pass

    real = JobRunner._one
    hit = []

    def dies(self, asset_id, *a):
        if hit:
            raise Killed
        hit.append(asset_id)
        real(self, asset_id, *a)

    with monkeypatch.context() as m, pytest.raises(Killed):
        m.setattr(JobRunner, "_one", dies)
        env.work()
    env.cut_off(job)
    assert env.work() == "done"
    assert env.seen == env.ids[6:]
    assert env.counts(job) == env.counts(whole)


@pytest.mark.parametrize("kind", ["tag", "rules"])
def test_a_real_run_writes_every_item_once_and_undoes_all(env, kind):
    if kind == "rules":  # it goes by tags that are there
        tags = env.dry()
        env.work()
        env.write(tags)
        assert env.work() == "done"
    dry = env.dry(kind)
    assert env.work() == "done"
    live = env.write(dry)
    assert env.work(stop_after=6) == "failed"
    assert env.go_on(live) == 200
    assert env.work() == "done"
    action = "tag.add" if kind == "tag" else "album.add"
    rows = [
        r["asset_id"]
        for r in env.conn.execute(
            "SELECT asset_id FROM ledger WHERE job_id = ? AND action = ?", (live, action)
        )
    ]
    assert Counter(rows) == Counter(env.ids)
    key = "tags_added" if kind == "tag" else "album_adds"
    assert env.counts(live)[key] == env.counts(dry)[key] == N
    assert env.counts(live)["assets_ok"] == N

    env.post(f"jobs/{live}/undo", live=True)
    assert env.work() == "done"
    left = env.conn.execute(
        "SELECT COUNT(*) FROM ledger WHERE job_id = ? AND undone_by IS NULL"
        " AND action NOT LIKE '%.create'",
        (live,),
    ).fetchone()[0]
    assert left == 0


def test_undone_or_written_again_it_cannot_go_on(env):
    dry = env.dry()
    env.work()
    live = env.write(dry)
    env.work(stop_after=3)
    d = env.http.get(f"/api/jobs/{dry}/plan", headers=AUTH).json()["job"]
    assert d["written_as"]["can_continue"]
    env.post(f"jobs/{live}/undo", live=True)
    assert env.go_on(live) == "stopped_undone"  # queued counts too
    env.work()
    assert env.go_on(live) == "stopped_undone"

    second = env.write(dry)
    env.work(stop_after=3)
    third = env.write(dry)
    assert env.go_on(second) == "stopped_replaced"
    env.work(stop_after=3)
    # The other way round: once it goes on, its dry run is taken.
    assert env.go_on(third) == 200
    assert env.post(f"jobs/{dry}/write").json() == {"error": "already_written"}


def test_two_clicks_at_once_queue_it_once(env):
    dry = env.dry()
    env.work()
    live = env.write(dry)
    env.work(stop_after=3)
    out = []
    start = threading.Barrier(6)

    def click(path):
        with TestClient(create_app(env.cfg, admin_key=KEY)) as http:
            start.wait()
            out.append(http.post(f"/api/{path}", headers=AUTH, json={}).status_code)

    paths = [f"jobs/{live}/continue", f"jobs/{dry}/write"] * 3
    ts = [threading.Thread(target=click, args=(p,)) for p in paths]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sum(c < 300 for c in out) == 1 and sum(c == 409 for c in out) == 5
    n = env.conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'pending'").fetchone()[0]
    assert n == 1


def _other_mapping(e):
    e.mapping.write_text(MAPPING.replace("Scene/Forest", "Scene/Woods"))


def _other_version(e):
    with tx(e.conn):
        e.conn.execute("UPDATE models SET version = '2.0.0'")


def _new_scores(e):
    with tx(e.conn):
        e.conn.execute(
            "INSERT INTO jobs(kind, instance, mode, state, counters, created_at, updated_at)"
            " VALUES ('score', 'main', 'dry_run', 'done', '{\"assets_scored\": 3}', ?, ?)",
            (utcnow(), _later()),
        )


def _let_go(e):
    with tx(e.conn):
        kv_set(e.conn, leave_store._key("loosened", "main"), _later())


def _later() -> str:
    return (_dt.datetime.now(_dt.UTC) + _dt.timedelta(seconds=5)).isoformat(timespec="seconds")


@pytest.mark.parametrize("change", [_other_mapping, _other_version, _new_scores, _let_go])
def test_a_dry_run_whose_ground_moved_cannot_go_on(env, change):
    job = env.dry()
    env.work(stop_after=6)
    change(env)
    assert env.go_on(job) == "stopped_changed"
    assert env.doc(job)["no_continue"] == "stopped_changed"


@pytest.mark.parametrize("how", ["continued", "cut_off"])
def test_the_worker_looks_again_when_it_starts_it(env, how):
    job = env.dry()
    env.work(stop_after=6)
    assert env.go_on(job) == 200
    if how == "cut_off":
        env.cut_off(job)
    _other_mapping(env)
    assert env.work() == "paused"
    assert job_row(env.conn, job)["pause_reason"] == PauseReason.RULES_CHANGED.value
    assert env.seen == []


def test_rules_dont_mind_a_new_mapping_and_the_other_way_round(env):
    job = env.dry("rules")
    env.work(stop_after=6)
    _other_mapping(env)
    assert env.go_on(job) == 200
    assert env.work() == "done"
    job = env.dry()
    env.work(stop_after=6)
    env.rules.write_text(RULES.replace("Sky album", "Skies"))
    assert env.go_on(job) == 200


def test_a_real_run_needs_its_recent_dry_run_too(env):
    dry = env.dry()
    env.work()
    live = env.write(dry)
    env.work(stop_after=3)
    old = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=80)).isoformat(timespec="seconds")
    recent = job_row(env.conn, dry)["updated_at"]

    def finished(at):
        with tx(env.conn):
            env.conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (at, dry))

    finished(old)
    assert env.go_on(live) == "stopped_too_old"
    finished(recent)
    assert env.go_on(live) == 200
    finished(old)  # it waited in the queue for long
    assert env.work() == "paused" and env.seen == []


def test_an_old_dry_run_cannot_go_on(env):
    job = env.dry()
    env.work(stop_after=3)
    old = (_dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=80)).isoformat(timespec="seconds")
    with tx(env.conn):
        env.conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (old, job))
    assert env.go_on(job) == "stopped_too_old"


def test_stopped_by_an_older_siftar(env):
    # Its counts include half a batch, and nobody noted which items those were.
    job = env.dry()
    env.work(stop_after=6)
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET progress = json_remove(progress, '$.covered') WHERE id = ?", (job,)
        )
    assert env.go_on(job) == "stopped_no_place"


@pytest.mark.parametrize(
    ("reason", "ok"),
    [("kill_switch", True), ("same_tag", False), ("shift", False), ("rules_changed", False)],
)
def test_stopping_a_paused_job(env, reason, ok):
    job = env.dry()
    env.work(stop_after=6)
    env.go_on(job)
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET state = 'paused', pause_reason = ? WHERE id = ?", (reason, job)
        )
    assert env.post(f"jobs/{job}/stop").json()["state"] == "stopped"
    assert env.go_on(job) == (200 if ok else "stopped_no_place")
    if ok:  # what it had covered is still known
        assert env.work() == "done" and env.seen == env.ids[6:]


def test_stopped_while_the_worker_was_gone(env):
    job = env.dry()
    env.work(stop_after=6)
    env.go_on(job)
    with tx(env.conn):
        env.conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (job,))
        ask_stop(env.conn, job)  # pressed once before, and nobody took it
    assert env.post(f"jobs/{job}/stop").json()["state"] == "stopped"
    assert env.go_on(job) == 200
    assert env.work() == "done" and env.seen == env.ids[6:]


def test_checks_passed_once_are_asked_again(env):
    dry = env.dry()
    env.work()
    live = env.write(dry)
    env.work(stop_after=6)
    with tx(env.conn):
        env.conn.execute("""UPDATE jobs SET params = '{"confirm": 1}' WHERE id = ?""", (live,))
    env.go_on(live)
    assert json.loads(job_row(env.conn, live)["params"]) == {carry_on.CONTINUED: 1}


def test_trash_rules_ask_for_the_name_again(env):
    env.score({"dog": 0.9})
    dry = env.dry()
    env.work()
    env.write(dry)
    env.work()
    env.rules.write_text(TRASH)
    dry = env.dry("rules")
    assert env.work() == "done"
    live = env.write(dry, confirm_target="main")
    assert env.work(stop_after=3) == "failed"
    assert env.go_on(live) == "confirm_target"
    assert env.go_on(live, confirm_target="main") == 200
    assert env.work() == "done"
    assert env.counts(live).get("trashed", 0) + env.counts(live).get(
        "trash_skipped_favorite", 0
    ) == env.counts(dry).get("to_trash", 0) + env.counts(dry).get("trash_skipped_favorite", 0)


def test_a_model_goes_on_with_what_nobody_looked_at(env):
    install_model(env.cfg.models.dir)
    for aid in env.ids:
        env.immich.previews[aid] = png((0, 0, 255))
    with tx(env.conn):
        env.conn.execute("DELETE FROM scores")
    job = env.post("jobs", kind="score", instance="main", model=MODEL).json()["job"]
    assert env.work(stop_after=6) == "failed"
    env.mapping.write_text("[[")  # it doesn't use the mapping
    env.rules.unlink()
    assert env.go_on(job) == 200
    assert env.work() == "done"
    assert env.seen == env.ids[6:]
    assert env.counts(job)["assets_scored"] == N
    p = env.doc(job)["progress"]
    assert p["done"] == p["total"] == N

    with tx(env.conn):
        env.conn.execute("DELETE FROM scores")
    job = env.post("jobs", kind="score", instance="main", model=MODEL).json()["job"]
    env.work(stop_after=6)
    with tx(env.conn):
        env.conn.execute("UPDATE models SET status = 'ready'")
    assert env.go_on(job) == "stopped_changed"


def test_jobs_that_start_over(env):
    for kind, params in (
        (JobKind.INVENTORY, {}),
        (JobKind.TAG, {"auto": 1}),
        (JobKind.REORGANIZE, {"auto": 1}),
        (JobKind.UNDO, {"target": 1}),
        (JobKind.CHECK, {}),
    ):
        job = create_job(env.conn, kind, JobMode.LIVE, instance="main", params=params)
        assert env.post(f"jobs/{job}/stop").status_code == 200
        assert env.go_on(job) == "stopped_no_place", kind


def test_every_refusal_has_plain_words():
    from siftar.api.app import WEB_DIR

    js = (WEB_DIR / "app.js").read_text()
    for code in ("no_place", "replaced", "undone", "changed", "too_old"):
        assert f"\n    stopped_{code}: " in js
    assert all(f'"{k.value}"' in js.split("KEEPS_PLACE = ")[1][:200] for k in carry_on.KINDS)


def test_nothing_about_items_in_the_log(env, logbuf):
    job = env.dry()
    env.work(stop_after=6)
    env.go_on(job)
    env.work()
    assert not any(i in logbuf.getvalue() for i in env.ids)


def test_a_rule_on_places_asks_immich_again(env):
    """Stopped while Immich is asked, and again half way: each item once."""
    for a in env.ids[:8]:
        env.immich.shot(a, city="Porto")
    env.rules.write_text(RULES.replace("] }\nthen", '], places = ["Porto"] }\nthen'))
    tags = env.dry()
    env.work()
    env.write(tags)
    env.work()
    dry = env.dry("rules")
    assert env.work(stop_after=6) == "failed" and env.go_on(dry) == 200
    assert env.work() == "done"
    plan = env.http.get(f"/api/jobs/{dry}/plan", headers=AUTH).json()
    assert plan["rules"] == [{"rule": 1, "items": 8}]

    live = env.write(dry)
    with tx(env.conn):
        ask_stop(env.conn, live)
    # Nothing was written yet, so there is nothing to go on from.
    assert env.work() == "failed" and env.go_on(live) == "stopped_no_place"
    live = env.write(dry)
    assert env.work(stop_after=6) == "failed"
    # The run isn't over, so nothing says yet what the rule matched last time.
    assert env.conn.execute("SELECT COUNT(*) FROM rule_matches").fetchone()[0] == 0
    assert env.go_on(live) == 200
    assert env.work() == "done"
    assert env.counts(live)["album_adds"] == 8
    assert env.conn.execute("SELECT items FROM rule_matches").fetchone()["items"] == 8
