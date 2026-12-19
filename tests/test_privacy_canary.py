"""The privacy canary: content must never reach logs, reports, errors or the DB.

The mock Immich puts a canary string in every file name, path, caption, EXIF
field, tag name, user name and error body. Each scenario below runs real code
paths, then everything Siftar produced is searched for the canary.
"""

from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout

import httpx
import pytest

from siftar import cli, safelog
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobMode, JobRunner, RunnerLimits, create_job
from siftar.rails import KillSwitch
from siftar.testing.mock_immich import CANARY, MockImmich

SCENARIOS = {
    "clean": {},
    "down": {"down": True},
    "timeout": {"timeout": True},
    "garbage": {"garbage_search": True},
    "unauthorised": {"api_key": "other"},
    "server_errors": {"next_statuses": [500, 502, 503, 429, 500, 500]},
    "cursor": {"cursor_paging": True},
}


def _assert_clean(*blobs: str | bytes) -> None:
    for b in blobs:
        data = b.encode() if isinstance(b, str) else b
        assert CANARY.encode() not in data
        assert CANARY.lower().encode() not in data.lower()


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_canary_never_leaks(name, cfg, conn, breaker, clock, data_dir, logbuf):
    immich = MockImmich(n_images=9, n_videos=2, **SCENARIOS[name])
    errors: list[str] = []
    reports: list[str] = []
    with make_client(cfg, cfg.instance("main"), breaker=breaker, transport=immich.transport) as c:
        try:
            _, res = run_inventory(
                conn, cfg, "main", c, page_size=4, sleep=clock.sleep, clock=clock
            )
            reports.append(res.report.to_json())
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc) + str(exc))

        # Per-asset calls, including asset faults with content-bearing bodies.
        immich.down = immich.timeout = immich.garbage_search = False
        immich.next_statuses.clear()
        ids = immich.asset_ids()
        immich.asset_status[ids[0]] = 404
        immich.asset_status[ids[1]] = 500
        job = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
        runner = JobRunner(
            conn,
            job,
            kill=KillSwitch(data_dir, conn),
            breaker=breaker,
            limits=RunnerLimits(),
            probe=c.ping,
            clock=clock,
            sleep=clock.sleep,
        )
        res = runner.run(lambda cur: (ids, None), lambda aid, b: c.asset(aid))
        reports.append(res.report.to_json())

        for call in (c.identity, c.key_permissions, lambda: c.asset(ids[0])):
            try:
                call()
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc) + str(exc))

    conn.execute("PRAGMA wal_checkpoint(FULL)")
    db_bytes = b"".join(p.read_bytes() for p in data_dir.glob("siftar.db*"))
    _assert_clean(
        logbuf.getvalue(), *reports, *errors, db_bytes, json.dumps(safelog.metrics.snapshot())
    )


def test_exception_chains_hold_no_content(cfg, breaker):
    def body(request):
        return httpx.Response(500, text=f"Traceback ... /library/{CANARY}/x.jpg")

    immich = MockImmich()
    immich.hook = body
    with make_client(cfg, cfg.instance("main"), breaker=breaker, transport=immich.transport) as c:
        with pytest.raises(Exception) as info:
            c.identity()
    exc = info.value
    seen = []
    while exc is not None:
        seen.append(repr(exc) + str(exc))
        exc = exc.__cause__ or exc.__context__
    _assert_clean(*seen)
    assert info.value.__suppress_context__


def test_cli_output_is_clean(cfg, data_dir, secrets_dir, tmp_path, monkeypatch, logbuf):
    """Run the CLI against the mock: stdout and stderr stay canary-free."""
    immich = MockImmich(n_images=5)
    import siftar.instances as inst

    real = inst.make_client
    monkeypatch.setattr(
        cli,
        "make_client",
        lambda c, i, **kw: real(c, i, transport=immich.transport, **kw),
    )
    conf = tmp_path / "siftar.toml"
    conf.write_text(
        f'[siftar]\ndata_dir = "{data_dir}"\nsecrets_dir = "{secrets_dir}"\n'
        '[[instances]]\nname = "main"\nurl = "http://immich-server:2283"\nkey_file = "main.key"\n'
    )
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    out = io.StringIO()
    with redirect_stdout(out):
        for argv in (
            ["pin", "--instance", "main"],
            ["inventory", "--instance", "main"],
            ["status"],
            ["pause"],
            ["resume"],
        ):
            assert cli.main(["--config", str(conf), *argv]) == 0
    _assert_clean(out.getvalue(), err.getvalue(), logbuf.getvalue())
    status = json.loads(out.getvalue().split("\n}\n")[2] + "\n}")
    assert status["assets"]["main"]["new"] == 5


def test_the_check_itself_catches_a_leak():
    with pytest.raises(AssertionError):
        _assert_clean(f"x {CANARY.lower()} y")
    assert CANARY in json.dumps(MockImmich().assets[0])
