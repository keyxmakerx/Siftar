"""Tagging: safety filter, planning, writing, dry runs, rails and undo.

Every test uses the in-memory Immich and made-up, safe-for-work labels.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from siftar import config as config_mod
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobState
from siftar.ledger import Action, entries
from siftar.models import store as ms
from siftar.rails import PauseReason
from siftar.tagging import safety, scores
from siftar.tagging.job import (
    GROUP_KEY,
    DryRunRequired,
    _groups,
    check_mapping,
    group_counts,
    run_tag_job,
)
from siftar.tagging.plan import ModelScores, plan_tags
from siftar.tagging.undo import CannotUndo, run_undo
from siftar.tagging.vocab import Mapping, load_mapping, pretty
from siftar.testing.mock_immich import CANARY, USER_TAG, MockImmich

ROOT = Path(__file__).parent.parent
MODEL = "example-tagger"

MAPPING = """
[families.Scene]
threshold = 0.4
max = 2
[families.Style]
threshold = 0.4
[[labels]]
model = "example-tagger"
label = "sky"
tag = "Scene/Sky"
[[labels]]
model = "example-tagger"
label = "beach"
tag = "Scene/Beach"
[[labels]]
model = "example-tagger"
label = "forest"
tag = "Scene/Forest"
[[labels]]
model = "example-tagger"
label = "dog"
tag = "Animal/Dog"
[[labels]]
model = "example-tagger"
label = "photo"
tag = "Style/Photo"
"""


# -- safety filter ------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    [
        "child",
        "Young_Woman",
        "little-girl",
        "teen",
        "lolicon",
        "school uniform kindergarten",
        "aged down",
        "babyfur",
        "Shotacon art",
    ],
)
def test_minor_labels_flagged(label):
    assert safety.indicates_minor(label)


@pytest.mark.parametrize(
    "label",
    ["sky", "beach", "golden_retriever", "kidney", "babylon", "minority", "sonata", "cubist art"],
)
def test_ordinary_labels_not_flagged(label):
    assert not safety.indicates_minor(label)


def test_flag_threshold_is_low_and_fixed():
    assert safety.SAFETY_MIN_SCORE <= 0.2
    assert safety.flagged({"sky": 0.9, "child": 0.2})
    assert not safety.flagged({"sky": 0.9, "child": 0.19})


def test_safety_filter_has_no_setting():
    # No config field, section or env var can name it.
    fields = str(Config.model_json_schema()).lower()
    assert "safety" not in fields and "minor" not in fields
    src = (ROOT / "src/siftar/tagging/safety.py").read_text()
    assert "environ" not in src and "config" not in src.replace("configure", "")
    assert config_mod  # imported to make sure no module-level switch exists


# -- planning -----------------------------------------------------------------


def _mapping() -> Mapping:
    import tomllib

    return Mapping.model_validate(tomllib.loads(MAPPING))


def _plan(sc: dict[str, float], **kw):
    m = kw.pop("mapping", None) or _mapping()
    return plan_tags(
        [ModelScores(MODEL, sc, kw.pop("cats", {}))],
        m,
        parent="Siftar",
        max_per_asset=kw.pop("max_per_asset", 25),
    )


def test_plan_thresholds_and_parent():
    p = _plan({"sky": 0.9, "dog": 0.3, "unmapped": 0.99})
    assert p.tags == {"Siftar/Scene/Sky"}  # dog below the default 0.35


def test_plan_family_limit_keeps_best():
    p = _plan({"sky": 0.5, "beach": 0.9, "forest": 0.7})
    assert p.tags == {"Siftar/Scene/Beach", "Siftar/Scene/Forest"}
    assert p.dropped_by_limit == 1


def test_plan_asset_limit():
    p = _plan({"sky": 0.9, "beach": 0.8, "dog": 0.95, "photo": 0.5}, max_per_asset=2)
    assert p.tags == {"Siftar/Animal/Dog", "Siftar/Scene/Sky"}
    assert p.dropped_by_limit == 2


def test_plan_disabled_family():
    import tomllib

    m = Mapping.model_validate(tomllib.loads(MAPPING + "\n[families.Animal]\nenabled = false\n"))
    assert _plan({"dog": 0.99}, mapping=m).tags == frozenset()


def test_plan_safety_skips_whole_asset():
    p = _plan({"sky": 0.99, "child": 0.25})
    assert p.safety_skip and p.tags == frozenset()


def test_plan_categories_and_blocked_paths():
    m = Mapping.model_validate(
        {"categories": [{"model": MODEL, "category": "food", "family": "Food"}]}
    )
    p = _plan(
        {"apple_pie": 0.9, "kids_meal": 0.1, "bad/label": 0.9},
        mapping=m,
        cats={"apple_pie": "food", "kids_meal": "food", "bad/label": "food"},
    )
    assert p.tags == {"Siftar/Food/Apple Pie"}
    # A tag path that itself names a minor is never written, even below safety's bar.
    m2 = Mapping.model_validate(
        {"labels": [{"model": MODEL, "label": "playground", "tag": "Scene/Kids Playground"}]}
    )
    p2 = _plan({"playground": 0.9}, mapping=m2)
    assert p2.tags == frozenset() and p2.blocked == 1


def test_pretty():
    assert pretty("golden_retriever") == "Golden Retriever"
    assert pretty("a/b") is None
    assert pretty("   ") is None


def test_mapping_rejects_bad_paths():
    with pytest.raises(ValueError):
        Mapping.model_validate({"labels": [{"model": MODEL, "label": "x", "tag": "NoFamily"}]})
    with pytest.raises(ValueError):
        Mapping.model_validate({"labels": [{"model": MODEL, "label": "x", "tag": "/Abs/Path"}]})
    with pytest.raises(ValueError):
        Mapping.model_validate({"surprise": 1})


def test_example_mapping_is_safe_for_work():
    m = load_mapping(ROOT / "config/mapping.example.toml")
    c = check_mapping(m)
    assert c["label_rules"] >= 5 and c["rules_never_applied_safety"] == 0
    for r in m.labels:
        assert not safety.indicates_minor(r.label)


# -- writing ------------------------------------------------------------------


class Env:
    def __init__(self, cfg: Config, conn, breaker, clock, tmp_path: Path, immich: MockImmich):
        self.cfg = cfg
        self.conn = conn
        self.clock = clock
        self.immich = immich
        self.mapping_path = tmp_path / "mapping.toml"
        self.mapping_path.write_text(MAPPING)
        self.client = make_client(
            cfg, cfg.instance("main"), breaker=breaker, transport=immich.transport
        )
        run_inventory(conn, cfg, "main", self.client, sleep=clock.sleep, clock=clock)
        with tx(conn):
            conn.execute(
                "INSERT INTO models(name, version, files, source, status, updated_at)"
                " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
                (MODEL, utcnow()),
            )
        self.ids = immich.asset_ids()

    def score(self, i: int, sc: dict[str, float]) -> None:
        with tx(self.conn):
            scores.put(self.conn, "main", self.ids[i], MODEL, "1.0.0", sc)

    def run(self, live: bool, **kw):
        return run_tag_job(
            self.conn,
            self.cfg,
            "main",
            self.client,
            live=live,
            mapping_path=self.mapping_path,
            sleep=self.clock.sleep,
            clock=self.clock,
            **kw,
        )

    def dry_then_live(self, **kw):
        _, dry = self.run(False)
        assert dry.state is JobState.DONE
        return self.run(True, **kw)

    def siftar_tags(self, i: int) -> set[str]:
        return {t for t in self.immich.tag_values(self.ids[i]) if t.startswith("Siftar/")}


def _cfg(cfg: Config, **rails) -> Config:
    raw = cfg.model_dump(mode="json")
    raw["rails"].update(rails)
    raw["siftar"]["batch_size"] = 4
    return Config.model_validate(raw)


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    immich = MockImmich(n_images=10)
    e = Env(_cfg(cfg), conn, breaker, clock, tmp_path, immich)
    for i in range(10):
        e.score(i, {"sky": 0.9, "beach": 0.8 if i % 2 else 0.1, "dog": 0.6 if i < 3 else 0.0})
    yield e
    e.client.close()


def test_dry_run_writes_nothing(env):
    _, res = env.run(False)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["assets_changed"] == 10
    assert c["tags_added"] == 10 + 5 + 3
    assert c["tags_created"] == 3
    assert env.immich.writes == 0
    assert env.immich.tag_id("Siftar/Scene/Sky") is None


def test_tags_are_counted_by_group_without_names(env):
    def groups(jid: int) -> list:
        row = env.conn.execute("SELECT params, counters FROM jobs WHERE id = ?", (jid,)).fetchone()
        assert "Scene" not in row["counters"] and "Animal" not in row["counters"]
        return group_counts(json.loads(row["params"]), json.loads(row["counters"]))

    want = [["Scene", 15], ["Animal", 3]]
    jid, _ = env.run(False)
    assert groups(jid) == want
    jid, res = env.run(True)
    assert groups(jid) == want
    keyed = {k: n for k, n in res.report.counts().items() if k.startswith(GROUP_KEY)}
    assert sorted(keyed.values()) == [3, 15] and sum(keyed.values()) == res.report["tags_added"]
    assert all(re.fullmatch(r"tags_added\.g\d+", k) for k in keyed)
    # Nothing left to add, so nothing is counted. An older run has no groups.
    jid, _ = env.run(True)
    assert groups(jid) == []
    assert group_counts({}, {"tags_added": 4}) == []


@pytest.mark.parametrize("updated", [False, True])
def test_a_paused_run_counts_all_its_groups_or_none(updated, cfg, conn, breaker, clock, tmp_path):
    """A run from a version that didn't count groups can go on after an update.
    Counts for the rest alone would look like the whole, so it gets none."""
    e = Env(_cfg(cfg, max_writes_per_run=6), conn, breaker, clock, tmp_path, MockImmich())
    for i in range(10):
        e.score(i, {"sky": 0.9})
    e.run(False)
    jid, res = e.run(True)
    assert res.state is JobState.PAUSED

    def saved() -> tuple[dict, dict]:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
        assert row["batch"] > 0
        return json.loads(row["params"]), json.loads(row["counters"])

    params, counts = saved()
    assert group_counts(params, counts) == [["Scene", 4]]
    if updated:
        del params["groups"]
        counts = {k: n for k, n in counts.items() if not k.startswith(GROUP_KEY)}
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET params = ?, counters = ? WHERE id = ?",
                (json.dumps(params), json.dumps(counts), jid),
            )
    _, res = e.run(True, job_id=jid)
    assert res.state is JobState.DONE and res.report["tags_added"] > 4
    assert group_counts(*saved()) == ([] if updated else [["Scene", res.report["tags_added"]]])


def test_a_group_new_in_the_mapping_goes_last(env):
    """So the numbers a paused run used already keep their names."""
    import tomllib

    def names() -> list[str]:
        row = env.conn.execute("SELECT params FROM jobs WHERE id = ?", (jid,)).fetchone()
        return json.loads(row["params"])["groups"]

    jid, _ = env.run(False)
    before = names()
    more = MAPPING + '[[labels]]\nmodel = "example-tagger"\nlabel = "boat"\ntag = "Aaa/Boat"\n'
    group = _groups(env.conn, jid, Mapping.model_validate(tomllib.loads(more)), "Siftar")
    assert names() == [*before, "Aaa"]
    assert group("Siftar/Aaa/Boat") == f"{GROUP_KEY}{len(before)}"
    assert group("Siftar/Scene/Sky") == f"{GROUP_KEY}{before.index('Scene')}"


def test_live_needs_a_dry_run(env):
    with pytest.raises(DryRunRequired):
        env.run(True)


def test_live_writes_and_keeps_user_tags(env):
    _, res = env.dry_then_live()
    assert res.state is JobState.DONE
    assert env.siftar_tags(1) == {"Siftar/Scene/Sky", "Siftar/Scene/Beach", "Siftar/Animal/Dog"}
    assert env.siftar_tags(9) == {"Siftar/Scene/Sky", "Siftar/Scene/Beach"}
    for aid in env.ids:
        assert USER_TAG["value"] in env.immich.tag_values(aid)
    assert res.report["tags_added"] == 18


def test_rerun_is_a_no_op(env):
    env.dry_then_live()
    w = env.immich.writes
    _, res = env.run(True)
    assert res.state is JobState.DONE
    assert env.immich.writes == w
    assert res.report["assets_unchanged"] == 10


def test_changed_scores_remove_only_siftar_tags(env):
    env.dry_then_live()
    env.score(1, {"sky": 0.9, "beach": 0.1, "dog": 0.0})
    env.run(False)
    _, res = env.run(True)
    assert res.state is JobState.DONE
    assert env.siftar_tags(1) == {"Siftar/Scene/Sky"}
    assert USER_TAG["value"] in env.immich.tag_values(env.ids[1])
    assert res.report["tags_removed"] == 2


def test_tag_user_already_had_is_not_claimed(env):
    # The user put the same tag on an asset by hand before Siftar ran.
    env.immich._upsert(["Siftar/Scene/Sky"])
    tid = env.immich.tag_id("Siftar/Scene/Sky")
    env.immich._tag_assets({"assetIds": [env.ids[0]], "tagIds": [tid]})
    _, res = env.dry_then_live()
    assert res.report["tags_already_present"] == 1
    # Siftar later drops the tag from its plan; the user's copy stays.
    env.score(0, {"sky": 0.0})
    env.run(False)
    env.run(True, force_shift=True)
    assert "Siftar/Scene/Sky" in env.immich.tag_values(env.ids[0])


def test_safety_skip_removes_siftar_tags(env):
    env.dry_then_live()
    env.score(2, {"sky": 0.9, "beach": 0.9, "dog": 0.9, "child": 0.3})
    env.run(False)
    _, res = env.run(True)
    assert res.report["assets_safety_skipped"] == 1
    assert env.siftar_tags(2) == set()
    assert USER_TAG["value"] in env.immich.tag_values(env.ids[2])


def _second_model(env, status: str = "active") -> None:
    """Another model for the same labels, so tags could still come from it."""
    with tx(env.conn):
        env.conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES ('second-tagger', '1.0.0', '[]', 'hf:x/y@0', ?, ?)",
            (status, utcnow()),
        )
        for aid in env.ids:
            scores.put(env.conn, "main", aid, "second-tagger", "1.0.0", {"sky": 0.9})
    env.mapping_path.write_text(
        MAPPING + '[[labels]]\nmodel = "second-tagger"\nlabel = "sky"\ntag = "Scene/Sky"\n'
    )


def _set_status(env, status: str) -> None:
    with tx(env.conn):
        env.conn.execute("UPDATE models SET status = ? WHERE name = ?", (status, MODEL))


@pytest.mark.parametrize("status", ["tested", "retired", "held"])
def test_a_switched_off_models_flags_still_stop_the_item(env, status):
    _second_model(env)
    env.score(2, {"sky": 0.9, "dog": 0.9, "child": 0.3})
    _set_status(env, status)
    _, res = env.dry_then_live()
    assert res.state is JobState.DONE
    assert res.report["assets_safety_skipped"] == 1
    assert env.siftar_tags(2) == set()
    # For safety only: its other scores make no tags (no Animal/Dog, no Beach).
    assert env.siftar_tags(1) == {"Siftar/Scene/Sky"}


def test_old_versions_flags_count_until_the_new_version_has_scored(env):
    _second_model(env)
    env.score(2, {"sky": 0.9, "child": 0.3})
    # Version 2 is switched on and hasn't scored anything yet.
    with tx(env.conn):
        env.conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, '2.0.0', '[]', 'hf:x/y@1', 'tested', ?)",
            (MODEL, utcnow()),
        )
    ms.activate(env.conn, MODEL, "2.0.0")
    _, res = env.dry_then_live()
    assert res.report["assets_safety_skipped"] == 1
    assert env.siftar_tags(2) == set() and env.siftar_tags(1) == {"Siftar/Scene/Sky"}
    # Once it has scored the item, its own answer counts.
    with tx(env.conn):
        scores.put(env.conn, "main", env.ids[2], MODEL, "2.0.0", {"sky": 0.9, "child": 0.0})
    assert not scores.safety_flagged(env.conn, "main", env.ids[2])


def test_flags_of_a_model_outside_the_mapping_count(env):
    _second_model(env)
    env.mapping_path.write_text(MAPPING)  # second-tagger is on, but not mapped
    with tx(env.conn):
        scores.put(env.conn, "main", env.ids[2], "second-tagger", "1.0.0", {"child": 0.3})
    _, res = env.dry_then_live()
    assert res.report["assets_safety_skipped"] == 1
    assert env.siftar_tags(2) == set()
    assert "Siftar/Scene/Sky" in env.siftar_tags(1)


def test_safety_flags_read_the_version_in_use_else_any(env):
    aid = env.ids[2]

    def flagged() -> bool:
        return scores.safety_flagged(env.conn, "main", aid)

    env.score(2, {"child": 0.9})
    assert flagged()
    # A newer score of another version doesn't outvote the version in use...
    with tx(env.conn):
        scores.put(env.conn, "main", aid, MODEL, "2.0.0", {"sky": 0.9, "child": 0.0})
    assert flagged()
    # ...nor does it let go of the item once the model is off.
    _set_status(env, "tested")
    assert flagged()
    # A version in use that hasn't seen the item doesn't either, until it has.
    with tx(env.conn):
        env.conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, '3.0.0', '[]', 'hf:x/y@1', 'active', ?)",
            (MODEL, utcnow()),
        )
    assert flagged()
    with tx(env.conn):
        scores.put(env.conn, "main", aid, MODEL, "3.0.0", {"sky": 0.9, "child": 0.0})
    assert not flagged()
    assert not scores.safety_flagged(env.conn, "main", "no-such-item")


def test_shift_check_pauses_before_writing(env):
    env.dry_then_live()
    for i in range(10):
        env.score(i, {"forest": 0.9})
    env.run(False)
    w = env.immich.writes
    _, res = env.run(True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.SHIFT
    assert env.immich.writes == w
    _, res = env.run(True, force_shift=True)
    assert res.state is JobState.DONE
    assert env.siftar_tags(0) == {"Siftar/Scene/Forest"}


def test_deleted_tag_is_created_again(env):
    env.dry_then_live()
    tid = env.immich.tag_id("Siftar/Animal/Dog")
    for a in env.immich.assets:
        a["tags"] = [t for t in a["tags"] if t["id"] != tid]
    del env.immich.tags[tid]
    env.score(5, {"sky": 0.9, "beach": 0.8, "dog": 0.9})
    env.run(False)
    _, res = env.run(True, force_shift=True)
    assert res.state is JobState.DONE
    assert "Siftar/Animal/Dog" in env.siftar_tags(5)


def test_write_failure_fails_one_asset_only(env):
    env.immich.tag_write_status[env.ids[3]] = 400
    _, res = env.dry_then_live()
    assert res.state is JobState.DONE
    assert res.report["assets_failed"] == 1
    assert env.siftar_tags(3) == set()
    assert env.siftar_tags(4) == {"Siftar/Scene/Sky"}
    # The ledger only holds what landed.
    adds = [e for e in entries(env.conn, 2) if e.action is Action.TAG_ADD]
    assert all(e.asset_id != env.ids[3] for e in adds)


def test_run_cap_pauses(cfg, conn, breaker, clock, tmp_path):
    e = Env(_cfg(cfg, max_writes_per_run=3), conn, breaker, clock, tmp_path, MockImmich())
    for i in range(10):
        e.score(i, {"sky": 0.9})
    _, dry = e.run(False)  # a dry run counts, it never pauses on the cap
    assert dry.state is JobState.DONE
    _, res = e.run(True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.RUN_CAP
    assert sum(1 for i in range(10) if e.siftar_tags(i)) == 3


def test_same_tag_stop_ignores_exempt_family(cfg, conn, breaker, clock, tmp_path):
    e = Env(
        _cfg(cfg, same_tag_min_assets=5, same_tag_ratio=0.8),
        conn,
        breaker,
        clock,
        tmp_path,
        MockImmich(),
    )
    for i in range(10):
        e.score(i, {"photo": 0.9})
    _, res = e.dry_then_live()
    assert res.state is JobState.DONE


def test_kill_switch(env, data_dir):
    (data_dir / "PAUSE").write_text("")
    _, res = env.run(False)
    assert res.reason is PauseReason.KILL_SWITCH


# -- undo ---------------------------------------------------------------------


def test_undo_dry_run_then_live(env):
    job, _ = env.dry_then_live()
    w = env.immich.writes
    _, dry = run_undo(
        env.conn, env.cfg, "main", env.client, job, sleep=env.clock.sleep, clock=env.clock
    )
    assert dry.report["tags_removed"] == 18 and env.immich.writes == w
    _, res = run_undo(
        env.conn,
        env.cfg,
        "main",
        env.client,
        job,
        live=True,
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    assert res.state is JobState.DONE and res.report["tags_removed"] == 18
    for i in range(10):
        assert env.siftar_tags(i) == set()
        assert USER_TAG["value"] in env.immich.tag_values(env.ids[i])
    # Undoing again finds nothing left to do.
    _, again = run_undo(
        env.conn,
        env.cfg,
        "main",
        env.client,
        job,
        live=True,
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    assert again.report["tags_removed"] == 0


def test_undo_restores_removed_tags(env):
    env.dry_then_live()
    env.score(1, {"sky": 0.9, "beach": 0.0, "dog": 0.0})
    env.run(False)
    job2, _ = env.run(True)
    assert env.siftar_tags(1) == {"Siftar/Scene/Sky"}
    _, res = run_undo(
        env.conn,
        env.cfg,
        "main",
        env.client,
        job2,
        live=True,
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    assert res.report["tags_added"] == 2
    assert env.siftar_tags(1) == {"Siftar/Scene/Sky", "Siftar/Scene/Beach", "Siftar/Animal/Dog"}


def test_undo_skips_changes_a_later_job_touched(env):
    job1, _ = env.dry_then_live()
    env.score(1, {"sky": 0.9, "beach": 0.0, "dog": 0.0})
    env.run(False)
    env.run(True)
    _, res = run_undo(
        env.conn,
        env.cfg,
        "main",
        env.client,
        job1,
        live=True,
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    assert res.report["undo_conflicts"] == 2
    assert env.siftar_tags(1) == set()


def test_undo_refuses_dry_runs_and_unknown_jobs(env):
    dry, _ = env.run(False)
    with pytest.raises(CannotUndo):
        run_undo(env.conn, env.cfg, "main", env.client, dry)
    with pytest.raises(CannotUndo):
        run_undo(env.conn, env.cfg, "main", env.client, 9999)


# -- privacy ------------------------------------------------------------------


def test_tagging_canary(env, logbuf, cfg):
    job, live = env.dry_then_live()
    env.score(0, {"sky": 0.9, "child": 0.5})
    env.immich.tag_write_status[env.ids[4]] = 500
    env.run(False)
    _, res2 = env.run(True, force_shift=True)
    env.immich.tag_write_status.clear()
    _, undo = run_undo(
        env.conn,
        env.cfg,
        "main",
        env.client,
        job,
        live=True,
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    env.conn.execute("PRAGMA wal_checkpoint(FULL)")
    blobs = [
        logbuf.getvalue(),
        live.report.to_json(),
        res2.report.to_json(),
        undo.report.to_json(),
        cfg.db_path.read_bytes(),
    ]
    for b in blobs:
        data = b.encode() if isinstance(b, str) else b
        assert CANARY.encode() not in data
    # Logs and reports never hold tag paths or labels either.
    for b in blobs[:4]:
        for word in ("Siftar/", "Scene", "sky", "child"):
            assert word not in b


# -- command line -------------------------------------------------------------


def test_cli_tag_flow(tmp_path, monkeypatch, logbuf, secrets_dir):
    import io
    import json
    from contextlib import redirect_stdout

    from siftar import cli
    from siftar.db import connect, migrate

    immich = MockImmich(n_images=4)
    real = cli.make_client
    monkeypatch.setattr(
        cli, "make_client", lambda cfg, inst: real(cfg, inst, transport=immich.transport)
    )
    mapping = tmp_path / "mapping.toml"
    mapping.write_text(MAPPING)
    data = tmp_path / "data"
    conf = tmp_path / "siftar.toml"
    conf.write_text(
        f'[siftar]\ndata_dir = "{data}"\nsecrets_dir = "{secrets_dir}"\n'
        f'[tagging]\nmapping = "{mapping}"\n'
        '[[instances]]\nname = "main"\nurl = "http://immich-server:2283"\nkey_file = "main.key"\n'
    )

    def run(*argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--config", str(conf), *argv])
        text = out.getvalue()
        return code, json.loads(text) if text else None

    assert run("tag", "check-mapping")[1]["label_rules"] == 5
    assert run("inventory", "--instance", "main")[0] == 0
    conn = connect(data / "siftar.db")
    migrate(conn)
    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
            (MODEL, utcnow()),
        )
        for aid in immich.asset_ids():
            scores.put(conn, "main", aid, MODEL, "1.0.0", {"sky": 0.9})
    conn.close()

    assert run("tag", "apply", "--instance", "main") == (2, {"error": "dry_run_required"})
    code, out = run("tag", "plan", "--instance", "main")
    assert code == 0 and out["counts"]["tags_added"] == 4 and immich.writes == 0
    code, out = run("tag", "apply", "--instance", "main")
    assert code == 0 and out["counts"]["tags_added"] == 4
    code, out = run("tag", "undo", str(out["job"]), "--instance", "main", "--live")
    assert code == 0 and out["counts"]["tags_removed"] == 4
    assert CANARY not in logbuf.getvalue()
