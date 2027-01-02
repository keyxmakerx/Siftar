"""Deleting a transfer's dry run."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_transfer import ALBUM, AUTH, KEY, two  # noqa: F401 - a fixture

from siftar.api.app import create_app
from siftar.jobs import JobKind, JobMode, JobState, create_job, set_state
from siftar.worker import run_one


@pytest.fixture
def env(two, clock):  # noqa: F811
    c2, conn, src, dst, client = two
    http = TestClient(create_app(c2, admin_key=KEY))

    def post(path, **body):  # noqa: ANN001, ANN003
        r = http.post(f"/api/jobs{path}", headers=AUTH, json=body)
        return r.status_code, r.json()

    def work():
        return run_one(conn, c2, client_factory=lambda _, n: client(n), sleep=clock.sleep)

    def dry(**more):  # noqa: ANN003
        code, r = post("", kind="transfer", source="main", instance="backup", album=ALBUM, **more)
        assert code == 201
        return r["job"]

    return conn, src, dst, http, post, work, dry


def state(conn, job):  # noqa: ANN001
    return conn.execute("SELECT state FROM jobs WHERE id = ?", (job,)).fetchone()


def test_a_finished_dry_run_goes_for_good(env):
    conn, src, dst, http, post, work, dry = env
    job, other = dry(into="Holiday"), dry()
    assert post(f"/{job}/delete") == (409, {"error": "not_deletable"})  # still queued
    work(), work()
    assert state(conn, job)["state"] == "done"
    assert post(f"/{job}/delete") == (200, {"job": job, "deleted": True})
    assert [j["id"] for j in http.get("/api/jobs", headers=AUTH).json()["jobs"]] == [other]
    for path in ("delete", "write", "dismiss", "continue"):
        assert post(f"/{job}/{path}")[0] == 404, path
    assert http.get(f"/api/jobs/{job}/plan", headers=AUTH).status_code == 404
    assert src.writes == dst.writes == 0
    last = conn.execute("SELECT action, job_id FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(last) == ("delete.transfer", job)
    assert dry() > other  # a number is never used twice
    assert post(f"/{other}/write")[0] == 201  # the other one still works


@pytest.mark.parametrize("how", [JobState.PAUSED, JobState.FAILED])
def test_one_that_did_not_finish_goes_too(env, how):
    conn, _, _, _, post, _, dry = env
    job = dry()
    set_state(conn, job, how)
    assert post(f"/{job}/delete")[0] == 200
    assert state(conn, job) is None


def test_a_dismissed_one_goes_too(env):
    conn, _, _, _, post, work, dry = env
    job = dry()
    work()
    assert post(f"/{job}/dismiss")[0] == 200
    assert post(f"/{job}/delete")[0] == 200


def test_a_real_run_and_its_dry_run_stay(env):
    conn, _, _, _, post, work, dry = env
    job = dry()
    work()
    live = post(f"/{job}/write")[1]["job"]
    for done in (False, True):
        if done:
            work()
        assert post(f"/{job}/delete") == (409, {"error": "delete_in_use"})
        assert post(f"/{live}/delete") == (409, {"error": "not_deletable"})
    set_state(conn, live, JobState.FAILED)  # what it copied can still be undone
    assert post(f"/{job}/delete") == (409, {"error": "delete_in_use"})
    assert conn.execute("SELECT COUNT(*) FROM ledger WHERE job_id = ?", (live,)).fetchone()[0]


def test_other_kinds_and_strangers_are_refused(env):
    conn, _, _, http, post, _, dry = env
    job = dry()
    tag = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="backup")
    set_state(conn, tag, JobState.DONE)
    assert post(f"/{tag}/delete") == (409, {"error": "not_deletable"})
    assert post("/999/delete")[0] == 404
    set_state(conn, job, JobState.DONE)
    assert http.post(f"/api/jobs/{job}/delete", json={}).status_code == 401
    assert state(conn, job) is not None
