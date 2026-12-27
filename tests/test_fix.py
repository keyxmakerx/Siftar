"""Correcting tags on the Photos page (photos/fix.py, photos/marks.py)."""

from __future__ import annotations

import json
import sqlite3

import pytest
from test_check import SEES, SKY, TAG, ram  # noqa: F401 - ram is a fixture
from test_photos import Photos

from siftar import clear, worker
from siftar.ai import marks as ai_marks
from siftar.db import tx
from siftar.jobs import JobKind, JobMode, JobState, create_job, job_row
from siftar.leave import store as leave
from siftar.ledger import Action, Change, record
from siftar.photos import fix, marks
from siftar.tagging import layer, registry, safety
from siftar.tagging.job import run_tag_job, tag_rules_version
from siftar.testing.mock_immich import CANARY


class Fixes(Photos):
    def names(self, i: int) -> set[str]:
        """Siftar's tags on an item, as Immich has them."""
        with self.client() as c:
            got = c.asset_tags(self.ids[i])[1]
        rev = registry.reverse(self.conn, "main")
        return {rev[t].removeprefix("Siftar/") for t in got if t in rev}

    def post(self, *changes: dict) -> object:
        return self.web.post("/api/photos/fixes", json={"instance": "main", "changes": changes})

    def fix(self, which: list[int], add=(), remove=()):  # noqa: ANN001, ANN201
        r = self.post(
            {"items": [self.ids[i] for i in which], "add": list(add), "remove": list(remove)}
        )
        assert r.status_code == 201, r.json()
        return r.json()

    def write(self, job: int) -> dict:
        r = self.web.post(f"/api/jobs/{job}/write", json={})
        assert r.status_code == 201, r.json()
        assert self.run() == r.json()["job"]
        row = job_row(self.conn, r.json()["job"])
        assert row["state"] == "done", (row["state"], row["pause_reason"])
        return json.loads(row["counters"]) | {"job": r.json()["job"]}

    def do(self, which: list[int], add=(), remove=()) -> dict:  # noqa: ANN001
        return self.write(self.fix(which, add, remove)["job"])

    def tag_run(self) -> int:
        """A tag run for real over everything, as the operator would do it."""
        for live in (False, True):
            v = tag_rules_version(self.conn, self.cfg.tagging.mapping, "main")
            job = create_job(
                self.conn,
                JobKind.TAG,
                JobMode.LIVE if live else JobMode.DRY_RUN,
                instance="main",
                rules_version=v,
            )
            with self.client() as c:
                _, res = run_tag_job(
                    self.conn,
                    self.cfg,
                    "main",
                    c,
                    live=live,
                    job_id=job,
                    force_shift=True,
                    sleep=self.clock.sleep,
                    clock=self.clock,
                )
            assert res.state is JobState.DONE, res
        return job

    def undo(self, job: int) -> dict:
        uid = create_job(
            self.conn, JobKind.UNDO, JobMode.LIVE, instance="main", params={"target": job}
        )
        assert self.run() == uid
        row = job_row(self.conn, uid)
        assert row["state"] == "done"
        return json.loads(row["counters"])

    def corrections(self) -> list[dict]:
        return self.web.get("/api/photos/fixes", params={"instance": "main"}).json()["items"]

    def undo_one(self, entry: int) -> str:
        body = {"instance": "main", "id": entry}
        says = self.web.post("/api/photos/fixes/undo", json=body).json()["says"]
        r = self.web.post("/api/photos/fixes/undo", json={**body, "live": True})
        assert r.status_code == 201 and self.run() == r.json()["job"]
        return says


@pytest.fixture
def fx(cfg, conn, breaker, clock, tmp_path, ram):  # noqa: F811, ANN001
    f = Fixes(cfg, conn, breaker, clock, tmp_path, 12)
    for i in range(6):
        f.score(i, {"beach": 0.9, "sky": 0.8 if i == 0 else 0.1}, {"seaside": 0.1})
    f.first = f.tag_run()
    f.work()
    return f


def test_take_off_and_add_with_a_preview_first(fx, logbuf):
    assert fx.names(0) == {TAG, SKY} and fx.names(1) == {TAG}
    writes = fx.immich.writes
    p = fx.fix([0, 1], add=[SKY], remove=[TAG])
    assert (p["counts"]["tags_added"], p["counts"]["tags_removed"]) == (1, 2)
    assert fx.immich.writes == writes  # a preview writes nothing
    c = fx.write(p["job"])
    assert (c["tags_added"], c["tags_removed"], c["assets_changed"]) == (1, 2, 2)
    assert fx.names(0) == {SKY} == fx.names(1) and fx.names(2) == {TAG}
    got = fx.corrections()
    assert {(x["tag"], x["on"]) for x in got} == {(TAG, False), (SKY, True)} and len(got) == 3
    page = fx.page(tag=SKY)
    assert page["corrected"] == 3 and page["can_add"] == [TAG, SKY]
    assert [t["yours"] for i in page["items"] for t in i["tags"]].count(True) == 1
    log = logbuf.getvalue()
    assert CANARY not in log and fx.ids[0] not in log
    assert fx.web.post(f"/api/jobs/{p['job']}/write", json={}).json()["error"] == "already_written"


def test_a_newer_preview_puts_the_one_before_aside(fx):
    a = fx.fix([0], remove=[TAG])["job"]
    fx.fix([1], remove=[TAG])
    assert fx.web.post(f"/api/jobs/{a}/write", json={}).json()["error"] == "dismissed"


def test_everything_with_a_tag_at_once(fx):
    r = fx.post({"every": TAG, "remove": [TAG]})
    assert r.json()["counts"]["tags_removed"] == 6
    fx.write(r.json()["job"])
    assert all(TAG not in fx.names(i) for i in range(6))
    assert fx.post({"every": TAG, "remove": [TAG]}).json()["error"] == "fix_nothing"


def test_stopped_unscored_and_left_alone_items_are_left_out(fx):
    fx.score(1, {"child": 0.9}, {})
    fx.tag(7, TAG)  # no child-safety model has looked at this one
    fx.score(8, None, {"seaside": 0.9})
    fx.tag(8, TAG)
    with tx(fx.conn):
        safety.hold(fx.conn, "main", fx.ids[2], "ocr")
        fx.conn.execute("INSERT INTO leave_alone_items VALUES ('main', ?)", (fx.ids[3],))
    p = fx.fix([0, 1, 2, 3, 7, 8], remove=[TAG])
    c = p["counts"]
    assert (c["assets_safety_skipped"], c["assets_left_alone"], c["left_out_not_checked"]) == (
        2,
        1,
        2,
    )
    assert c["assets_changed"] == 1


def test_the_gate_runs_again_right_before_the_write(fx):
    p = fx.fix([0, 1, 2], remove=[TAG])
    fx.score(0, {"child": 0.9}, {})
    fx.immich.person([fx.ids[1]], born="2015-01-01")
    c = fx.write(p["job"])
    assert c["assets_safety_skipped"] == 2 and c["assets_changed"] == 1
    assert TAG in fx.names(0) and TAG in fx.names(1) and TAG not in fx.names(2)


def test_only_known_tags_and_never_one_about_a_minor(fx):
    for bad in ("Scene/Nothing", "Scene/child", "Mine"):
        assert fx.post({"items": [fx.ids[0]], "add": [bad]}).json()["error"] == "fix_tag_unknown"
    with tx(fx.conn):
        fx.conn.execute("INSERT INTO tag_ids VALUES ('main', 'Siftar/Scene/child', 'x', '2026')")
    assert "Scene/child" not in fix.known(fx.conn, fx.cfg, "main")
    r = fx.post({"items": [fx.ids[0]], "add": ["Scene/child"]})
    assert r.json()["error"] == "fix_tag_unknown"


def test_a_tag_the_operator_gave_in_immich_is_never_touched_or_claimed(fx):
    ids = registry.cached(fx.conn, "main")
    with fx.client() as c:
        from siftar.leave.guard import UNDO

        c.guard = UNDO
        c.add_tags(fx.ids[1], [ids[f"Siftar/{SKY}"]])  # by hand, the same name
    assert fx.post({"items": [fx.ids[1]], "remove": [SKY]}).json()["error"] == "fix_nothing"
    c = fx.do([1], add=[SKY])
    assert c["tags_already_present"] == 1 and "tags_added" not in c
    assert fx.corrections() == [] and SKY in fx.names(1)


def test_an_item_whose_tags_changed_since_the_preview_is_left_out(fx):
    p = fx.fix([1, 2], remove=[TAG])
    fx.tag(1, SKY)
    c = fx.write(p["job"])
    assert (c["left_out_changed_since"], c["assets_changed"]) == (1, 1)
    assert fx.names(1) == {TAG, SKY}


def test_a_leave_alone_list_that_got_shorter_needs_a_new_preview(fx):
    album = fx.immich.user_album([fx.ids[5]])
    entry = leave.add(fx.conn, "main", leave.Kind.ALBUM, album, "Siftar")
    p = fx.post({"items": [fx.ids[0]], "remove": [TAG]})
    assert p.json()["error"] == "fix_not_now"  # the list hasn't been read yet
    assert entry is not None


def test_later_tag_runs_keep_the_corrections(fx):
    fx.do([0, 1], add=[SKY], remove=[TAG])
    fx.tag_run()
    assert fx.names(0) == {SKY} == fx.names(1)
    # Another cutoff: the plan changes, the corrections don't.
    text = fx.cfg.tagging.mapping.read_text()
    fx.cfg.tagging.mapping.write_text(text.replace("threshold = 0.5", "threshold = 0.85"))
    fx.tag_run()
    # Item 0 had Sky from the run, not from a correction.
    assert fx.names(0) == set() and fx.names(1) == {SKY}


def test_undoing_an_older_run_leaves_the_corrections(fx):
    fx.do([0, 1], add=[SKY], remove=[TAG])  # item 0 has Sky from the run already
    c = fx.undo(fx.first)
    assert c["tags_left_to_you"] == 2
    assert fx.names(0) == set() and fx.names(1) == {SKY} and fx.names(2) == set()
    # Undoing the correction now doesn't bring back what the run did.
    for x in fx.corrections():
        fx.undo_one(x["id"])
    assert fx.names(1) == set() and fx.corrections() == []


def test_undoing_a_correction_goes_back_to_what_was_there(fx):
    fx.do([1], add=[SKY], remove=[TAG])
    by = {x["tag"]: x["id"] for x in fx.corrections()}
    assert fx.undo_one(by[TAG]) == "back" and fx.names(1) == {TAG, SKY}
    assert fx.undo_one(by[SKY]) == "off" and fx.names(1) == {TAG}
    # As a whole job, from History.
    job = fx.do([2, 3], add=[SKY], remove=[TAG])["job"]
    fx.undo(job)
    assert fx.names(2) == {TAG} == fx.names(3)
    r = fx.web.post("/api/photos/fixes/undo", json={"instance": "main", "id": by[TAG]})
    assert r.json()["error"] == "fix_gone"


def test_undo_after_a_run_that_took_the_tag_over(fx):
    fx.do([1], add=[SKY])
    fx.score(1, {"beach": 0.9, "sky": 0.9}, {})
    fx.tag_run()  # the models want it now as well
    assert fx.undo_one(fx.corrections()[0]["id"]) == "stays"
    assert fx.names(1) == {TAG, SKY}


def test_undo_after_the_models_changed_their_mind(fx):
    fx.do([1], remove=[TAG])
    fx.score(1, {"beach": 0.1}, {})
    fx.conn.execute("DELETE FROM scores WHERE asset_id = ? AND model != ?", (fx.ids[1], SEES))
    fx.tag_run()
    assert fx.undo_one(fx.corrections()[0]["id"]) == "stays"
    assert fx.names(1) == set()


def _merge(conn: sqlite3.Connection, a: str, b: str) -> None:
    old = layer.load(conn)
    with tx(conn):
        layer._put(conn, layer.Layer({**old.merges, a: b}, old.cutoffs, old.agreement))


def test_corrections_follow_a_merge(fx):
    fx.do([1], remove=[TAG])
    fx.do([2], add=[SKY])
    fx.do([3], add=[SKY], remove=[TAG])
    _merge(fx.conn, SKY, "Scene/View")
    fx.tag_run()
    assert fx.names(2) == {TAG, "Scene/View"} and fx.names(3) == {"Scene/View"}
    assert {(x["tag"], x["on"]) for x in fx.corrections()} >= {("Scene/View", True)}
    _merge(fx.conn, TAG, "Scene/Shore")
    fx.tag_run()
    # Its part was taken off, so the merged tag stays off too.
    assert fx.names(1) == set() and fx.names(3) == {"Scene/View"}
    assert "Scene/Shore" in fx.names(4)


def test_corrections_outlive_clearing(fx):
    fx.do([1], add=[SKY], remove=[TAG])
    fx.fix([2], remove=[TAG])
    n = fx.conn.execute("SELECT COUNT(*) FROM photo_fix_items").fetchone()[0]
    clear._previews(fx.conn)
    assert fx.conn.execute("SELECT COUNT(*) FROM photo_fix_items").fetchone()[0] == n - 1
    clear._everything(fx.conn)
    on, off = marks.of(fx.conn, "main", fx.ids[1])
    assert len(on) == len(off) == 1
    assert fx.conn.execute("SELECT COUNT(*) FROM photo_fix_items").fetchone()[0] == 0


def test_a_correction_beats_an_ai_app(fx):
    ids = registry.cached(fx.conn, "main")
    fx.do([1], add=[SKY], remove=[TAG])
    job = create_job(fx.conn, JobKind.AI_CHANGE, JobMode.LIVE, instance="main")
    with tx(fx.conn):
        fx.conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job,))
        for a, t in ((Action.AI_TAG_ADD, TAG), (Action.AI_TAG_REMOVE, SKY)):
            record(fx.conn, job, 1, Change("main", fx.ids[1], a, ids[f"Siftar/{t}"]))
    got = ai_marks.effective(fx.conn, "main", fx.ids[1])[fx.ids[1]]
    assert got == {ids[f"Siftar/{SKY}"]}


def test_a_child_safety_stop_takes_an_added_tag_off_again(fx):
    fx.do([1], add=[SKY])
    fx.score(1, {"child": 0.9, "beach": 0.9}, {})
    fx.tag_run()
    assert fx.names(1) == set() and marks.of(fx.conn, "main", fx.ids[1]) == (set(), set())
    assert not any(x["item"] == fx.ids[1] for x in fx.corrections())


def test_undoing_a_correction_asks_the_child_safety_scores_again(fx):
    job = fx.do([1, 2, 3], remove=[TAG])["job"]
    entry = next(x["id"] for x in fx.corrections() if x["item"] == fx.ids[1])
    body = {"instance": "main", "id": entry}
    # Flagged after the page said yes: the worker still leaves the tag off.
    assert fx.web.post("/api/photos/fixes/undo", json={**body, "live": True}).status_code == 201
    fx.score(1, {"child": 0.9, "beach": 0.9}, {})
    fx.run()
    assert fx.names(1) == set()
    # From then on the page refuses as well, and so does undoing the whole save.
    for live in (False, True):
        r = fx.web.post("/api/photos/fixes/undo", json={**body, "live": live})
        assert r.status_code == 409 and r.json()["error"] == "fix_gone"
    fx.score(2, {"child": 0.9, "beach": 0.9}, {})
    assert fx.undo(job)["tags_kept_off_for_safety"] == 2
    assert fx.names(1) == set() == fx.names(2) and fx.names(3) == {TAG}


def test_undoing_the_run_that_cleared_a_flagged_item_puts_nothing_back(fx):
    fx.do([1], add=[SKY])
    fx.score(1, {"child": 0.9, "beach": 0.9}, {})
    run = fx.tag_run()
    assert fx.names(1) == set()
    assert fx.undo(run)["tags_kept_off_for_safety"] == 2  # the plan's tag and the added one
    assert fx.names(1) == set()


def test_what_an_ai_app_put_on_stays_off_a_flagged_item_too(fx):
    ids = registry.cached(fx.conn, "main")
    job = create_job(fx.conn, JobKind.AI_CHANGE, JobMode.LIVE, instance="main")
    with fx.client() as c:
        from siftar.leave.guard import UNDO

        c.guard = UNDO
        c.add_tags(fx.ids[1], [ids[f"Siftar/{SKY}"]])
    with tx(fx.conn):
        fx.conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job,))
        what = Change("main", fx.ids[1], Action.AI_TAG_ADD, ids[f"Siftar/{SKY}"], False, True)
        record(fx.conn, job, 1, what)
    fx.score(1, {"child": 0.9, "beach": 0.9}, {})
    run = fx.tag_run()
    assert fx.names(1) == set()
    fx.undo(run)
    assert fx.names(1) == set()


def test_a_merge_keeps_a_tag_that_another_part_still_stands_for(fx):
    """Two tags on an item, one taken off, then both merged: the other was right."""
    fx.do([0], remove=[SKY])
    old = layer.load(fx.conn)
    with tx(fx.conn):
        both = {**old.merges, SKY: "Scene/View", TAG: "Scene/View"}
        layer._put(fx.conn, layer.Layer(both, old.cutoffs, old.agreement))
    for _ in range(2):
        fx.tag_run()
        assert fx.names(0) == {"Scene/View"} == fx.names(1)


def test_a_merged_tag_nobody_needs_is_not_made_in_immich(fx):
    fx.do([0], remove=[SKY])  # the only one that had it
    _merge(fx.conn, SKY, "Scene/View")
    fx.conn.execute("DELETE FROM scores WHERE asset_id = ?", (fx.ids[0],))
    fx.score(0, {"beach": 0.9, "sky": 0.1}, {"seaside": 0.1})
    fx.tag_run()
    assert fx.names(0) == {TAG}
    assert "Siftar/Scene/View" not in registry.cached(fx.conn, "main")


def test_corrections_go_first_and_hold_back_what_writes(fx):
    looks = create_job(
        fx.conn, JobKind.SCORE, JobMode.DRY_RUN, instance="main", params={"model": SEES}
    )
    tags = create_job(fx.conn, JobKind.TAG, JobMode.LIVE, instance="main")
    r = fx.web.post(f"/api/jobs/{fx.fix([0], remove=[TAG])['job']}/write", json={})
    pool = worker.Pool(fx.cfg, client_factory=fx.factory)
    started: list[int] = []
    pool._work = lambda row: started.append(row["id"])  # type: ignore[method-assign]
    pool._start(fx.conn)
    assert sorted(started) == sorted([r.json()["job"], looks])
    assert job_row(fx.conn, tags)["state"] == "pending"
    # And it doesn't start beside a job that writes: that one has the main thread.
    assert {worker._works_as(x)[0] for x in pool.running.values()} == {"fix", "score"}


def test_limits(fx, monkeypatch):
    monkeypatch.setattr(fix, "MAX_ITEMS", 1)
    r = fx.post({"items": fx.ids[:1], "remove": [TAG]}, {"items": fx.ids[1:2], "remove": [TAG]})
    assert r.json()["error"] == "fix_too_many"
    assert fx.post({"remove": [TAG]}).status_code == 422


# -- the trash ------------------------------------------------------------------------------


def _rules(fx, text: str):  # noqa: ANN001, ANN202
    raw = fx.cfg.model_dump(mode="json")
    raw["rules"] = {
        **raw["rules"],
        "allow_trash": True,
        "file": str(fx.cfg.siftar.data_dir / "rules.toml"),  # its own, not shared by tests
    }
    cfg = type(fx.cfg).model_validate(raw)
    cfg.rules.file.write_text(text)
    return cfg


def _run_rules(fx, cfg) -> set[int]:  # noqa: ANN001
    """What a real run of the rules moves to the trash."""
    from siftar.rules.job import run_rules_job

    with fx.client() as c:
        kw = {"sleep": fx.clock.sleep, "clock": fx.clock}
        run_rules_job(fx.conn, cfg, "main", c, live=False, **kw)
        run_rules_job(
            fx.conn, cfg, "main", c, live=True, confirm_trash=True, confirm_large=True, **kw
        )
    return {i for i, a in enumerate(fx.ids) if fx.immich._by_id[a]["isTrashed"]}


def test_a_correction_never_sends_an_item_to_the_trash_but_can_keep_it_out(fx):
    fx.do([1], add=[SKY])
    fx.do([0], remove=[SKY])
    cfg = _rules(
        fx, f'[[rules]]\ntitle = "a"\nwhen = {{ all = ["{SKY}"] }}\nthen = {{ trash = true }}\n'
    )
    assert _run_rules(fx, cfg) == set()
    # Without the correction, item 0 goes: the models gave it the tag.
    (entry,) = [x["id"] for x in fx.corrections() if not x["on"]]
    fx.undo_one(entry)
    assert _run_rules(fx, cfg) == {0}


def test_taking_a_tag_off_never_makes_a_trash_rule_match(fx):
    """A rule that leaves items with a tag alone: taking that tag off isn't a yes."""
    fx.do([0], remove=[SKY])
    cfg = _rules(
        fx,
        f'[[rules]]\ntitle = "a"\nwhen = {{ all = ["{TAG}"], none = ["{SKY}"] }}\n'
        "then = { trash = true }\n",
    )
    assert _run_rules(fx, cfg) == {1, 2, 3, 4, 5}


# -- more of it than fits in one go, and what the page is told ---------------------------------


def test_every_item_with_a_tag_goes_on_where_the_last_save_ended(fx, monkeypatch):
    monkeypatch.setattr(fix, "MAX_ITEMS", 4)
    r = fx.post({"every": TAG, "add": [SKY]}).json()  # item 0 has it already
    assert (r["counts"]["tags_added"], r["later"]) == (4, 1)
    fx.write(r["job"])
    r = fx.post({"every": TAG, "add": [SKY]}).json()
    assert (r["counts"]["tags_added"], r["later"]) == (1, 0)


def test_the_list_of_corrections_leaves_out_what_may_not_be_listed(fx):
    fx.do([0, 1, 2], remove=[TAG])
    with tx(fx.conn):
        safety.hold(fx.conn, "main", fx.ids[1], "ocr")
    got = fx.web.get("/api/photos/fixes", params={"instance": "main"}).json()
    assert (got["total"], got["hidden"]) == (2, 1)
    assert fx.ids[1] not in json.dumps(got)
    assert fx.failed()["corrected"] == 3


def test_an_undo_of_one_never_puts_a_tag_on_a_stopped_item(fx):
    fx.do([1], remove=[TAG])
    (entry,) = [x["id"] for x in fx.corrections()]
    with tx(fx.conn):
        safety.hold(fx.conn, "main", fx.ids[1], "ocr")
    body = {"instance": "main", "id": entry, "live": True}
    r = fx.web.post("/api/photos/fixes/undo", json=body)
    assert r.json()["error"] == "fix_gone" and fx.names(1) == set()


def test_ai_apps_have_no_way_to_corrections():
    from pathlib import Path

    import siftar.api.mcp as mcp

    assert "photos" not in Path(mcp.__file__).read_text()


def test_undoing_rules_puts_no_flagged_item_back_in_an_album(fx):
    from siftar.rules.job import run_rules_job

    text = f'[[rules]]\ntitle = "a"\nwhen = {{ all = ["{TAG}"] }}\nthen = {{ album = "Shore" }}\n'
    cfg = _rules(fx, text)

    def run() -> int:
        with fx.client() as c:
            kw = {"sleep": fx.clock.sleep, "clock": fx.clock}
            run_rules_job(fx.conn, cfg, "main", c, live=False, **kw)
            return run_rules_job(fx.conn, cfg, "main", c, live=True, confirm_large=True, **kw)[0]

    def inside() -> set[str]:
        (album,) = [a for a in fx.immich.albums.values() if "Shore" in a["albumName"]]
        return set(album["assets"])

    run()
    assert fx.ids[1] in inside()
    fx.score(1, {"child": 0.9, "beach": 0.9}, {})
    second = run()
    assert fx.ids[1] not in inside()
    assert fx.undo(second)["albums_kept_out_for_safety"] == 1
    assert fx.ids[1] not in inside()
