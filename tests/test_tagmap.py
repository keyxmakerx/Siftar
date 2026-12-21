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
from siftar.tagging import tagmap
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
