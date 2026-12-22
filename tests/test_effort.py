"""Server load: model jobs rest between items, as set in Settings."""

from __future__ import annotations

import pytest
from test_api import AUTH, api  # noqa: F401 - fixture

from siftar import effort
from siftar.api import views
from siftar.db import kv_set, tx
from siftar.effort import Effort
from siftar.failures import ErrorCode, ServiceFault
from siftar.health import CircuitBreaker
from siftar.jobs import JobKind, JobMode, JobRunner, JobState, ask_stop, create_job
from siftar.rails import PAUSE_KV, KillSwitch, PauseReason

IDS = ["item-0", "item-1", "item-2", "item-3"]
WORK_S = 4.0


def _fetch(cursor):
    return (IDS[:2], "x") if cursor is None else (IDS[2:], None)


def _set(conn, to):
    with tx(conn):
        effort.set_level(conn, to)


@pytest.fixture
def run(conn, breaker, clock, data_dir):
    """Run four items of 4 s each; returns the result and how long it took."""
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")

    def go(kind=JobKind.SCORE, work=None, params=None):
        job = create_job(conn, kind, JobMode.DRY_RUN, instance="main", params=params)
        runner = JobRunner(
            conn,
            job,
            kill=KillSwitch(data_dir, conn),
            breaker=breaker,
            clock=clock,
            sleep=clock.sleep,
        )

        def default(asset, batch):
            clock.sleep(WORK_S)

        t0 = clock()
        res = runner.run(_fetch, (lambda a, b: work(job, a)) if work else default)
        return job, res, clock() - t0

    return go


@pytest.mark.parametrize("to,rest", [("full", 0), ("half", 1), ("quarter", 3)])
def test_rests_in_proportion(conn, run, to, rest):
    _set(conn, Effort(to))
    _, res, took = run()
    assert res.state is JobState.DONE and res.report["assets_ok"] == 4
    # No rest after the last item: the job is done.
    assert took == pytest.approx(4 * WORK_S + 3 * WORK_S * rest)


def test_full_speed_unless_set(conn):
    assert effort.level(conn) is Effort.FULL
    with tx(conn):
        kv_set(conn, effort.EFFORT_KV, "warp")
    assert effort.level(conn) is Effort.FULL


@pytest.mark.parametrize(
    "kind,params,rests",
    [(JobKind.TAG, None, False), (JobKind.TAG, {"auto": 1}, True), (JobKind.TRANSFER, None, False)],
)
def test_only_where_a_model_works(conn, run, kind, params, rests):
    _set(conn, Effort.HALF)
    _, _, took = run(kind, params=params)
    assert (took > 4 * WORK_S) is rests


def test_one_rest_is_never_very_long(conn):
    assert effort.rest_s(Effort.QUARTER, 3600) == effort.MAX_REST_S
    assert effort.rest_s(Effort.HALF, -1) == 0


def test_change_during_a_rest_counts_at_once(conn, run, clock, monkeypatch):
    _set(conn, Effort.QUARTER)
    sleep, n = clock.sleep, []

    def first_nap(s):
        sleep(s)
        if s == 1.0 and not n:
            n.append(1)
            _set(conn, Effort.FULL)

    monkeypatch.setattr(clock, "sleep", first_nap)
    job, _, took = run()
    assert took == pytest.approx(4 * WORK_S + 1.0)
    # The time left is worked out from the new speed on.
    assert views.job(conn, job)["progress"]["since_done"] == 1


@pytest.mark.parametrize("how", ["stop", "pause"])
def test_stop_and_pause_end_a_rest(conn, run, clock, monkeypatch, how):
    _set(conn, Effort.QUARTER)
    sleep, jobs = clock.sleep, []

    def nap(s):
        sleep(s)
        if s == 1.0:
            with tx(conn):
                if how == "stop":
                    ask_stop(conn, jobs[0])
                else:
                    kv_set(conn, PAUSE_KV, "1")

    monkeypatch.setattr(clock, "sleep", nap)

    def work(job, asset):
        jobs.append(job)
        sleep(100)

    _, res, took = run(work=work)
    assert len(jobs) == 1 and took == pytest.approx(101)
    want = PauseReason.OPERATOR if how == "stop" else PauseReason.KILL_SWITCH
    assert res.reason is want


def test_waiting_for_immich_is_not_work(conn, run, clock, breaker):
    _set(conn, Effort.HALF)
    hit = []

    def work(job, asset):
        if not hit:
            hit.append(asset)
            for _ in range(20):
                CircuitBreaker.failure(breaker)
            raise ServiceFault(ErrorCode.HTTP_5XX)
        clock.sleep(WORK_S)

    _, res, took = run(work=work)
    assert res.state is JobState.DONE
    assert took < 4 * WORK_S * 2 + breaker.cfg.cooldown_s + 5


def test_api(api, conn):  # noqa: F811
    http, *_ = api
    assert http.get("/api/status", headers=AUTH).json()["effort"] == "full"
    assert http.post("/api/effort", json={"level": "half"}).status_code == 401
    r = http.post("/api/effort", headers=AUTH, json={"level": "half"})
    assert r.json() == {"effort": "half"}
    assert http.get("/api/status", headers=AUTH).json()["effort"] == "half"
    assert http.post("/api/effort", headers=AUTH, json={"level": "0"}).status_code == 422
    row = conn.execute("SELECT action FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert row["action"] == "effort.half"
