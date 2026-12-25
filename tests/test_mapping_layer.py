"""Merged tags, cutoffs and agreement saved from the web page."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_rules import REnv
from test_tagging import MAPPING, MODEL, Env, _cfg

from siftar.api.app import create_app
from siftar.config import Config
from siftar.jobs import JobState
from siftar.rails import PauseReason
from siftar.rules import merged
from siftar.rules.model import Rules
from siftar.tagging import layer as L
from siftar.tagging import runaway
from siftar.tagging.job import DryRunRequired, tag_rules_version
from siftar.tagging.plan import Frames, ModelScores, plan_tags
from siftar.tagging.undo import run_undo
from siftar.tagging.vocab import Mapping
from siftar.testing.mock_immich import USER_TAG, MockImmich

KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}

FOREST_INTO_BEACH = {"op": "merge", "tags": ["Scene/Forest"], "into": "Scene/Beach"}
BEACH_INTO_SKY = {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Sky"}


def _with_files(cfg: Config, tmp_path, *, allow_trash: bool = False) -> Config:
    raw = cfg.model_dump(mode="json")
    raw["tagging"] = {"mapping": str(tmp_path / "mapping.toml")}
    raw["rules"] = {"file": str(tmp_path / "rules.toml"), "allow_trash": allow_trash}
    return Config.model_validate(raw)


@pytest.fixture
def lcfg(cfg, tmp_path):
    (tmp_path / "mapping.toml").write_text(MAPPING)
    return _with_files(cfg, tmp_path)


@pytest.fixture
def lenv(cfg, conn, breaker, clock, tmp_path):
    e = REnv(_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=10))
    e.cfg = _with_files(e.cfg, tmp_path, allow_trash=True)
    for i in range(10):
        e.score(i, {"sky": 0.9, "beach": 0.8 if i % 2 else 0.1, "dog": 0.6 if i < 3 else 0.0})
    e.dry_then_live()  # Sky on all, Beach on odd, Dog on 0-2
    yield e
    e.client.close()


def _save(conn, cfg, *changes) -> int:
    return L.save(conn, cfg, {"base": L.version(L.load(conn)), "changes": list(changes)})


def _plan(layer, *outs, mapping=None):
    return plan_tags(list(outs), mapping or _two(), parent="Siftar", max_per_asset=25, layer=layer)


def _two(**extra) -> Mapping:
    return Mapping.model_validate(
        {
            "labels": [
                {"model": "one", "label": "dog", "tag": "Animal/Dog", "threshold": 0.5},
                {"model": "two", "label": "canine", "tag": "Creature/Canine"},
            ],
            "families": {"Creature": {"threshold": 0.7}},
            **extra,
        }
    )


# -- planning -----------------------------------------------------------------


def test_merge_keeps_each_labels_own_threshold():
    lay = L.Layer(merges={"Creature/Canine": "Animal/Dog"})
    assert _plan(lay, ModelScores("two", {"canine": 0.71})).tags == {"Siftar/Animal/Dog"}
    # Animal's default is lower, but the label still answers to its own family.
    assert _plan(lay, ModelScores("two", {"canine": 0.6})).tags == frozenset()


def test_merge_into_a_family_that_is_off_writes_nothing():
    lay = L.Layer(merges={"Creature/Canine": "Animal/Dog"})
    m = _two(families={"Animal": {"enabled": False}})
    assert _plan(lay, ModelScores("two", {"canine": 0.9}), mapping=m).tags == frozenset()


def test_agreement_counts_models_across_merged_tags():
    lay = L.Layer({"Creature/Canine": "Animal/Dog"}, {}, {"Animal/Dog": 2})
    one, two = ModelScores("one", {"dog": 0.9}), ModelScores("two", {"canine": 0.9})
    assert _plan(lay, one).short_of_agreement == 1
    assert _plan(lay, one, two).tags == {"Siftar/Animal/Dog"}
    assert L.unreachable_agreement(_two(), lay) == 0
    assert L.unreachable_agreement(_two(), L.Layer({}, {}, {"Animal/Dog": 2})) == 1


def test_cutoff_wins_for_label_and_category_rules():
    m = Mapping.model_validate(
        {
            "labels": [{"model": "one", "label": "dog", "tag": "Animal/Dog", "threshold": 0.5}],
            "categories": [{"model": "one", "category": "food", "family": "Food"}],
        }
    )
    out = ModelScores("one", {"dog": 0.6, "apple_pie": 0.6}, {"apple_pie": "food"})
    assert len(_plan(L.EMPTY, out, mapping=m).tags) == 2
    lay = L.Layer(cutoffs={("one", "dog"): 0.7, ("one", "apple_pie"): 0.7})
    assert _plan(lay, out, mapping=m).tags == frozenset()


def test_category_tags_merge_and_shares_follow():
    m = Mapping.model_validate(
        {"categories": [{"model": "one", "category": "food", "family": "Food"}]}
    )
    lay = L.Layer(merges={"Food/Apple Pie": "Food/Pie"})
    fr = Frames(4, {"apple_pie": (0.9, 0.8)})
    out = ModelScores("one", {"apple_pie": 0.9}, {"apple_pie": "food"}, frames=fr)
    p = _plan(lay, out, mapping=m)
    assert p.tags == {"Siftar/Food/Pie"} and p.shares == {"Siftar/Food/Pie": 0.5}


def test_safety_comes_before_the_layer():
    lay = L.Layer({"Creature/Canine": "Animal/Dog"}, {("one", "child"): 1.0}, {})
    p = _plan(lay, ModelScores("one", {"dog": 0.9, "child": 0.2}))
    assert p.safety_skip and not p.tags
    # Even a layer written around the checks can't put a refused name on an item.
    bad = L.Layer(merges={"Animal/Dog": "Animal/Child"})
    p = _plan(bad, ModelScores("one", {"dog": 0.9}))
    assert p.blocked == 1 and not p.tags


# -- saving -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"op": "merge", "tags": ["Scene/Sky"], "into": "Scene/Sky"}, "same_tag"),
        ({"op": "merge", "tags": ["Scene/Sky"], "into": "Nowhere/Sky"}, "tag_group_unknown"),
        ({"op": "merge", "tags": ["Scene/Sky"], "into": "Scene/Kids"}, "name_refused"),
        ({"op": "merge", "tags": ["Scene/Teen"], "into": "Scene/Sky"}, "name_refused"),
        ({"op": "split", "tag": "Scene/Sky"}, "not_merged"),
        ({"op": "cutoff", "model": MODEL, "label": "child", "at": 0.9}, "name_refused"),
        ({"op": "cutoff", "model": MODEL, "label": "sky", "at": 0.01}, "cutoff_range"),
        ({"op": "cutoff", "model": "learned-1", "label": "match", "at": 0.5}, "learned_model"),
        ({"op": "agree", "tag": "Scene/Sky", "models": 0}, "agreement_range"),
        ({"op": "agree", "tag": "Scene/Toddler", "models": 2}, "name_refused"),
    ],
)
def test_bad_changes_refused_with_codes(lcfg, conn, change, code):
    res = L.check(conn, lcfg, {"changes": [change]})
    assert not res["ok"] and res["problems"] == [{"change": 0, "code": code}]
    assert code in L.CODES
    with pytest.raises(L.LayerRefused):
        _save(conn, lcfg, change)
    assert L.load(conn) == L.EMPTY and L.saves(conn) == []


def test_merges_stay_flat_and_never_loop(lcfg, conn):
    _save(conn, lcfg, FOREST_INTO_BEACH)
    _save(conn, lcfg, BEACH_INTO_SKY)
    assert L.load(conn).merges == {"Scene/Forest": "Scene/Sky", "Scene/Beach": "Scene/Sky"}
    back = {"op": "merge", "tags": ["Scene/Sky"], "into": "Scene/Beach"}
    assert L.check(conn, lcfg, {"changes": [back]})["problems"][0]["code"] == "already_merged"


def test_split_one_part_or_all(lcfg, conn):
    _save(conn, lcfg, {"op": "merge", "tags": ["Scene/Forest", "Scene/Beach"], "into": "Scene/Sky"})
    _save(conn, lcfg, {"op": "split", "tag": "Scene/Forest"})
    assert L.load(conn).merges == {"Scene/Beach": "Scene/Sky"}
    _save(conn, lcfg, {"op": "split", "tag": "Scene/Sky"})
    assert L.version(L.load(conn)) is None


def test_check_writes_nothing(lcfg, conn):
    res = L.check(conn, lcfg, {"changes": [FOREST_INTO_BEACH]})
    assert res["ok"] and res["summary"]["merged"] == 1
    assert L.load(conn) == L.EMPTY and L.saves(conn) == []


def test_save_refuses_a_stale_page(lcfg, conn):
    _save(conn, lcfg, FOREST_INTO_BEACH)
    with pytest.raises(L.LayerRefused) as e:
        L.save(conn, lcfg, {"base": None, "changes": [BEACH_INTO_SKY]})
    assert e.value.code == "mapping_changed"


def test_undo_restores_exactly_and_only_the_latest(lcfg, conn):
    first = _save(
        conn,
        lcfg,
        FOREST_INTO_BEACH,
        {"op": "cutoff", "model": MODEL, "label": "sky", "at": 0.7},
        {"op": "agree", "tag": "Scene/Beach", "models": 2},
    )
    before = L.load(conn)
    second = _save(conn, lcfg, BEACH_INTO_SKY)
    with pytest.raises(L.LayerRefused):
        L.undo(conn, first)
    undone = L.undo(conn, second)
    assert L.load(conn) == before
    with pytest.raises(L.LayerRefused):
        L.undo(conn, second)
    L.undo(conn, first)  # the state it left is back, so it can go too
    assert L.load(conn) == L.EMPTY
    assert undone != second
    with pytest.raises(KeyError):
        L.undo(conn, 999)


def test_logs_and_audit_hold_no_names(lcfg, conn, logbuf):
    sid = _save(conn, lcfg, FOREST_INTO_BEACH)
    L.undo(conn, sid)
    text = logbuf.getvalue()
    assert "mapping.layer.saved" in text and "Forest" not in text and "Beach" not in text
    rows = [tuple(r) for r in conn.execute("SELECT action, job_id FROM audit")]
    assert ("mapping.save", None) in rows and ("mapping.undo", None) in rows


# -- tag runs -----------------------------------------------------------------


def test_merge_needs_a_new_dry_run_then_moves_the_tags(lenv):
    old = tag_rules_version(lenv.conn, lenv.mapping_path, "main")
    _save(lenv.conn, lenv.cfg, {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Forest"})
    assert tag_rules_version(lenv.conn, lenv.mapping_path, "main") != old
    with pytest.raises(DryRunRequired):
        lenv.run(True)
    w = lenv.immich.writes
    _, dry = lenv.run(False)
    assert dry.report["tags_moved_by_merge"] == 5 and lenv.immich.writes == w
    job, res = lenv.run(True)
    assert res.state is JobState.DONE
    assert lenv.siftar_tags(9) == {"Siftar/Scene/Sky", "Siftar/Scene/Forest"}
    assert USER_TAG["value"] in lenv.immich.tag_values(lenv.ids[9])
    # Undo of the run puts the old tag back.
    run_undo(lenv.conn, lenv.cfg, "main", lenv.client, job, live=True, sleep=lenv.clock.sleep)
    assert lenv.siftar_tags(9) == {"Siftar/Scene/Sky", "Siftar/Scene/Beach"}


def test_a_merge_alone_is_not_a_shift(lenv):
    # Every tag on every item gets a new name: 100% of them, and no pause.
    _save(
        lenv.conn,
        lenv.cfg,
        {"op": "merge", "tags": ["Scene/Sky"], "into": "Scene/Air"},
        {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Coast"},
        {"op": "merge", "tags": ["Animal/Dog"], "into": "Animal/Canine"},
    )
    _, res = lenv.dry_then_live()
    assert res.state is JobState.DONE
    assert lenv.siftar_tags(1) == {
        "Siftar/Scene/Air",
        "Siftar/Scene/Coast",
        "Siftar/Animal/Canine",
    }


def test_a_real_shift_still_pauses_with_merges(lenv):
    _save(lenv.conn, lenv.cfg, {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Coast"})
    for i in range(10):
        lenv.score(i, {"forest": 0.9})
    _, res = lenv.dry_then_live()
    assert res.state is JobState.PAUSED and res.reason is PauseReason.SHIFT


def test_split_puts_the_tags_back(lenv):
    _save(lenv.conn, lenv.cfg, {"op": "merge", "tags": ["Animal/Dog"], "into": "Animal/Canine"})
    lenv.dry_then_live()
    assert "Siftar/Animal/Canine" in lenv.siftar_tags(0)
    _save(lenv.conn, lenv.cfg, {"op": "split", "tag": "Animal/Canine"})
    _, res = lenv.dry_then_live(force_shift=True)
    assert res.state is JobState.DONE
    assert lenv.siftar_tags(0) == {"Siftar/Scene/Sky", "Siftar/Animal/Dog"}


def test_same_tag_stop_counts_taught_tags_merged_into_an_exempt_family(
    cfg, conn, breaker, clock, tmp_path
):
    e = Env(
        _cfg(cfg, same_tag_min_assets=5, same_tag_ratio=0.8),
        conn,
        breaker,
        clock,
        tmp_path,
        MockImmich(),
    )
    e.cfg = _with_files(e.cfg, tmp_path)
    for i in range(10):
        e.score(i, {"photo": 0.9})
    assert e.run(False)[1].state is JobState.DONE  # Style is exempt
    _save(conn, e.cfg, {"op": "merge", "tags": ["Custom/Kites"], "into": "Style/Photo"})
    jid, res = e.run(False)
    assert res.state is JobState.DONE
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
    assert runaway.state(conn, row) == "ask"


# -- rules --------------------------------------------------------------------


def test_rules_match_the_same_before_and_after_the_tag_run(lenv):
    _save(lenv.conn, lenv.cfg, {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Coast"})
    before = lenv.rules(False)[1].report.counts()
    assert before["album_adds"] == 5  # "Beach album" still names Scene/Beach
    lenv.dry_then_live()
    assert lenv.rules(False)[1].report.counts() == before


def test_merging_needs_a_new_rules_dry_run(lenv):
    from siftar.rules.job import DryRunRequired as RulesDryRunRequired

    lenv.rules(False)
    _save(lenv.conn, lenv.cfg, {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Coast"})
    with pytest.raises(RulesDryRunRequired):
        lenv.rules(True)
    # A cutoff doesn't change what a rule matches, so it needs none.
    lenv.rules(False)
    _save(lenv.conn, lenv.cfg, {"op": "cutoff", "model": MODEL, "label": "sky", "at": 0.7})
    assert lenv.rules(True)[1].state is JobState.DONE


TRASH = """
[[rules]]
title = "Dogs out"
when = { any = ["Animal/Dog"] }
then = { trash = true }
"""


def _trashed(e) -> int:
    return sum(1 for i in range(10) if e.asset(i).get("isTrashed"))


def test_trash_rule_on_a_merged_tag_waits_for_the_operator(lenv):
    lenv.rules_path.write_text(TRASH)
    merge = {"op": "merge", "tags": ["Scene/Beach"], "into": "Animal/Dog"}
    s = L.check(lenv.conn, lenv.cfg, {"changes": [merge]})["summary"]
    assert s["rules"] == 1 and s["trash_rules"] == 1
    _save(lenv.conn, lenv.cfg, merge)
    _, dry = lenv.rules(False)
    assert dry.report["trash_rules_waiting_for_ok"] == 1
    _, res = lenv.rules(True, confirm_trash=True, confirm_large=True)
    assert res.state is JobState.DONE and _trashed(lenv) == 0

    http = TestClient(create_app(lenv.cfg, admin_key=KEY))
    waiting = http.get("/api/mapping", headers=AUTH).json()["trash_rules_waiting"]
    assert [w["rule"] for w in waiting] == [0]
    wrong = {"rule": 0, "fingerprint": "0" * 64}
    assert http.post("/api/mapping/trash-ok", json=wrong, headers=AUTH).status_code == 409
    assert http.post("/api/mapping/trash-ok", json=waiting[0], headers=AUTH).status_code == 200
    http.close()
    _, res = lenv.rules(True, confirm_trash=True, confirm_large=True)
    assert res.state is JobState.DONE and _trashed(lenv) > 0

    # Another tag merged in: it waits again.
    _save(lenv.conn, lenv.cfg, {"op": "merge", "tags": ["Scene/Sky"], "into": "Animal/Dog"})
    rules = Rules.model_validate(
        {"rules": [{"title": "Dogs out", "when": {"any": ["Animal/Dog"]}, "then": {"trash": True}}]}
    )
    assert list(merged.held(lenv.conn, rules, L.load(lenv.conn))) == [0]


BEACH_INTO_DOG = {"op": "merge", "tags": ["Scene/Beach"], "into": "Animal/Dog"}


def _stale_env(e, how: str) -> None:
    """Merge Beach into Dog, write it, then take the merge apart again."""
    e.rules_path.write_text(TRASH)
    sid = _save(e.conn, e.cfg, BEACH_INTO_DOG)
    assert e.dry_then_live()[1].state is JobState.DONE
    assert e.siftar_tags(9) == {"Siftar/Scene/Sky", "Siftar/Animal/Dog"}
    if how == "undo":
        L.undo(e.conn, sid)
    else:
        _save(e.conn, e.cfg, {"op": "split", "tag": "Scene/Beach"})


def _rules_live(e):
    _, dry = e.rules(False)
    _, res = e.rules(True, confirm_trash=True, confirm_large=True)
    assert res.state is JobState.DONE
    return dry


@pytest.mark.parametrize("how", ["split", "undo"])
def test_trash_waits_for_a_tag_run_after_a_split_or_undo(lenv, how):
    _stale_env(lenv, how)
    dry = _rules_live(lenv)
    assert dry.report["trash_rules_waiting_for_tag_run"] == 1
    assert "trash_rules_waiting_for_ok" not in dry.report.counts()
    assert _trashed(lenv) == 0

    http = TestClient(create_app(lenv.cfg, admin_key=KEY))
    got = http.get("/api/mapping", headers=AUTH).json()
    http.close()
    assert got["trash_rules_waiting"] == []  # nothing to confirm: no OK lifts it
    assert got["trash_rules_waiting_for_tag_run"] == [{"rule": 0, "instance": "main"}]

    lenv.run(False)
    assert lenv.run(True, force_shift=True)[1].state is JobState.DONE
    dry = _rules_live(lenv)
    assert "trash_rules_waiting_for_tag_run" not in dry.report.counts()
    assert _trashed(lenv) == 3  # the dogs, and only them


def test_a_batch_a_paused_run_or_a_failure_does_not_end_the_wait(lenv):
    from siftar.tagging.job import Scope

    _stale_env(lenv, "split")
    lenv.run(False)
    batch = Scope(ids=list(lenv.ids))
    assert lenv.run(True, force_shift=True, scope=batch)[1].state is JobState.DONE
    assert _rules_live(lenv).report["trash_rules_waiting_for_tag_run"] == 1

    # Back to the wrong tags, then a run that can't write one item.
    _save(lenv.conn, lenv.cfg, BEACH_INTO_DOG)
    lenv.run(False)
    lenv.run(True, force_shift=True)
    _save(lenv.conn, lenv.cfg, {"op": "split", "tag": "Scene/Beach"})
    lenv.run(False)
    assert lenv.run(True)[1].reason is PauseReason.SHIFT
    assert _rules_live(lenv).report["trash_rules_waiting_for_tag_run"] == 1
    lenv.immich.tag_write_status[lenv.ids[9]] = 400
    assert lenv.run(True, force_shift=True)[1].report["assets_failed"] == 1
    assert _rules_live(lenv).report["trash_rules_waiting_for_tag_run"] == 1
    assert _trashed(lenv) == 0


def test_an_item_the_tag_run_skips_keeps_the_wait(lenv):
    _stale_env(lenv, "split")
    with lenv.conn:
        lenv.conn.execute("DELETE FROM scores WHERE asset_id = ?", (lenv.ids[9],))
    lenv.run(False)
    assert lenv.run(True, force_shift=True)[1].state is JobState.DONE
    assert "Siftar/Animal/Dog" in lenv.siftar_tags(9)
    assert _rules_live(lenv).report["trash_rules_waiting_for_tag_run"] == 1
    assert _trashed(lenv) == 0


def test_undoing_the_tag_run_that_put_things_right_waits_again(lenv):
    _stale_env(lenv, "split")
    lenv.run(False)
    job, _ = lenv.run(True, force_shift=True)
    run_undo(lenv.conn, lenv.cfg, "main", lenv.client, job, live=True, sleep=lenv.clock.sleep)
    assert "Siftar/Animal/Dog" in lenv.siftar_tags(9)
    assert _rules_live(lenv).report["trash_rules_waiting_for_tag_run"] == 1
    assert _trashed(lenv) == 0


def test_a_rule_on_other_tags_does_not_wait(lenv):
    _stale_env(lenv, "split")
    lenv.rules_path.write_text(TRASH.replace("Animal/Dog", "Scene/Sky"))
    assert "trash_rules_waiting_for_tag_run" not in lenv.rules(False)[1].report.counts()


def test_a_save_after_the_worker_checked_pauses_the_job(lenv):
    lenv.run(False)
    job, _ = lenv.run(True)
    with lenv.conn:
        lenv.conn.execute("UPDATE jobs SET state = 'queued', batch = 0 WHERE id = ?", (job,))
    _save(lenv.conn, lenv.cfg, BEACH_INTO_DOG)
    w = lenv.immich.writes
    _, res = lenv.run(True, job_id=job)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.RULES_CHANGED
    assert lenv.immich.writes == w


# -- API ----------------------------------------------------------------------


def test_api_check_save_and_undo(lcfg, conn):
    http = TestClient(create_app(lcfg, admin_key=KEY))
    assert http.get("/api/mapping").status_code == 401
    empty = http.get("/api/mapping", headers=AUTH).json()
    assert empty["version"] is None and empty["merges"] == []
    body = {"base": None, "changes": [FOREST_INTO_BEACH]}
    assert http.post("/api/mapping/check", json=body, headers=AUTH).json()["ok"]
    r = http.post("/api/mapping", json=body, headers=AUTH)
    assert r.status_code == 201
    got = http.get("/api/mapping", headers=AUTH).json()
    assert got["merges"] == [{"tag": "Scene/Forest", "into": "Scene/Beach"}]
    assert got["version"] == r.json()["version"] and got["saves"][0]["can_undo"]
    assert http.post("/api/mapping", json=body, headers=AUTH).status_code == 409
    bad = {"base": got["version"], "changes": [{"op": "split", "tag": "Scene/Sky"}]}
    r2 = http.post("/api/mapping", json=bad, headers=AUTH)
    assert r2.status_code == 422 and "Sky" not in r2.text
    odd = {"changes": [{"op": "x"}]}
    assert http.post("/api/mapping", json=odd, headers=AUTH).status_code == 422
    u = http.post(f"/api/mapping/saves/{r.json()['save']}/undo", headers=AUTH)
    assert u.status_code == 200
    assert http.get("/api/mapping", headers=AUTH).json()["merges"] == []
    http.close()
