"""Models at once: several score jobs side by side, everything else alone."""

from __future__ import annotations

import threading
import time
from functools import partial

import pytest
from test_steps import AUTH, NAME, _safety_model, env  # noqa: F401 - fixture

from siftar import effort, worker
from siftar.accel import onnx
from siftar.api import views
from siftar.db import connect, kv_get, tx, utcnow
from siftar.effort import Effort
from siftar.failures import AssetFault, ErrorCode, ServiceFault
from siftar.instances import ensure_row
from siftar.jobs import (
    JobKind,
    JobMode,
    JobRunner,
    RunnerLimits,
    create_job,
    job_row,
    set_state,
)
from siftar.rails import KillSwitch
from siftar.scoring.job import AssetScorer
from siftar.steps import _open_runs

OTHER = "other-tagger"


def _allow(conn, n, load=Effort.FULL):
    with tx(conn):
        effort.set_models(conn, n)
        effort.set_level(conn, load)


@pytest.fixture
def two(env):  # noqa: F811
    """Two models that look at six pictures each."""
    _safety_model(env)
    env.pool = worker.Pool(env.cfg, client_factory=env.client, poll_s=0.02)
    return env


@pytest.fixture
def seen(monkeypatch):
    """How many models were at work at the same moment, at most. With ``meet``
    set, each model's first item waits until that many are at work."""

    class Seen:
        now = most = 0
        meet = 1
        met = threading.Event()
        lock = threading.Lock()

    real = AssetScorer.score

    def score(self, asset_id, kind, report):
        with Seen.lock:
            Seen.now += 1
            Seen.most = max(Seen.most, Seen.now)
            if Seen.now >= Seen.meet:
                Seen.met.set()
        try:
            assert Seen.met.wait(10)
            real(self, asset_id, kind, report)
        finally:
            with Seen.lock:
                Seen.now -= 1

    monkeypatch.setattr(AssetScorer, "score", score)
    return Seen


def _kinds(env):  # noqa: F811
    return [
        (r["kind"], r["state"])
        for r in env.conn.execute("SELECT kind, state FROM jobs ORDER BY id")
    ]


ALL_DONE = [("inventory", "done"), ("score", "done"), ("score", "done"), ("tag", "done")]


def test_one_at_a_time_unless_set(two, seen):
    two.start()
    while two.pool.step(two.conn):
        assert not two.pool.running
    assert seen.most == 1 and _kinds(two) == ALL_DONE


def test_two_at_once_and_the_preview_waits_for_both(two, seen):
    _allow(two.conn, 2)
    seen.meet = 2
    two.start()
    two.pool.step(two.conn)  # the library check
    v = two.view()
    assert v["next"] == "running" and [r["model"] for r in v["runs"]] == [NAME, OTHER]
    while two.pool.step(two.conn):
        pass
    assert seen.most == 2 and _kinds(two) == ALL_DONE
    v = two.view()
    assert [m["seen"] for m in v["models"]] == [6, 6] and v["runs"] == []
    assert two.immich.writes == 0 and kv_get(two.conn, worker.CLAIMED_KV) is None


def test_a_higher_number_starts_the_next_model_right_away(two, seen):
    seen.meet = 2  # the first model waits for the second one
    two.start()
    two.pool.step(two.conn)

    def raise_it():
        time.sleep(0.2)
        c = connect(two.cfg.db_path)
        _allow(c, 2)
        c.close()

    t = threading.Thread(target=raise_it)
    t.start()
    while two.pool.step(two.conn):
        pass
    t.join()
    assert seen.most == 2 and _kinds(two) == ALL_DONE


def test_below_full_speed_there_is_one(two, seen):
    _allow(two.conn, 4, Effort.HALF)
    assert effort.models_at_once(two.conn) == 1 and effort.models_set(two.conn) == 4
    two.start()
    two.pool.step(two.conn)
    assert len(two.view()["runs"]) == 1


def test_a_model_that_does_not_finish_holds_back_the_preview(two, monkeypatch):
    _allow(two.conn, 2)
    real = AssetScorer.score

    def score(self, asset_id, kind, report):
        if self.model == OTHER:
            raise RuntimeError("broken")
        real(self, asset_id, kind, report)

    monkeypatch.setattr(AssetScorer, "score", score)
    two.start()
    while two.pool.step(two.conn):
        pass
    assert _kinds(two) == [("inventory", "done"), ("score", "done"), ("score", "failed")]


def test_starting_again_gives_up_every_paused_model(two):
    _allow(two.conn, 2)
    two.start()
    two.pool.step(two.conn)
    both = [r["id"] for r in _open_runs(two.conn, "main")]
    with tx(two.conn):
        two.conn.execute("UPDATE jobs SET state = 'paused' WHERE id = ?", (both[0],))
    v = two.view()
    assert v["next"] == "running" and v["run"]["job"] == both[1]  # the other goes on
    assert two.start().json() == {"error": "steps_running"}
    with tx(two.conn):
        two.conn.execute("UPDATE jobs SET state = 'paused' WHERE id = ?", (both[1],))
    assert two.view()["next"] == "paused"
    assert two.start().status_code == 201
    assert _kinds(two)[1:3] == [("score", "failed")] * 2


def test_other_jobs_run_alone_and_keep_their_place(two, seen, monkeypatch):
    _allow(two.conn, 3)
    two.start()
    two.pool.step(two.conn)
    first, second = (r["id"] for r in _open_runs(two.conn, "main"))
    # A job queued between the two: nothing overtakes it, and it runs alone.
    with tx(two.conn):
        two.conn.execute("UPDATE jobs SET id = 90 WHERE id = ?", (second,))
    alone = []

    def run_one(conn, cfg, **kw):
        alone.append(len(two.pool.running))
        return real(conn, cfg, **kw)

    real = worker.run_one
    monkeypatch.setattr(worker, "run_one", run_one)
    jid = create_job(two.conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance="main")
    with tx(two.conn):
        two.conn.execute("UPDATE jobs SET id = 50 WHERE id = ?", (jid,))
    two.pool.step(two.conn)
    assert job_row(two.conn, first)["state"] == "done"
    assert job_row(two.conn, 50)["state"] == job_row(two.conn, 90)["state"] == "pending"
    two.pool.step(two.conn)
    assert job_row(two.conn, 50)["state"] == "done" and alone == [0]
    assert job_row(two.conn, 90)["state"] == "pending"


def test_the_same_model_never_runs_twice_at_once(two, seen):
    _allow(two.conn, 2)
    two.start()
    two.pool.step(two.conn)
    with tx(two.conn):
        two.conn.execute(
            "UPDATE jobs SET params = ? WHERE kind = 'score'", (f'{{"model": "{NAME}"}}',)
        )
    while two.pool.step(two.conn):
        pass
    assert seen.most == 1


def test_a_crash_in_one_model_ends_the_worker_and_is_recovered(two, monkeypatch):
    _allow(two.conn, 2)
    two.start()
    two.pool.step(two.conn)

    class Gone(BaseException):
        pass

    def score(self, asset_id, kind, report):
        raise Gone

    monkeypatch.setattr(AssetScorer, "score", score)
    with pytest.raises(Gone):
        two.pool.step(two.conn)
    for _ in range(500):  # the other thread ends too
        if two.pool._ended.qsize() == 1:
            break
        time.sleep(0.01)
    ids = [r["id"] for r in _open_runs(two.conn, "main")]
    assert sorted(worker.recover(two.conn)) == ids
    assert {job_row(two.conn, i)["state"] for i in ids} == {"pending"}


def test_out_of_memory_twice_goes_back_to_one(conn):
    with tx(conn):
        conn.execute("INSERT INTO instances(id) VALUES ('main')")
    _allow(conn, 2)
    jobs = [
        create_job(conn, JobKind.SCORE, JobMode.DRY_RUN, instance="main", params={"model": m})
        for m in ("a", "b")
    ]
    for n in (2, 1):
        assert [worker.claim(conn)["id"] for _ in jobs] == jobs
        assert worker.recover(conn) == jobs
        assert effort.models_set(conn) == n
    assert views.worker(conn)["jobs"] == []
    assert kv_get(conn, effort.LOWERED_KV)
    # One more, alone this time: it is paused, and the other one carries on.
    for _ in range(2):
        worker.claim(conn)
        worker.recover(conn)
    assert [job_row(conn, j)["state"] for j in jobs] == ["paused", "pending"]


def test_models_take_turns_when_the_load_is_lowered(cfg, conn, breaker):
    """Two jobs already running: an item and its rest never overlap another item."""
    with tx(conn):
        conn.execute("INSERT INTO instances(id) VALUES ('main')")
    _allow(conn, 2, Effort.HALF)
    jobs = [create_job(conn, JobKind.SCORE, JobMode.DRY_RUN, instance="main") for _ in range(2)]
    spans, faults = [], []

    def go(job):
        c = connect(cfg.db_path)
        try:
            r = JobRunner(
                c,
                job,
                kill=KillSwitch(cfg.siftar.data_dir, c),
                breaker=breaker,
                sleep=lambda s: time.sleep(min(s, 0.02)),
            )

            def work(asset, batch):
                t = time.monotonic()
                time.sleep(0.05)
                spans.append((t, time.monotonic()))

            r.run(lambda cur: (["item-0", "item-1", "item-2"], None), work)
        except BaseException as exc:  # noqa: BLE001
            faults.append(exc)
        finally:
            c.close()

    ts = [threading.Thread(target=go, args=(j,)) for j in jobs]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not faults and len(spans) == 6 and not effort.TURN.locked()
    spans.sort()
    gaps = [b[0] - a[1] for a, b in zip(spans, spans[1:], strict=False)]
    assert all(g >= 0 for g in gaps)
    # Every item but a job's last one is followed by a rest as long as itself.
    assert sum(g >= 0.045 for g in gaps) >= 4


def test_an_item_two_models_fail_on_is_one_try(conn, cfg, breaker, clock):
    with tx(conn):
        conn.execute("INSERT INTO instances(id) VALUES ('main')")
        conn.execute(
            "INSERT INTO assets(instance, asset_id, type, seen_at)"
            " VALUES ('main', 'x', 'image', ?)",
            (utcnow(),),
        )

    def fail(asset, batch):
        raise AssetFault(ErrorCode.DECODE)

    def look(kind):
        job = create_job(conn, kind, JobMode.DRY_RUN, instance="main")
        kill = KillSwitch(cfg.siftar.data_dir, conn)
        r = JobRunner(conn, job, kill=kill, breaker=breaker, clock=clock, sleep=clock.sleep)
        assert r.run(lambda c: (["x"], None), fail).report["assets_failed"] == 1
        return conn.execute("SELECT tries, status FROM assets").fetchone()

    for _ in range(4):
        assert tuple(look(JobKind.SCORE)) == (1, "failed")
    # Once its retry time has come, a failure counts again.
    conn.execute("UPDATE assets SET next_retry = '2000-01-01T00:00:00+00:00'")
    assert tuple(look(JobKind.SCORE)) == (2, "failed")


def test_a_graphics_card_does_one_run_at_a_time():
    busy, most = [], []

    class Session:
        def run(self, *a):
            busy.append(1)
            most.append(len(busy))
            time.sleep(0.02)
            busy.pop()

        def get_inputs(self):
            return ["x"]

    a, b = onnx._TakesTurns(Session()), onnx._TakesTurns(Session())
    ts = [threading.Thread(target=s.run, args=(None, {})) for s in (a, b, a, b)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert most == [1] * 4 and a.get_inputs() == ["x"]


def test_api(two):
    http, conn = two.http, two.conn
    st = http.get("/api/status", headers=AUTH).json()
    assert (st["models_at_once"], st["models_lowered_at"]) == (1, None)
    assert http.post("/api/models-at-once", json={"models": 2}).status_code == 401
    r = http.post("/api/models-at-once", headers=AUTH, json={"models": 3})
    assert r.json() == {"models_at_once": 3}
    for bad in (0, 5, "x"):
        r = http.post("/api/models-at-once", headers=AUTH, json={"models": bad})
        assert r.status_code == 422
    with tx(conn):
        effort.set_models(conn, 1, by_itself=True)
    assert http.get("/api/status", headers=AUTH).json()["models_lowered_at"]
    http.post("/api/models-at-once", headers=AUTH, json={"models": 2})
    st = http.get("/api/status", headers=AUTH).json()
    assert (st["models_at_once"], st["models_lowered_at"]) == (2, None)
    jobs = [create_job(conn, JobKind.SCORE, JobMode.DRY_RUN, instance=None) for _ in range(2)]
    for j in jobs:
        set_state(conn, j, worker.JobState.RUNNING)
    assert views.worker(conn)["jobs"] == jobs
    row = conn.execute("SELECT action FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert row["action"] == "models_at_once.2"


def test_a_search_for_piles_runs_next_to_a_model_but_not_the_rounds(two, seen, monkeypatch):
    from siftar.learned import find

    ran = []

    def run(conn, cfg, instance, client, job_id, **kw):
        with seen.lock:
            ran.append(threading.current_thread().name != "MainThread")
            seen.now += 1
            seen.met.set()
        assert seen.met.wait(10)
        with seen.lock:
            seen.now -= 1
        set_state(conn, job_id, worker.JobState.DONE)

    monkeypatch.setattr(find, "run_piles_job", run)
    _allow(two.conn, 2)
    seen.meet = 2  # the model's first picture waits for the search
    kw = {"instance": "main"}
    ensure_row(two.conn, "main")
    create_job(two.conn, JobKind.INVENTORY, JobMode.DRY_RUN, **kw)
    two.pool.step(two.conn)
    create_job(two.conn, JobKind.SCORE, JobMode.DRY_RUN, params={"model": NAME}, **kw)
    create_job(two.conn, JobKind.PILES, JobMode.DRY_RUN, params={"step": "find", "most": 0}, **kw)
    create_job(two.conn, JobKind.PILES, JobMode.DRY_RUN, params={"step": "ask", "round": 1}, **kw)
    while two.pool.step(two.conn):
        pass
    assert ran == [True, False]
    assert all(state == "done" for _, state in _kinds(two))


def test_items_immich_cannot_deliver_pause_each_model_and_continue_goes_past(two, monkeypatch):
    """Two models meet the same bad items: each pauses, and each goes on after them."""
    from siftar.scoring import job as scoring

    _allow(two.conn, 2)
    monkeypatch.setattr(scoring, "RunnerLimits", partial(RunnerLimits, poison_run=2))
    ids = sorted(two.immich.asset_ids())
    real, tried = AssetScorer.score, {NAME: [], OTHER: []}
    both = threading.Barrier(2)  # each has its list before the other fails anything

    def score(self, asset_id, kind, report):
        if asset_id == ids[0]:
            both.wait(10)
        if asset_id not in tried[self.model]:
            tried[self.model].append(asset_id)
        if asset_id in ids[1:3]:
            raise ServiceFault(ErrorCode.HTTP_5XX)
        real(self, asset_id, kind, report)

    monkeypatch.setattr(AssetScorer, "score", score)
    two.start()
    while two.pool.step(two.conn):
        pass
    jobs = two.conn.execute(
        "SELECT id, state, pause_reason FROM jobs WHERE kind = 'score'"
    ).fetchall()
    assert [(j["state"], j["pause_reason"]) for j in jobs] == [("paused", "unreadable_items")] * 2
    assert tried == {NAME: ids[:3], OTHER: ids[:3]}
    with tx(two.conn):
        two.conn.execute("UPDATE assets SET next_retry = NULL")  # their retry time has come
    for seen_ in tried.values():
        seen_.clear()
    for j in jobs:
        r = two.http.post(f"/api/jobs/{j['id']}/continue", headers=AUTH, json={})
        assert r.status_code == 200
    while two.pool.step(two.conn):
        pass
    assert tried == {NAME: ids[3:], OTHER: ids[3:]}
    assert _kinds(two) == ALL_DONE
    for j in jobs:
        assert views.job(two.conn, j["id"])["counts"]["assets_ok"] == 4
