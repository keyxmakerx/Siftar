"""End-to-end checks of the job runner and inventory against the mock Immich."""

import json

import httpx

from siftar.health import BreakerState
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobMode, JobRunner, JobState, RunnerLimits, create_job
from siftar.rails import KillSwitch, PauseReason
from siftar.secrets import SecretStore


def client_for(cfg, immich, breaker):
    return make_client(cfg, cfg.instance("main"), breaker=breaker, transport=immich.transport)


def asset_rows(conn):
    return {r["asset_id"]: dict(r) for r in conn.execute("SELECT * FROM assets")}


def test_inventory_records_ids_and_types(cfg, conn, immich, breaker, clock):
    with client_for(cfg, immich, breaker) as c:
        job, res = run_inventory(conn, cfg, "main", c, page_size=5, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    rows = asset_rows(conn)
    assert len(rows) == 15
    assert sorted({r["type"] for r in rows.values()}) == ["image", "video"]
    assert res.report["assets_ok"] == 15
    assert conn.execute("SELECT batch FROM jobs WHERE id=?", (job,)).fetchone()[0] == 3


def test_inventory_cursor_paging(cfg, conn, breaker, clock):
    from siftar.testing.mock_immich import MockImmich

    m = MockImmich(n_images=7, cursor_paging=True)
    with client_for(cfg, m, breaker) as c:
        _, res = run_inventory(conn, cfg, "main", c, page_size=3, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE and len(asset_rows(conn)) == 7


def test_rerun_is_idempotent(cfg, conn, immich, breaker, clock):
    with client_for(cfg, immich, breaker) as c:
        run_inventory(conn, cfg, "main", c, page_size=5, sleep=clock.sleep, clock=clock)
        before = asset_rows(conn)
        run_inventory(conn, cfg, "main", c, page_size=5, sleep=clock.sleep, clock=clock)
    after = asset_rows(conn)
    assert before.keys() == after.keys()
    assert all(before[k]["status"] == after[k]["status"] for k in before)


def test_outage_mid_run_waits_and_resumes(cfg, conn, immich, breaker, clock):
    calls = {"n": 0}

    def flaky(request):
        if request.url.path == "/api/search/metadata":
            calls["n"] += 1
            if 2 <= calls["n"] <= 7:  # second page fails six times in a row
                import httpx

                return httpx.Response(503, json={"message": "busy"})
        return None

    immich.hook = flaky
    with client_for(cfg, immich, breaker) as c:
        _, res = run_inventory(conn, cfg, "main", c, page_size=5, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    assert len(asset_rows(conn)) == 15
    assert breaker.open_count >= 1
    assert breaker.state is BreakerState.CLOSED
    # No asset was marked failed because of the outage.
    assert all(r["status"] == "new" for r in asset_rows(conn).values())


def test_long_outage_pauses_job(cfg, conn, immich, breaker, clock):
    immich.down = True
    with client_for(cfg, immich, breaker) as c:
        job, res = run_inventory(conn, cfg, "main", c, page_size=5, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.BREAKER
    immich.down = False
    breaker.success()
    with client_for(cfg, immich, breaker) as c:
        _, res = run_inventory(
            conn, cfg, "main", c, job_id=job, page_size=5, sleep=clock.sleep, clock=clock
        )
    assert res.state is JobState.DONE and len(asset_rows(conn)) == 15


def test_wrong_key_pauses_waiting_for_key(cfg, conn, immich, breaker, clock):
    immich.api_key = "rotated"
    with client_for(cfg, immich, breaker) as c:
        _, res = run_inventory(conn, cfg, "main", c, sleep=clock.sleep, clock=clock)
    assert res.reason is PauseReason.WAITING_FOR_KEY
    assert breaker.state is BreakerState.CLOSED  # auth is not an outage


def test_swapped_identity_stops_the_job(cfg, conn, immich, breaker, clock):
    with client_for(cfg, immich, breaker) as c:
        run_inventory(conn, cfg, "main", c, page_size=5, sleep=clock.sleep, clock=clock)
    immich.owner_id = "0b0b0b0b-0000-4000-8000-0000000000ff"  # a different key owner
    with client_for(cfg, immich, breaker) as c:
        _, res = run_inventory(conn, cfg, "main", c, page_size=5, sleep=clock.sleep, clock=clock)
    assert res.reason is PauseReason.IDENTITY_CHANGED


def test_kill_switch_pauses_before_work(cfg, conn, immich, breaker, clock, data_dir):
    (data_dir / "PAUSE").touch()
    with client_for(cfg, immich, breaker) as c:
        _, res = run_inventory(conn, cfg, "main", c, sleep=clock.sleep, clock=clock)
    assert res.reason is PauseReason.KILL_SWITCH
    assert len(asset_rows(conn)) == 0


def test_missing_key_is_not_a_crash(cfg, conn, immich, secrets_dir):
    (secrets_dir / "main.key").unlink()
    import pytest

    from siftar.secrets import SecretMissing

    with pytest.raises(SecretMissing):
        make_client(
            cfg, cfg.instance("main"), transport=immich.transport, secrets=SecretStore(secrets_dir)
        )


def _per_asset_job(cfg, conn, immich, breaker, clock, data_dir, limits=None):
    with client_for(cfg, immich, breaker) as c:
        run_inventory(conn, cfg, "main", c, page_size=50, sleep=clock.sleep, clock=clock)
        ids = immich.asset_ids()
        job = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
        runner = JobRunner(
            conn,
            job,
            kill=KillSwitch(data_dir, conn),
            breaker=breaker,
            limits=limits or RunnerLimits(),
            probe=c.ping,
            clock=clock,
            sleep=clock.sleep,
        )
        pages = [ids[:8], ids[8:]]

        def fetch(cur):
            i = int(cur or 0)
            return pages[i], (str(i + 1) if i + 1 < len(pages) else None)

        res = runner.run(fetch, lambda aid, batch: c.asset(aid))
    return res


def test_one_bad_asset_fails_alone(cfg, conn, immich, breaker, clock, data_dir):
    bad = immich.asset_ids()[3]
    immich.asset_status[bad] = 404
    res = _per_asset_job(cfg, conn, immich, breaker, clock, data_dir)
    assert res.state is JobState.DONE
    assert res.report["assets_ok"] == 14 and res.report["assets_failed"] == 1
    row = asset_rows(conn)[bad]
    assert row["status"] == "failed" and row["tries"] == 1 and row["error_code"] == "http_404"
    assert breaker.state is BreakerState.CLOSED


def test_poison_asset_is_told_apart_from_an_outage(cfg, conn, immich, breaker, clock, data_dir):
    bad = immich.asset_ids()[5]
    immich.asset_status[bad] = 500  # this asset always makes the server error
    res = _per_asset_job(cfg, conn, immich, breaker, clock, data_dir)
    assert res.state is JobState.DONE
    assert res.report["assets_poison"] == 1 and res.report["assets_ok"] == 14
    assert asset_rows(conn)[bad]["status"] == "failed"


def test_parked_after_retries(cfg, conn, immich, breaker, clock, data_dir):
    bad = immich.asset_ids()[0]
    immich.asset_status[bad] = 400
    for _ in range(4):
        _per_asset_job(cfg, conn, immich, breaker, clock, data_dir)
    assert asset_rows(conn)[bad]["status"] == "parked"


def test_siftar_fault_stops_job_and_keeps_state(cfg, conn, immich, breaker, clock, data_dir):
    with client_for(cfg, immich, breaker) as c:
        run_inventory(conn, cfg, "main", c, sleep=clock.sleep, clock=clock)
    job = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
    runner = JobRunner(
        conn, job, kill=KillSwitch(data_dir, conn), breaker=breaker, clock=clock, sleep=clock.sleep
    )

    def work(aid, batch):
        raise KeyError("bug")

    res = runner.run(lambda cur: (immich.asset_ids()[:2], None), work)
    assert res.state is JobState.FAILED
    row = conn.execute(
        "SELECT state, pause_reason, counters FROM jobs WHERE id=?", (job,)
    ).fetchone()
    assert row["state"] == "failed" and row["pause_reason"] == "siftar_fault"
    assert json.loads(row["counters"]) == {}


def _slow_and_broken(immich, clock, bad, each_s=200):
    """Immich takes its time and then fails on these, while it answers the rest."""

    def hook(request):
        if request.url.path.rsplit("/", 1)[-1] in bad:
            clock.sleep(each_s)
            return httpx.Response(500, json={"message": "no"})
        return None

    immich.hook = hook


def test_bad_assets_in_a_row_are_no_outage(cfg, conn, immich, breaker, clock, data_dir):
    """Together they take longer than an outage may last, but Immich is up."""
    _slow_and_broken(immich, clock, immich.asset_ids()[2:12])
    res = _per_asset_job(cfg, conn, immich, breaker, clock, data_dir)
    assert res.state is JobState.DONE
    assert res.report["assets_poison"] == 10 and res.report["assets_ok"] == 5


def test_bad_assets_among_good_ones_never_pause(cfg, conn, immich, breaker, clock, data_dir):
    _slow_and_broken(immich, clock, immich.asset_ids()[::2])
    limits = RunnerLimits(poison_run=2)
    res = _per_asset_job(cfg, conn, immich, breaker, clock, data_dir, limits)
    assert res.state is JobState.DONE and res.report["assets_poison"] == 8


def test_too_many_bad_assets_in_a_row_pause_and_continue_goes_past_them(
    cfg, conn, immich, breaker, clock, data_dir
):
    with client_for(cfg, immich, breaker) as c:
        run_inventory(conn, cfg, "main", c, page_size=50, sleep=clock.sleep, clock=clock)
    ids = immich.asset_ids()
    bad = ids[2:9]  # over the end of the first batch
    _slow_and_broken(immich, clock, bad)
    job = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
    pages = [ids[:8], ids[8:]]
    tried = []

    def fetch(cur):
        i = int(cur or 0)
        return pages[i], (str(i + 1) if i + 1 < len(pages) else None)

    def run():
        tried.clear()
        with client_for(cfg, immich, breaker) as c:
            runner = JobRunner(
                conn,
                job,
                kill=KillSwitch(data_dir, conn),
                breaker=breaker,
                limits=RunnerLimits(poison_run=3),
                probe=c.ping,
                clock=clock,
                sleep=clock.sleep,
            )

            def work(aid, batch):
                if aid not in tried:
                    tried.append(aid)
                c.asset(aid)

            return runner.run(fetch, work)

    res = run()
    assert (res.state, res.reason) == (JobState.PAUSED, PauseReason.UNREADABLE_ITEMS)
    assert tried == ids[:5]
    rows = asset_rows(conn)
    assert all(rows[a]["status"] == "failed" and rows[a]["next_retry"] for a in ids[2:5])
    assert run().reason is PauseReason.UNREADABLE_ITEMS and tried == ids[5:8]
    # The rest has one bad item: it goes on to the end, each item counted once.
    res = run()
    assert res.state is JobState.DONE and tried == ids[8:]
    assert res.report["assets_poison"] == 7 and res.report["assets_ok"] == 8
    assert {asset_rows(conn)[a]["tries"] for a in bad} == {1}


def test_an_outage_still_pauses_after_the_same_time(cfg, conn, immich, breaker, clock, data_dir):
    with client_for(cfg, immich, breaker) as c:
        run_inventory(conn, cfg, "main", c, page_size=50, sleep=clock.sleep, clock=clock)
        ids = immich.asset_ids()
        _slow_and_broken(immich, clock, ids[:1], each_s=300)  # one bad item, then it is down
        job = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
        runner = JobRunner(
            conn,
            job,
            kill=KillSwitch(data_dir, conn),
            breaker=breaker,
            probe=c.ping,
            clock=clock,
            sleep=clock.sleep,
        )
        down_at = []

        def work(aid, batch):
            if aid == ids[3]:
                immich.down = True
                down_at.append(clock())
            c.asset(aid)

        res = runner.run(lambda cur: (ids, None), work)
    assert res.reason is PauseReason.BREAKER
    assert 1800 <= clock() - down_at[0] < 1800 + 2 * 300
    assert res.report["assets_failed"] == 0  # the outage failed nothing by itself
