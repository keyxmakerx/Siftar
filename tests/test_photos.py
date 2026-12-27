"""The Photos page: which item has which tag, its pictures, and what failed.

Everything is generated: flat colour blocks and made-up models (see test_check.py).
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import time

import pytest
from starlette.testclient import TestClient
from test_check import ADMIN, SEES, SKY, TAG, Env, ram  # noqa: F401 - ram is a fixture

from siftar import steps
from siftar.api import mcp
from siftar.api.app import create_app
from siftar.check import pictures, store
from siftar.db import tx, utcnow
from siftar.jobs import JobKind, JobMode, JobState, create_job
from siftar.leave import store as leave
from siftar.ledger import Action, Change, record
from siftar.photos import index, keeper, pics, view
from siftar.photos.keeper import Keeper
from siftar.tagging import safety
from siftar.testing.mock_immich import CANARY, _asset


class Photos(Env):
    def __init__(self, *args) -> None:  # noqa: ANN002
        super().__init__(*args)
        steps.note_models(self.conn, self.cfg)
        self.keeper = Keeper(self.conn, self.cfg, self.factory, clock=self.clock)

    def tag(self, i: int, *tags: str) -> None:
        """As a real tag run left it: in Immich and in the ledger."""
        from siftar.leave.guard import UNDO
        from siftar.tagging import registry

        job = create_job(self.conn, JobKind.TAG, JobMode.LIVE, instance="main")
        with self.client() as c:
            c.guard = UNDO
            ids, _ = registry.ensure(
                self.conn, c, "main", [f"Siftar/{t}" for t in tags], job_id=job, batch=1
            )
            c.add_tags(self.ids[i], list(ids.values()))
        with tx(self.conn):
            self.conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job,))
            for t in ids.values():
                record(self.conn, job, 1, Change("main", self.ids[i], Action.TAG_ADD, t))

    def work(self) -> None:
        self.clock.t += 60
        while self.keeper.step():
            pass

    def page(self, **q) -> dict:  # noqa: ANN003
        r = self.web.post("/api/photos/list", json={"instance": "main", **q})
        assert r.status_code == 200
        return r.json()

    def shown(self, **q) -> list[int]:  # noqa: ANN003
        return [self.ids.index(i["id"]) for i in self.page(**q)["items"]]

    def ask(self, *which: int, size: str = "tile") -> dict[int, int]:
        r = self.web.post(
            "/api/photos/pictures",
            json={"instance": "main", "items": [self.ids[i] for i in which], "size": size},
        )
        return {self.ids.index(a): n for a, n in r.json()["pictures"].items()}

    def get(self, n: int):  # noqa: ANN201
        return self.web.get(f"/api/photos/pictures/{n}")

    def fail(self, i: int, *, tries: int = 4, code: str = "decode", next_: str | None = None):  # noqa: ANN201
        self.conn.execute(
            "UPDATE assets SET status = ?, tries = ?, next_retry = ?, error_code = ?"
            " WHERE asset_id = ?",
            ("failed" if next_ else "parked", tries, next_, code, self.ids[i]),
        )

    def failed(self, **q) -> dict:  # noqa: ANN003
        return self.web.get("/api/photos/failed", params={"instance": "main", **q}).json()


@pytest.fixture
def photos(cfg, conn, breaker, clock, tmp_path, ram):  # noqa: F811, ANN001
    return Photos(cfg, conn, breaker, clock, tmp_path, 12)


GOOD = {"beach": 0.9, "sky": 0.1}


# -- which item has which tag ----------------------------------------------------------


def test_items_by_tag_least_sure_first(photos):
    for i, beach in enumerate((0.9, 0.52, 0.7)):
        photos.score(i, {"beach": beach, "sky": 0.8}, {})
        photos.tag(i, TAG, *([SKY] if i else []))
    photos.score(3, {"beach": 0.1}, {})
    assert photos.page()["state"] == "sorting"  # the worker hasn't looked yet
    photos.work()
    p = photos.page(tag=TAG)
    assert (p["state"], p["total"], p["pages"], p["no_tags"]) == ("ok", 3, 1, 1)
    assert p["tags"] == [{"tag": TAG, "items": 3}, {"tag": SKY, "items": 2}]
    assert photos.shown(tag=TAG) == [1, 2, 0]
    assert photos.shown(tag=SKY, sort="new") == [1, 2]
    assert photos.shown(tag="none") == [3]
    first = p["items"][0]["tags"]
    assert first == [
        {"tag": TAG, "score": 0.52, "sure": "low", "yours": False},
        {"tag": SKY, "score": 0.8, "sure": "fair", "yours": False},
    ]
    assert photos.shown(kind="video") == []


def test_the_index_follows_new_scores_and_another_mapping(photos):
    photos.score(0, GOOD, {})
    photos.tag(0, TAG)
    photos.work()
    assert photos.page()["items"][0]["tags"][0]["score"] == 0.9
    photos.conn.execute("UPDATE scores SET created_at = '2020-01-01T00:00:00+00:00'")
    photos.work()
    photos.score(0, {"beach": 0.6}, {})
    photos.work()
    assert photos.page()["items"][0]["tags"][0]["score"] == 0.6
    text = photos.cfg.tagging.mapping.read_text()
    photos.cfg.tagging.mapping.write_text(text.replace("threshold = 0.5", "threshold = 0.59"))
    photos.work()
    assert photos.page()["items"][0]["tags"][0]["sure"] == "low"
    assert photos.keeper.step() is False  # nothing left to do


def test_stopped_and_left_alone_items_are_only_counted(photos):
    for i in range(6):
        photos.score(i, GOOD, {})
        photos.tag(i, TAG)
    photos.score(1, {"beach": 0.9, "child": 0.3}, {})
    photos.work()
    with tx(photos.conn):
        safety.hold(photos.conn, "main", photos.ids[2], "ocr")
        photos.conn.execute("INSERT INTO under_18 VALUES ('main', ?)", (photos.ids[3],))
        photos.conn.execute("INSERT INTO leave_alone_items VALUES ('main', ?)", (photos.ids[4],))
    p = photos.page()
    assert sorted(photos.shown()) == [0, 5]
    assert p["hidden"] == {"safety": 3, "left_alone": 1}
    assert p["tags"] == [{"tag": TAG, "items": 2}]
    whole = json.dumps([p, photos.page(tag="none"), photos.failed()])
    assert not any(photos.ids[i] in whole for i in (1, 2, 3, 4))
    # A score that came in since the worker last looked counts at once.
    photos.score(5, {"child": 0.9}, {})
    assert photos.shown() == [0]


def test_nothing_is_listed_while_a_changed_leave_alone_list_is_unread(photos):
    photos.score(0, GOOD, {})
    photos.tag(0, TAG)
    photos.fail(1)
    photos.work()
    album = photos.immich.user_album([photos.ids[0]])
    leave.add(photos.conn, "main", leave.Kind.ALBUM, album, "Siftar")
    p = photos.page()
    assert (p["state"], p["items"], p["tags"]) == ("leave_unread", [], [])
    assert photos.failed()["reasons"] == [] and photos.ask(0) == {}


def test_an_item_no_safety_model_looked_at_has_no_picture(photos):
    photos.score(0, None, {"seaside": 0.9})
    photos.tag(0, TAG)
    photos.work()
    assert photos.page()["items"][0]["checked"] is False
    assert photos.ask(0) == {}


# -- pictures --------------------------------------------------------------------------


def test_pictures_come_from_memory_and_are_checked_each_time(photos, logbuf):
    for i in range(3):
        photos.score(i, GOOD, {})
        photos.tag(i, TAG)
    photos.work()
    got = photos.ask(0, 1, 2)
    assert photos.get(got[0]).status_code == 404
    photos.work()
    states = photos.web.get("/api/photos/pictures", params={"ids": f"{got[0]},{got[1]},999"})
    assert states.json()["pictures"] == {str(got[0]): "ready", str(got[1]): "ready", "999": "none"}
    r = photos.get(got[0])
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert CANARY.encode() not in r.content
    assert max(pictures.decode(r.content).size) <= 360
    assert len(photos.files()) == 3
    # The accuracy check's own cleaning knows them.
    store.tidy(photos.conn, photos.cfg, between_jobs=True)
    assert len(photos.files()) == 3
    photos.score(0, {"child": 0.9}, {})
    with tx(photos.conn):
        safety.hold(photos.conn, "main", photos.ids[1], "ocr")
        photos.conn.execute("INSERT INTO leave_alone_items VALUES ('main', ?)", (photos.ids[2],))
    assert [photos.get(got[i]).status_code for i in range(3)] == [404] * 3
    assert CANARY not in logbuf.getvalue() and photos.ids[0] not in logbuf.getvalue()


def test_a_fresh_look_stops_a_picture_before_it_is_fetched(photos):
    photos.score(0, GOOD, {})
    photos.tag(0, TAG)
    photos.work()
    n = photos.ask(0)[0]
    photos.immich.person([photos.ids[0]], born="2015-01-01")
    photos.work()
    assert photos.get(n).status_code == 404 and photos.files() == []
    assert photos.page()["hidden"]["safety"] == 1


def test_pictures_need_a_session_and_the_same_models(photos):
    photos.score(0, GOOD, {})
    photos.work()
    n = photos.ask(0)[0]
    photos.work()
    assert photos.get(n).status_code == 200
    anyone = TestClient(create_app(photos.cfg, admin_key=ADMIN))
    for path in (f"/api/photos/pictures/{n}", "/api/photos/failed?instance=main"):
        assert anyone.get(path).status_code == 401
    assert anyone.post("/api/photos/list", json={"instance": "main"}).status_code == 401
    photos.conn.execute("UPDATE models SET version = '2.0.0' WHERE name = ?", (SEES,))
    assert photos.get(n).status_code == 404
    assert photos.page()["pictures"] == "sorting" and photos.ask(0) == {}


def test_pictures_go_after_a_while_past_the_limits_and_at_a_restart(photos, monkeypatch):
    for i in range(6):
        photos.score(i, GOOD, {})
    photos.work()
    photos.ask(0, 1, 2, 3, 4)
    photos.work()
    assert len(photos.files()) == 5
    monkeypatch.setattr(pics, "MAX_COUNT", 3)
    photos.work()
    assert len(photos.files()) == 3
    size = max(p.stat().st_size for p in photos.files())
    monkeypatch.setattr(pics, "MAX_BYTES", size * 2)
    photos.ask(5)
    photos.work()
    assert sum(p.stat().st_size for p in photos.files()) <= size * 2
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=11)).isoformat()
    photos.conn.execute("UPDATE photo_pictures SET asked_at = ?", (old,))
    assert pics.tokens(photos.conn) == set()
    n = photos.conn.execute("SELECT id FROM photo_pictures").fetchone()[0]
    assert photos.get(n).status_code == 404
    photos.work()
    assert photos.files() == []
    photos.ask(0)
    photos.work()
    pics.forget_all(photos.conn, photos.cfg)
    assert photos.files() == [] and pics.tokens(photos.conn) == set()


def test_no_picture_on_a_real_disk(photos, monkeypatch):
    photos.score(0, GOOD, {})
    photos.tag(0, TAG)
    photos.work()
    monkeypatch.setattr(pictures, "_fs_type", lambda p: "ext4")
    assert photos.page()["pictures"] == "pictures_not_ram"
    assert photos.shown() == [0] and photos.ask(0) == {}


def test_an_item_immich_cannot_show_has_no_picture(photos):
    photos.score(0, GOOD, {})
    photos.work()
    n = photos.ask(0, size="large")[0]
    photos.immich.previews[photos.ids[0]] = b"not a picture"
    photos.work()
    assert pics.states(photos.conn, [n]) == {n: "none"}


# -- what couldn't be read ---------------------------------------------------------------


def test_failures_by_reason_and_trying_again(photos):
    soon = (dt.datetime.now(dt.UTC) + dt.timedelta(minutes=25)).isoformat(timespec="seconds")
    photos.fail(0)
    photos.fail(1)
    photos.fail(2, tries=1, code="model_output", next_=soon)
    photos.fail(3, tries=1, next_=soon)
    photos.score(3, GOOD, {})  # a later try worked
    f = photos.failed()
    assert f["total"] == 3 and [(g["code"], g["items"]) for g in f["reasons"]] == [
        ("decode", 2),
        ("model_output", 1),
    ]
    assert f["reasons"][0]["list"][0]["gave_up"] is True
    assert f["reasons"][1]["list"][0]["next"] == soon
    assert photos.page()["failed"] == 3
    r = photos.web.post(
        "/api/photos/failed/retry", json={"instance": "main", "items": [photos.ids[0]]}
    )
    assert r.status_code == 201 and r.json()["items"] == 1 and len(r.json()["jobs"]) == 2
    row = photos.conn.execute(
        "SELECT * FROM assets WHERE asset_id = ?", (photos.ids[0],)
    ).fetchone()
    assert (row["status"], row["tries"], row["next_retry"]) == ("new", 0, None)
    # The jobs already wait: the rest joins them.
    r = photos.web.post("/api/photos/failed/retry", json={"instance": "main"})
    assert r.json() == {"items": 2, "looks": 2, "jobs": []}
    r = photos.web.post("/api/photos/failed/retry", json={"instance": "main"})
    assert (r.status_code, r.json()["error"]) == (409, "nothing_to_retry")


def test_try_again_never_frees_a_stopped_or_left_alone_item(photos):
    for i in range(5):
        photos.fail(i)
    photos.score(0, {"child": 0.9}, None)
    stopped = create_job(photos.conn, JobKind.SCORE, JobMode.DRY_RUN, instance="main")
    with tx(photos.conn):
        safety.hold(photos.conn, "main", photos.ids[1], "ocr")
        photos.conn.execute("INSERT INTO under_18 VALUES ('main', ?)", (photos.ids[2],))
        photos.conn.execute("INSERT INTO leave_alone_items VALUES ('main', ?)", (photos.ids[3],))
        photos.conn.execute(
            "UPDATE jobs SET state = 'failed', pause_reason = 'operator' WHERE id = ?", (stopped,)
        )
    f = photos.failed()
    assert (f["total"], f["hidden"]) == (1, 4)
    photos.web.post("/api/photos/failed/retry", json={"instance": "main", "items": photos.ids[:5]})
    photos.web.post("/api/photos/failed/retry", json={"instance": "main"})
    states = [
        photos.conn.execute("SELECT status FROM assets WHERE asset_id = ?", (a,)).fetchone()[0]
        for a in photos.ids[:5]
    ]
    assert states == ["parked"] * 4 + ["new"]
    job = photos.conn.execute("SELECT state FROM jobs WHERE id = ?", (stopped,)).fetchone()
    assert job["state"] == JobState.FAILED.value


# -- who gets none of it -------------------------------------------------------------------


def test_ai_apps_and_the_audit_log_know_nothing_of_it(photos):
    assert "photos" not in open(mcp.__file__).read().replace("your photos", "")
    photos.fail(0)
    photos.web.post("/api/photos/failed/retry", json={"instance": "main", "items": [photos.ids[0]]})
    rows = [tuple(r) for r in photos.conn.execute("SELECT actor, action, job_id FROM audit")]
    assert rows == [("api", "photos.retry", None)]


def test_thousands_of_items_stay_quick(photos, monkeypatch):
    """No clock here: the page must not read the scores of the whole library."""
    from siftar.check import gate

    n = 3000
    now = utcnow()
    ids = [_asset(1000 + i, "IMAGE")["id"] for i in range(n)]
    with tx(photos.conn):
        photos.conn.executemany(
            "INSERT INTO assets(instance, asset_id, type, seen_at, taken_at)"
            " VALUES ('main', ?, 'image', '2099-01-01', ?)",
            [(a, now) for a in ids],
        )
        photos.conn.executemany(
            "INSERT INTO photo_items VALUES ('main', ?, 'clear', 'x', ?, 1)",
            [(a, now) for a in ids],
        )
        photos.conn.execute(
            "INSERT INTO kv VALUES ('photos.basis.main', ?)", ('{"models":"","need":{}}',)
        )
    seen = []
    real = gate.by_scores
    monkeypatch.setattr(gate, "by_scores", lambda *a: seen.append(1) or real(*a))
    p = photos.page(tag="none", page=5)
    assert (p["total"], p["page"], len(p["items"])) == (n, 5, view.PAGE)
    assert len(seen) == view.PAGE


def test_trying_again_says_when_no_model_has_to_look(photos):
    """Set aside by a later job, with every model done: nothing to queue."""
    photos.score(0, GOOD, {})
    photos.fail(0)
    photos.fail(1)
    f = photos.failed()
    assert (f["total"], f["unseen"]) == (2, 1)
    assert sorted(i["looked"] for i in f["reasons"][0]["list"]) == [False, True]
    body = {"instance": "main", "items": [photos.ids[0]]}
    r = photos.web.post("/api/photos/failed/retry", json=body)
    assert r.json() == {"items": 1, "looks": 0, "jobs": []}
    row = photos.conn.execute("SELECT status FROM assets WHERE asset_id = ?", (photos.ids[0],))
    assert row.fetchone()["status"] == "new"  # so the next run takes it along


# -- the worker's thread -------------------------------------------------------------------


def _until(ok) -> None:  # noqa: ANN001
    end = time.monotonic() + 10
    while not ok():
        assert time.monotonic() < end
        time.sleep(0.01)


def test_the_thread_outlives_any_fault_and_says_so(photos, monkeypatch, logbuf):
    monkeypatch.setattr(keeper, "FAULT_S", 0.01)
    photos.score(0, GOOD, {})
    real, calls = index.Indexer.step, []

    def step(self):  # noqa: ANN001, ANN202
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError(CANARY)
        return real(self)

    monkeypatch.setattr(index.Indexer, "step", step)
    stop = keeper.start(photos.cfg, photos.factory)
    try:
        _until(lambda: photos.conn.execute("SELECT COUNT(*) FROM photo_items").fetchone()[0])
    finally:
        stop.set()
    assert "photos.failed" in logbuf.getvalue() and CANARY not in logbuf.getvalue()


def test_no_picture_is_fetched_before_the_old_ones_are_gone(photos, monkeypatch):
    monkeypatch.setattr(keeper, "FAULT_S", 0.01)
    photos.score(0, GOOD, {})
    photos.work()
    photos.ask(0)
    photos.work()
    old = photos.files()
    assert len(old) == 1
    order: list[str] = []
    real_connect, real_forget, real_step = keeper.connect, pics.forget_all, Keeper.step

    def connect(path):  # noqa: ANN001, ANN202
        order.append("connect")
        if order.count("connect") == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(path)

    def forget(conn, cfg):  # noqa: ANN001, ANN202
        order.append("forget")
        if order.count("forget") == 1:
            raise sqlite3.OperationalError("database is locked")
        real_forget(conn, cfg)

    def step(self):  # noqa: ANN001, ANN202
        order.append("step")
        return real_step(self)

    monkeypatch.setattr(keeper, "connect", connect)
    monkeypatch.setattr(pics, "forget_all", forget)
    monkeypatch.setattr(Keeper, "step", step)
    stop = keeper.start(photos.cfg, photos.factory)
    try:
        _until(lambda: "step" in order)
    finally:
        stop.set()
    assert order[:5] == ["connect", "connect", "forget", "connect", "forget"]
    assert not old[0].exists()


def test_a_server_that_is_down_does_not_hold_up_the_rest(photos):
    photos.score(0, GOOD, {})
    photos.work()
    photos.ask(0)
    real, photos.keeper.factory = photos.keeper.factory, None
    down = []

    def factory(cfg, name):  # noqa: ANN001, ANN202
        down.append(name)
        raise OSError("no route")

    photos.keeper.factory = factory
    photos.score(1, GOOD, {})
    photos.work()
    assert down == ["main"]  # asked once, not in a loop
    assert photos.conn.execute("SELECT COUNT(*) FROM photo_items").fetchone()[0] == 2
    photos.keeper.factory = real
    photos.work()
    assert len(photos.files()) == 1
