"""What the page needs to follow a job: progress, stop, the worker's alive
note, a restart part way, and the link between a dry run and its real run."""

from __future__ import annotations

import datetime as _dt
import json

import pytest
from starlette.testclient import TestClient
from test_api import AUTH, KEY, _seed, api  # noqa: F401 - fixture

from siftar import worker
from siftar.api import views
from siftar.api.app import create_app
from siftar.db import kv_get, kv_set, tx, utcnow
from siftar.jobs import (
    PROGRESS_S,
    JobKind,
    JobMode,
    JobRunner,
    JobState,
    ask_stop,
    create_job,
    job_row,
    set_state,
    stop_asked,
)
from siftar.rails import KillSwitch, PauseReason, RailTripped

IDS = [f"item-{n:02d}" for n in range(10)]


def _fetch(cursor):
    left = [i for i in IDS if i > (cursor or "")]
    return left[:4], (left[3] if len(left) > 4 else None)


def _left(cursor):
    return len([i for i in IDS if i > (cursor or "")])


@pytest.fixture
def make(cfg, conn, breaker, clock, data_dir):
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
    job = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")

    def runner():
        return JobRunner(
            conn,
            job,
            kill=KillSwitch(data_dir, conn),
            breaker=breaker,
            clock=clock,
            sleep=clock.sleep,
        )

    return job, runner


def _progress(conn, job):
    return views.job(conn, job)["progress"]


def test_progress_moves_inside_a_batch(conn, make, clock):
    job, runner = make
    seen = []

    def work(asset, batch):
        clock.sleep(PROGRESS_S)
        seen.append((_progress(conn, job)["done"], job_row(conn, job)["counters"]))

    res = runner().run(_fetch, work, remaining=_left)
    assert res.state is JobState.DONE
    assert [d for d, _ in seen] == list(range(10))
    assert seen[3][1] == "{}"  # the counts themselves are saved once a batch
    p = _progress(conn, job)
    assert p["done"] == p["total"] == 10 and p["at"] and p["waiting"] is None


def test_unknown_or_broken_total_never_stops_a_job(conn, make):
    job, runner = make

    def broken(cursor):
        raise RuntimeError("no")

    assert runner().run(_fetch, lambda a, b: None, remaining=broken).state is JobState.DONE
    assert _progress(conn, job)["total"] is None


def test_total_that_proves_too_small_is_dropped(conn, make):
    job, runner = make
    runner().run(_fetch, lambda a, b: None, remaining=lambda c: 3)
    assert _progress(conn, job) | {"total": None} == _progress(conn, job)


def test_continue_keeps_the_counts_without_counting_twice(conn, make):
    job, runner = make
    hit = []

    def work(asset, batch):
        if asset == IDS[6] and not hit:
            hit.append(asset)
            raise RailTripped(PauseReason.SHIFT)

    first = runner().run(_fetch, work, remaining=_left)
    assert first.state is JobState.PAUSED
    # Items 5 and 6 were looked at, but their batch isn't saved: they come again.
    assert json.loads(job_row(conn, job)["counters"])["assets_ok"] == 4
    again = runner()
    assert again.run(_fetch, work, remaining=_left).state is JobState.DONE
    assert json.loads(job_row(conn, job)["counters"])["assets_ok"] == 10
    p = _progress(conn, job)
    assert (p["since_done"], p["done"], p["total"]) == (4, 10, 10)


def test_stop_while_running(conn, make):
    job, runner = make
    done = []

    def work(asset, batch):
        done.append(asset)
        if len(done) == 6:
            with tx(conn):
                ask_stop(conn, job)

    res = runner().run(_fetch, work, remaining=_left)
    assert (res.state, res.reason) == (JobState.FAILED, PauseReason.OPERATOR)
    r = job_row(conn, job)
    assert (r["state"], r["pause_reason"]) == ("failed", "operator")
    assert done == IDS[:6] and json.loads(r["counters"])["assets_ok"] == 6
    assert not stop_asked(conn, job)


def test_stop_that_came_too_late_is_forgotten(conn, make):
    job, runner = make

    def work(asset, batch):
        if asset == IDS[-1]:
            with tx(conn):
                ask_stop(conn, job)

    assert runner().run(_fetch, work).state is JobState.DONE
    assert not stop_asked(conn, job)


# -- the worker ------------------------------------------------------------------


def test_alive_note(cfg, conn):
    assert views.worker(conn)["state"] == "unknown"
    worker.note_alive(conn)
    assert views.worker(conn)["state"] == "running"
    old = _dt.datetime.now(_dt.UTC) - _dt.timedelta(seconds=views.WORKER_GONE_S + 5)
    with tx(conn):
        kv_set(conn, worker.ALIVE_KV, json.dumps({"at": old.isoformat(timespec="seconds")}))
    w = views.worker(conn)
    assert w["state"] == "stopped" and w["job"] is None
    for junk in ("nope", '{"at": 3}', '{"at": "soon"}', '{"at": "2026-01-01T00:00:00"}', "[]"):
        with tx(conn):
            kv_set(conn, worker.ALIVE_KV, junk)
        assert views.worker(conn)["state"] in ("unknown", "stopped"), junk


def test_alive_thread_writes_and_stops(cfg, conn):
    stop = worker.start_alive(cfg.db_path)
    try:
        for _ in range(200):
            if kv_get(conn, worker.ALIVE_KV):
                break
            stop.wait(0.02)
        assert views.worker(conn)["state"] == "running"
    finally:
        stop.set()


def test_restart_puts_the_workers_job_back(conn, make):
    job, _ = make
    cli = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
    assert worker.claim(conn)["id"] == job
    set_state(conn, cli, JobState.RUNNING)  # run from the command line
    assert worker.recover(conn) == [job]
    assert job_row(conn, job)["state"] == "pending"
    assert job_row(conn, cli)["state"] == "running"
    assert worker.recover(conn) == []


def test_job_that_keeps_taking_the_worker_down_is_paused(conn, make):
    job, _ = make
    for _ in range(worker.RECOVER_TRIES):
        worker.claim(conn)
        worker.recover(conn)
        assert job_row(conn, job)["state"] == "pending"
    worker.claim(conn)
    worker.recover(conn)
    r = job_row(conn, job)
    assert (r["state"], r["pause_reason"]) == ("paused", "siftar_fault")


def test_job_that_gets_further_is_not_paused(conn, make):
    job, _ = make
    for batch in range(worker.RECOVER_TRIES + 3):
        worker.claim(conn)
        conn.execute("UPDATE jobs SET batch = ? WHERE id = ?", (batch, job))
        worker.recover(conn)
        assert job_row(conn, job)["state"] == "pending"


# -- the API ---------------------------------------------------------------------


def _inventory(http, work):
    http.post("/api/jobs", headers=AUTH, json={"kind": "inventory", "instance": "main"})
    work()


def test_dry_run_and_real_run_are_linked_and_written_once(api, conn):  # noqa: F811
    http, work, immich, *_ = api
    _inventory(http, work)
    _seed(conn, immich)
    dry = http.post("/api/jobs", headers=AUTH, json={"kind": "tag", "instance": "main"}).json()
    work()
    live = http.post(f"/api/jobs/{dry['job']}/write", headers=AUTH, json={}).json()["job"]
    r = http.post(f"/api/jobs/{dry['job']}/write", headers=AUTH, json={})
    assert r.status_code == 409 and r.json() == {"error": "already_written"}
    jobs = {j["id"]: j for j in http.get("/api/jobs", headers=AUTH).json()["jobs"]}
    assert jobs[dry["job"]]["written_as"] == {"id": live, "state": "pending", "reason": None}
    assert jobs[live]["from_job"] == dry["job"]
    # Stopped: the same dry run can be written again.
    assert http.post(f"/api/jobs/{live}/stop", headers=AUTH, json={}).json()["state"] == "stopped"
    assert http.post(f"/api/jobs/{dry['job']}/write", headers=AUTH, json={}).status_code == 201


def test_stop_a_running_job(api, conn):  # noqa: F811
    http, work, immich, *_ = api
    _inventory(http, work)
    _seed(conn, immich)
    jid = http.post("/api/jobs", headers=AUTH, json={"kind": "tag", "instance": "main"}).json()[
        "job"
    ]
    set_state(conn, jid, JobState.RUNNING)
    worker.note_alive(conn)
    assert http.post(f"/api/jobs/{jid}/stop", headers=AUTH, json={}).json()["state"] == "stopping"
    assert http.get(f"/api/jobs/{jid}", headers=AUTH).json()["stopping"] is True
    # No worker to stop it: it is stopped right here.
    with tx(conn):
        kv_set(conn, worker.ALIVE_KV, None)
    assert http.post(f"/api/jobs/{jid}/stop", headers=AUTH, json={}).json()["state"] == "stopped"
    assert job_row(conn, jid)["state"] == "failed"
    assert http.post(f"/api/jobs/{jid}/stop", headers=AUTH, json={}).status_code == 409


def test_unfinished_jobs_show_however_old(cfg, conn):
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
    first = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
    for _ in range(views.PAGE + 5):
        jid = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
        set_state(conn, jid, JobState.DONE)
    out = views.jobs(conn)
    assert out["more"] and out["jobs"][-1]["id"] == first
    assert len(out["jobs"]) == views.PAGE + 1
    last = views.jobs(conn, page=1)
    assert not last["more"] and len(last["jobs"]) == 6


def test_history_is_one_line_per_job(cfg, conn):
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
    job = create_job(conn, JobKind.TAG, JobMode.LIVE, instance="main")
    with tx(conn):
        for batch in (1, 2, 3):
            conn.execute(
                "INSERT INTO ledger(job_id, batch, instance, asset_id, action, target, at)"
                " VALUES (?, ?, 'main', ?, 'tag.add', 't', ?)",
                (job, batch, f"a{batch}", utcnow()),
            )
    hist = views.history(conn)
    assert not hist["more"] and len(hist["batches"]) == 1
    b = hist["batches"][0]
    assert (b["job"], b["mode"], b["batches"], b["changes"]) == (job, "live", 3, {"tag.add": 3})


def test_status_before_the_worker_ever_ran(cfg):
    with TestClient(create_app(cfg, admin_key=KEY)) as http:
        w = http.get("/api/status", headers=AUTH).json()["worker"]
    assert w == {"state": "unknown", "seen_at": None, "job": None, "jobs": [], "queued": 0}


def test_a_job_that_pauses_again_says_so_on_every_page(api, conn):  # noqa: F811
    http = api[0]
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
    job = create_job(conn, JobKind.SCORE, JobMode.DRY_RUN, instance="main", params={"model": "m"})
    quiet = create_job(conn, JobKind.CAPTION, JobMode.LIVE, instance="main")
    auto = create_job(conn, JobKind.TAG, JobMode.LIVE, instance="main", params={"auto": 1})
    set_state(conn, job, JobState.PAUSED, PauseReason.SIFTAR_FAULT)
    set_state(conn, quiet, JobState.PAUSED, PauseReason.NIGHT_WINDOW)
    set_state(conn, auto, JobState.PAUSED, PauseReason.BREAKER)

    def doc():
        return http.get(f"/api/jobs/{job}", headers=AUTH).json()

    assert doc()["paused_again"] is False
    assert http.get("/api/status", headers=AUTH).json()["paused_jobs"] == [
        {
            "id": job,
            "kind": "score",
            "model": "m",
            "instance": "main",
            "reason": "siftar_fault",
            "rules": [],
            "immich": None,
        }
    ]
    assert http.post(f"/api/jobs/{job}/continue", headers=AUTH, json={}).status_code == 200
    assert doc()["paused_again"] is False  # queued
    assert http.get("/api/status", headers=AUTH).json()["paused_jobs"] == []
    set_state(conn, job, JobState.PAUSED, PauseReason.SIFTAR_FAULT)
    assert doc()["paused_again"] is True
