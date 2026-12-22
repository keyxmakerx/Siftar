"""Rules: Siftar albums, archive, favourite and rating, with dry runs and undo."""

from __future__ import annotations

import pytest
from test_tagging import Env, _cfg

from siftar.config import Config
from siftar.jobs import JobState
from siftar.rails import PauseReason
from siftar.rules.job import DryRunRequired, check_rules, run_rules_job
from siftar.rules.model import Rules, load_rules
from siftar.testing.mock_immich import CANARY, USER_ALBUM_ID, MockImmich
from siftar.undo import run_undo

RULES = """
[[rules]]
title = "Beach album"
when = { all = ["Scene/Beach"] }
then = { album = "Beach" }

[[rules]]
title = "Dogs away"
when = { any = ["Animal/Dog"] }
then = { archive = true, rating = 4 }

[[rules]]
title = "Beach, no dog"
when = { all = ["Scene/Beach"], none = ["Animal/Dog"] }
then = { favorite = true }
"""


class REnv(Env):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.rules_path = self.mapping_path.parent / "rules.toml"
        self.rules_path.write_text(RULES)

    def rules(self, live: bool, **kw):
        return run_rules_job(
            self.conn,
            self.cfg,
            "main",
            self.client,
            live=live,
            rules_path=self.rules_path,
            sleep=self.clock.sleep,
            clock=self.clock,
            **kw,
        )

    def rules_dry_then_live(self, **kw):
        _, dry = self.rules(False)
        assert dry.state is JobState.DONE
        return self.rules(True, **kw)

    def asset(self, i: int) -> dict:
        return self.immich._by_id[self.ids[i]]

    def siftar_album(self) -> dict | None:
        for a in self.immich.albums.values():
            if a["albumName"] == "Siftar: Beach":
                return a
        return None


@pytest.fixture
def renv(cfg, conn, breaker, clock, tmp_path):
    e = REnv(_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=10))
    for i in range(10):
        e.score(i, {"sky": 0.9, "beach": 0.8 if i % 2 else 0.1, "dog": 0.6 if i < 3 else 0.0})
    e.dry_then_live()  # Siftar tags: Sky on all, Beach on odd, Dog on 0-2
    yield e
    e.client.close()


def test_rules_file_checks(tmp_path):
    p = tmp_path / "r.toml"
    p.write_text(RULES)
    assert check_rules(load_rules(p)) == {
        "rules": 3,
        "albums": 1,
        "archive_rules": 1,
        "favorite_rules": 1,
        "rating_rules": 1,
        "rules_off": 0,
        "trash_rules": 0,
        "stack_rules": 0,
        "people_rules": 0,
        "place_rules": 0,
        "camera_rules": 0,
        "date_rules": 0,
        "no_album_rules": 0,
        "album_renames": 0,
        "album_merges": 0,
        "album_adopts": 0,
        "album_rules_off": 0,
        "duplicates_stack": 0,
        "duplicates_album": 0,
    }
    with pytest.raises(ValueError):
        Rules.model_validate({"rules": [{"title": "x", "when": {"all": ["A/B"]}, "then": {}}]})
    with pytest.raises(ValueError):
        Rules.model_validate({"rules": [{"title": "x", "when": {}, "then": {"favorite": True}}]})


def test_dry_run_writes_nothing(renv):
    w = renv.immich.writes
    _, res = renv.rules(False)
    assert res.state is JobState.DONE and renv.immich.writes == w
    c = res.report.counts()
    assert c["album_adds"] == 5 and c["fields_set"] == 3 * 2 + 4  # 3 dogs x2, 4 beach-no-dog


def test_live_needs_a_dry_run(renv):
    with pytest.raises(DryRunRequired):
        renv.rules(True)


def test_live_applies_rules(renv):
    _, res = renv.rules_dry_then_live()
    assert res.state is JobState.DONE
    alb = renv.siftar_album()
    assert alb is not None and alb["assets"] == {renv.ids[i] for i in (1, 3, 5, 7, 9)}
    for i in range(3):
        assert renv.asset(i)["visibility"] == "archive"
        assert renv.asset(i)["exifInfo"]["rating"] == 4
    assert renv.asset(1)["isFavorite"] is False  # beach but also dog
    assert all(renv.asset(i)["isFavorite"] for i in (3, 5, 7, 9))
    assert renv.immich.albums[USER_ALBUM_ID]["assets"] == set(renv.ids)


def test_rerun_is_a_no_op(renv):
    renv.rules_dry_then_live()
    w = renv.immich.writes
    _, res = renv.rules(True)
    assert renv.immich.writes == w and res.report["assets_unchanged"] == 10


def test_dropping_a_rule_restores_the_original(renv):
    renv.rules_dry_then_live()
    renv.rules_path.write_text(RULES.split('[[rules]]\ntitle = "Dogs away"')[0])
    renv.asset(0)["visibility"] = "timeline"  # the user un-archives one by hand
    _, _ = renv.rules(False)
    _, res = renv.rules(True)
    assert res.report["fields_user_changed"] == 1
    for i in (1, 2):
        assert renv.asset(i)["visibility"] == "timeline"
        assert renv.asset(i)["exifInfo"]["rating"] is None
    assert renv.asset(0)["exifInfo"]["rating"] is None
    assert renv.asset(0)["visibility"] == "timeline"


def test_undo_puts_everything_back(renv):
    job, _ = renv.rules_dry_then_live()
    _, res = run_undo(
        renv.conn,
        renv.cfg,
        "main",
        renv.client,
        job,
        live=True,
        sleep=renv.clock.sleep,
        clock=renv.clock,
    )
    assert res.state is JobState.DONE
    assert renv.siftar_album()["assets"] == set()
    for i in range(10):
        a = renv.asset(i)
        assert a["visibility"] == "timeline" and a["isFavorite"] is False
        assert a["exifInfo"]["rating"] is None
    assert renv.immich.albums[USER_ALBUM_ID]["assets"] == set(renv.ids)
    # Nothing is held any more, so a new run starts from scratch.
    assert renv.conn.execute("SELECT COUNT(*) FROM holds").fetchone()[0] == 0


def test_undo_leaves_user_changes(renv):
    job, _ = renv.rules_dry_then_live()
    renv.asset(3)["isFavorite"] = False  # the user un-favourites one
    renv.asset(3)["isFavorite"] = True  # and then favourites it again: same as Siftar set
    renv.asset(5)["isFavorite"] = False
    _, res = run_undo(
        renv.conn,
        renv.cfg,
        "main",
        renv.client,
        job,
        live=True,
        sleep=renv.clock.sleep,
        clock=renv.clock,
    )
    assert res.report["undo_conflicts"] == 1
    assert renv.asset(5)["isFavorite"] is False and renv.asset(3)["isFavorite"] is False


def test_large_change_needs_confirmation(cfg, conn, breaker, clock, tmp_path):
    e = REnv(
        _cfg(cfg, same_tag_min_assets=1000), conn, breaker, clock, tmp_path, MockImmich(n_images=30)
    )
    for i in range(30):
        e.score(i, {"beach": 0.9})
    e.dry_then_live()
    _, res = e.rules_dry_then_live()
    assert res.state is JobState.PAUSED and res.reason is PauseReason.CONFIRM_LARGE
    assert e.siftar_album() is None
    _, res = e.rules(True, confirm_large=True)
    assert res.state is JobState.DONE and len(e.siftar_album()["assets"]) == 30


def test_rules_canary(renv, logbuf, cfg):
    job, res = renv.rules_dry_then_live()
    _, undo = run_undo(
        renv.conn,
        renv.cfg,
        "main",
        renv.client,
        job,
        live=True,
        sleep=renv.clock.sleep,
        clock=renv.clock,
    )
    renv.conn.execute("PRAGMA wal_checkpoint(FULL)")
    for blob in (
        logbuf.getvalue(),
        res.report.to_json(),
        undo.report.to_json(),
        cfg.db_path.read_bytes(),
    ):
        data = blob.encode() if isinstance(blob, str) else blob
        assert CANARY.encode() not in data
    for blob in (logbuf.getvalue(), res.report.to_json()):
        assert "Beach" not in blob


def test_config_has_rules_section():
    assert str(Config().rules.file).endswith("rules.toml")


def test_example_rules_and_cli_check(tmp_path, logbuf):
    import io
    import json
    from contextlib import redirect_stdout
    from pathlib import Path

    from siftar import cli

    ex = Path(__file__).parent.parent / "config/rules.example.toml"
    out = io.StringIO()
    with redirect_stdout(out):
        code = cli.main(["rules", "check", "--file", str(ex)])
    assert code == 0 and json.loads(out.getvalue())["rules"] == 3
