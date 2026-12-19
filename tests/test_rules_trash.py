"""Rules that send items to Immich's trash: off by default, typed confirm, cap, undo."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_rules import REnv
from test_tagging import _cfg

from siftar.api.app import create_app
from siftar.config import Config
from siftar.jobs import JobState
from siftar.rails import PauseReason
from siftar.rules.job import ConfirmRequired
from siftar.rules.model import Rules
from siftar.testing.mock_immich import MockImmich
from siftar.undo import run_undo
from siftar.worker import run_one

KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}

TRASH_RULES = """
[[rules]]
title = "Beach album"
when = { all = ["Scene/Beach"] }
then = { album = "Beach" }

[[rules]]
title = "Dogs out"
when = { any = ["Animal/Dog"] }
then = { trash = true }
"""


def _with(cfg: Config, rules_file, *, allow: bool, **rails) -> Config:
    raw = cfg.model_dump(mode="json")
    raw["rules"] = {"file": str(rules_file), "allow_trash": allow}
    raw["rails"].update(rails)
    return Config.model_validate(raw)


@pytest.fixture
def tenv(cfg, conn, breaker, clock, tmp_path):
    e = REnv(_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=10))
    for i in range(10):
        e.score(i, {"sky": 0.9, "beach": 0.8 if i % 2 else 0.1, "dog": 0.6 if i < 3 else 0.0})
    e.dry_then_live()  # Siftar tags: Sky on all, Beach on odd, Dog on 0-2
    e.rules_path.write_text(TRASH_RULES)
    e.cfg = _with(e.cfg, e.rules_path, allow=True)
    e.asset(2)["isFavorite"] = True  # a favourite is never trashed
    yield e
    e.client.close()


def _trashed(e) -> set[int]:
    return {i for i in range(10) if e.asset(i).get("isTrashed")}


def test_trash_rule_stands_alone():
    ok = {"title": "x", "when": {"all": ["A/B"]}, "then": {"trash": True}}
    Rules.model_validate({"rules": [ok]})
    for then in ({"trash": True, "album": "X"}, {"trash": False}):
        with pytest.raises(ValueError):
            Rules.model_validate({"rules": [{**ok, "then": then}]})


def test_dry_run_counts_and_skips_favourites(tenv):
    w = tenv.immich.writes
    _, res = tenv.rules(False)
    c = res.report.counts()
    assert tenv.immich.writes == w
    assert c["to_trash"] == 2 and c["trash_skipped_favorite"] == 1
    assert not _trashed(tenv)


def test_live_needs_the_typed_confirmation(tenv):
    tenv.rules(False)
    with pytest.raises(ConfirmRequired):
        tenv.rules(True)
    assert not _trashed(tenv)


def test_off_by_default_pauses_before_anything(tenv):
    tenv.cfg = _with(tenv.cfg, tenv.rules_path, allow=False)
    tenv.rules(False)
    w = tenv.immich.writes
    _, res = tenv.rules(True, confirm_trash=True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.TRASH_OFF
    assert tenv.immich.writes == w and not _trashed(tenv)


def test_trash_once_then_undo_restores(tenv):
    tenv.rules(False)
    job, res = tenv.rules(True, confirm_trash=True)
    assert res.state is JobState.DONE
    assert res.report["trashed"] == 2 and _trashed(tenv) == {0, 1}
    assert tenv.siftar_album()["assets"] >= {tenv.ids[i] for i in (3, 5)}

    # The user takes one back out of the trash: Siftar leaves it out.
    tenv.asset(0)["isTrashed"] = False
    tenv.rules(False)
    _, again = tenv.rules(True, confirm_trash=True)
    assert again.report.counts().get("trashed", 0) == 0 and _trashed(tenv) == {1}

    _, dry = run_undo(tenv.conn, tenv.cfg, "main", tenv.client, job)
    assert dry.report["originals_restored"] == 2  # counted from the ledger
    _, und = run_undo(tenv.conn, tenv.cfg, "main", tenv.client, job, live=True)
    assert und.state is JobState.DONE and not _trashed(tenv)
    assert und.report["originals_restored"] == 1 and und.report["already_right"] >= 1


def test_trash_pauses_at_the_removal_cap(tenv):
    tenv.cfg = _with(tenv.cfg, tenv.rules_path, allow=True, destructive_cap=1)
    tenv.rules(False)
    job, res = tenv.rules(True, confirm_trash=True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.DESTRUCTIVE_CAP
    assert len(_trashed(tenv)) == 1
    _, res = tenv.rules(True, confirm_trash=True, job_id=job)
    assert res.state is JobState.DONE and _trashed(tenv) == {0, 1}


def test_web_page_needs_the_name_typed(tenv):
    conn, clock = tenv.conn, tenv.clock

    def work():
        return run_one(
            conn,
            tenv.cfg,
            client_factory=lambda c, name: _Shared(tenv.client),
            sleep=clock.sleep,
            clock=clock,
        )

    http = TestClient(create_app(tenv.cfg, admin_key=KEY))
    dry = http.post("/api/jobs", headers=AUTH, json={"kind": "rules", "instance": "main"})
    dry = dry.json()["job"]
    work()
    plan = http.get(f"/api/jobs/{dry}/plan", headers=AUTH).json()
    assert plan["job"]["trash"] and plan["can_write"]
    names = {c["name"] for c in plan["checks"]}
    assert {"trash_gate", "favorites_kept", "destructive_cap"} <= names
    url = f"/api/jobs/{dry}/write"
    assert http.post(url, headers=AUTH).json() == {"error": "confirm_target"}
    live = http.post(url, headers=AUTH, json={"confirm_target": "main"}).json()["job"]
    work()
    assert http.get(f"/api/jobs/{live}", headers=AUTH).json()["counts"]["trashed"] == 2

    off = _with(tenv.cfg, tenv.rules_path, allow=False)
    plan = TestClient(create_app(off, admin_key=KEY)).get(f"/api/jobs/{dry}/plan", headers=AUTH)
    assert plan.json()["can_write"] is False


class _Shared:
    """The test's client, handed to the worker without being closed by it."""

    def __init__(self, client) -> None:
        self.client = client

    def __enter__(self):
        return self.client

    def __exit__(self, *exc) -> None:
        return None
