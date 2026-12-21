"""The Tag map page's data: the index of labels, the item counts, the API."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_mapping_layer import AUTH, KEY, _save, _with_files
from test_tagging import MODEL, Env, _cfg

from siftar import worker
from siftar.api.app import create_app
from siftar.db import tx
from siftar.jobs import JobKind, JobMode, JobState, create_job
from siftar.tagging import alike, tagmap
from siftar.tagging.vocab import Mapping
from siftar.testing.mock_immich import MockImmich


@pytest.fixture
def tenv(cfg, conn, breaker, clock, tmp_path):
    from test_tagging import MAPPING

    e = Env(_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=10))
    (tmp_path / "mapping.toml").write_text(MAPPING)
    e.cfg = _with_files(e.cfg, tmp_path)
    for i in range(10):
        e.score(
            i,
            {
                "sky": 0.9,
                "beach": 0.8 if i % 2 else 0.1,
                "dog": 0.6 if i < 3 else 0.0,
                "child": 0.9 if i == 9 else 0.0,
            },
        )
    yield e
    e.client.close()


def _items(conn, cfg) -> dict[str, int]:
    v = tagmap.view(conn, cfg, "main")
    return dict(zip(v["tags"], v["items"], strict=True))


def test_entries_follow_the_plan_and_leave_out_unsafe_names():
    m = Mapping.model_validate(
        {
            "families": {"Off": {"enabled": False}, "Food": {"threshold": 0.6}},
            "labels": [
                {"model": "one", "label": "dog", "tag": "Animal/Dog", "threshold": 0.5},
                {"model": "one", "label": "pie", "tag": "Food/Pastry"},
                {"model": "one", "label": "toddler", "tag": "Animal/Small"},
                {"model": "one", "label": "tart", "tag": "Off/Tart"},
            ],
            "categories": [{"model": "one", "category": "food", "family": "Food"}],
        }
    )
    cats = {"one": dict.fromkeys(["pie", "tart", "apple_cake", "a/b", "little_girl"], "food")}
    got = tagmap.entries(m, cats, [("learned-1", "Custom/Boats", 0.7)])
    assert got == {
        ("one", "dog"): ("Animal/Dog", 0.5),
        ("one", "pie"): ("Food/Pastry", 0.6),
        ("one", "apple_cake"): ("Food/Apple Cake", 0.6),
        ("learned-1", "match"): ("Custom/Boats", 0.7),
    }


def test_a_second_opinion_shows_in_words_where_it_may_add_a_tag_alone():
    m = Mapping.model_validate(
        {
            "labels": [{"model": "one", "label": "dog", "tag": "Animal/Dog"}],
            "judge_alone": {"Animal/Dog": False, "Scene/Lake": True},
        }
    )
    assert tagmap.entries(m, {}, [], ["asker"]) == {
        ("one", "dog"): ("Animal/Dog", 0.35),
        ("asker", "second opinion: Scene/Lake"): ("Scene/Lake", 0.5),
    }
    assert len(tagmap.entries(m, {}, [])) == 1


def test_items_gone_from_the_library_dont_count(tenv):
    with tx(tenv.conn):
        tenv.conn.execute(
            "UPDATE assets SET seen_at = '2000-01-01' WHERE asset_id = ?", (tenv.ids[0],)
        )
    tagmap.run_count_job(tenv.conn, tenv.cfg, "main")
    assert _items(tenv.conn, tenv.cfg)["Animal/Dog"] == 2


def test_index_is_rebuilt_only_when_something_changed(tenv):
    assert tagmap.refresh_index(tenv.conn, tenv.cfg)
    assert not tagmap.refresh_index(tenv.conn, tenv.cfg)
    path = tenv.cfg.tagging.mapping
    path.write_text(
        path.read_text() + f'\n[[labels]]\nmodel = "{MODEL}"\nlabel = "lake"\ntag = "Scene/Lake"\n'
    )
    assert tagmap.refresh_index(tenv.conn, tenv.cfg)
    assert "Scene/Lake" in tagmap.view(tenv.conn, tenv.cfg, "main")["tags"]
    path.write_text("not [ toml")
    tagmap.tend(tenv.conn, tenv.cfg)  # a broken file keeps the last good list
    assert "Scene/Lake" in tagmap.view(tenv.conn, tenv.cfg, "main")["tags"]
    path.unlink()
    assert tagmap.refresh_index(tenv.conn, tenv.cfg)
    v = tagmap.view(tenv.conn, tenv.cfg, "main")
    assert v["tags"] == [] and v["mapping"] is False


def test_counts_match_the_plan_and_skip_stopped_items(tenv):
    writes = tenv.immich.writes
    _, res = tagmap.run_count_job(tenv.conn, tenv.cfg, "main")
    assert res.state is JobState.DONE
    got = _items(tenv.conn, tenv.cfg)
    # Item 9 is stopped by the child-safety filter, so it counts nowhere.
    assert (got["Scene/Sky"], got["Scene/Beach"], got["Animal/Dog"]) == (9, 4, 3)
    assert res.report.counts()["assets_safety_skipped"] == 1
    assert tenv.immich.writes == writes
    v = tagmap.view(tenv.conn, tenv.cfg, "main")
    assert v["counted"]["current"] and v["counted"]["items"] == 10


def test_counts_ignore_the_limit_per_photo(tenv):
    raw = tenv.cfg.model_dump(mode="json")
    raw["rails"]["max_tags_per_asset"] = 1
    small = type(tenv.cfg).model_validate(raw)
    tagmap.run_count_job(tenv.conn, small, "main")
    assert _items(tenv.conn, small)["Animal/Dog"] == 3


def test_merged_tags_count_each_item_once(tenv):
    tagmap.run_count_job(tenv.conn, tenv.cfg, "main")
    _save(tenv.conn, tenv.cfg, {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Sky"})
    v = tagmap.view(tenv.conn, tenv.cfg, "main")
    assert not v["counted"]["current"] and v["together"] == []  # not counted since the merge
    tagmap.run_count_job(tenv.conn, tenv.cfg, "main")
    v = tagmap.view(tenv.conn, tenv.cfg, "main")
    sky, beach = v["tags"].index("Scene/Sky"), v["tags"].index("Scene/Beach")
    assert v["counted"]["current"]
    assert v["merges"] == [[beach, sky]] and v["together"] == [[sky, 9]]
    assert (v["items"][sky], v["items"][beach]) == (9, 4)  # each still has its own


def test_a_merge_into_a_new_name_is_on_the_map(tenv):
    tagmap.refresh_index(tenv.conn, tenv.cfg)
    _save(tenv.conn, tenv.cfg, {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Shore"})
    v = tagmap.view(tenv.conn, tenv.cfg, "main")
    assert "Scene/Shore" in v["tags"] and v["items"] is None


def test_saved_cutoffs_show_on_labels(tenv):
    tagmap.refresh_index(tenv.conn, tenv.cfg)
    _save(tenv.conn, tenv.cfg, {"op": "cutoff", "model": MODEL, "label": "sky", "at": 0.77})
    v = tagmap.view(tenv.conn, tenv.cfg, "main")
    assert [at for *_, name, at in v["labels"] if name == "sky"] == [0.77]


def test_worker_counts_without_reaching_immich(tenv):
    def no_client(cfg, instance):
        raise AssertionError("no Immich needed")

    job = create_job(tenv.conn, JobKind.TAG_MAP, JobMode.DRY_RUN, instance="main")
    with tx(tenv.conn):  # cut off half way before: it starts over
        tenv.conn.execute("UPDATE jobs SET cursor = 'zzzz', batch = 3 WHERE id = ?", (job,))
    assert worker.run_one(tenv.conn, tenv.cfg, client_factory=no_client) == job
    assert _items(tenv.conn, tenv.cfg)["Scene/Sky"] == 9


def test_api(tenv):
    tagmap.refresh_index(tenv.conn, tenv.cfg)
    http = TestClient(create_app(tenv.cfg, admin_key=KEY))
    assert http.get("/api/tag-map?instance=main").status_code == 401
    assert http.get("/api/tag-map", headers=AUTH).status_code == 404
    assert http.get("/api/tag-map?instance=nope", headers=AUTH).status_code == 404
    got = http.get("/api/tag-map?instance=main", headers=AUTH).json()
    assert got["mapping"] and got["counted"] is None and "Scene/Sky" in got["tags"]
    r = http.post("/api/jobs", headers=AUTH, json={"kind": "tag_map", "instance": "main"})
    assert r.status_code in (200, 201, 202)
    tenv.cfg.tagging.mapping.unlink()
    r = http.post("/api/jobs", headers=AUTH, json={"kind": "tag_map", "instance": "main"})
    assert r.status_code == 422 and r.json()["error"] == "mapping_missing"
    http.close()


# -- tags that look the same --------------------------------------------------


def _pairs(items, labels) -> set[tuple[str, str, str]]:
    return {(p.a, p.b, p.why) for p in alike.find(items, labels)}


def test_name_keys_see_through_plurals_order_and_spacing():
    def same(a, b):
        return bool(alike.name_keys(a) & alike.name_keys(b))

    assert same("Dogs", "dog") and same("Light House", "lighthouse")
    assert same("berries", "Berry") and same("sky_blue", "Blue Sky")
    assert not same("Beach", "Sandy Beach") and not same("Glass", "Glas")


def test_pairs_need_shared_items_and_different_models():
    r = range
    items = {
        "Animal/Dog": r(0, 100),
        "Animal/Canine": r(5, 105),  # another model's word, nearly the same items
        "Animal/Collar": r(0, 95),  # the same model as Dog: it means something else
        "Scene/Lakes": r(200, 300),
        "Water/Lake": r(230, 280),  # the same word, half as many items
        "Object/Crane": r(400, 450),
        "Animal/Crane": r(500, 550),  # the same word, never together
        "Food/Pie": r(600, 610),
        "Food/Pies": r(600, 610),  # too few to tell
    }
    labels = {t: [("one", t)] for t in items}
    labels["Animal/Canine"] = [("two", "canine")]
    assert _pairs(items, labels) == {
        ("Animal/Canine", "Animal/Dog", "photos"),
        ("Animal/Canine", "Animal/Collar", "photos"),
        ("Scene/Lakes", "Water/Lake", "name"),
    }


def test_sketches_find_every_close_pair_in_a_big_set():
    import random

    rnd = random.Random(3)
    items, want = {}, set()
    for i in range(400):
        own = rnd.sample(range(20_000), 200)
        items[f"A/T{i}x"] = own
        items[f"B/U{i}y"] = own[:185] + rnd.sample(range(20_000, 30_000), 15)
        want.add((f"A/T{i}x", f"B/U{i}y", "photos"))
    labels = {t: [("one" if t[0] == "A" else "two", t)] for t in items}
    got = _pairs(items, labels)
    assert got <= want and len(got) >= 398


@pytest.fixture
def pair_env(tenv):
    with tx(tenv.conn):
        tenv.conn.execute(
            "INSERT INTO tag_map_pairs VALUES ('main', 'Scene/Beach', 'Scene/Sky', 25, 0.9, 'name')"
        )
    tagmap.refresh_index(tenv.conn, tenv.cfg)
    return tenv


def test_count_job_saves_pairs_and_changes_no_merge(tenv, monkeypatch):
    monkeypatch.setattr(alike, "MIN_ITEMS", 3)
    path = tenv.cfg.tagging.mapping
    path.write_text(path.read_text().replace('tag = "Scene/Beach"', 'tag = "Scene/Skies"'))
    tagmap.run_count_job(tenv.conn, tenv.cfg, "main")
    v = tagmap.view(tenv.conn, tenv.cfg, "main")
    [[a, b, both, share, why]] = v["pairs"]
    assert (v["tags"][a], v["tags"][b]) == ("Scene/Skies", "Scene/Sky")
    assert (both, share, why) == (4, 1.0, "name")
    assert v["merges"] == [] and v["version"] is None


def test_not_the_same_is_remembered_and_undone(pair_env):
    conn, cfg = pair_env.conn, pair_env.cfg
    http = TestClient(create_app(cfg, admin_key=KEY))

    def post(**body):
        return http.post("/api/tag-map/apart", headers=AUTH, json=body).status_code

    assert len(tagmap.view(conn, cfg, "main")["pairs"]) == 1
    assert http.post("/api/tag-map/apart", json={}).status_code == 401
    assert post(tags=["Scene/Sky", "Scene/Beach"]) == 200
    assert tagmap.view(conn, cfg, "main")["pairs"] == []
    assert post(tags=["Scene/Sky", "Scene/Beach"], apart=False) == 200
    assert len(tagmap.view(conn, cfg, "main")["pairs"]) == 1
    assert post(tags=["Scene/Sky", "Scene/Forest"]) == 404
    assert post(tags=["Scene/Sky"]) == 422
    actions = [r[0] for r in conn.execute("SELECT action FROM audit ORDER BY id DESC LIMIT 2")]
    assert actions == ["tagmap.apart.undo", "tagmap.apart"]
    http.close()


def test_a_merged_pair_is_not_suggested(pair_env):
    _save(
        pair_env.conn, pair_env.cfg, {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Sky"}
    )
    assert tagmap.view(pair_env.conn, pair_env.cfg, "main")["pairs"] == []
