"""Piles of look-alike photos without tags: which photos are taken, the safety
checks, grouping, looking, naming, and what is kept.

Generated colour blocks and a pretend machine-learning service that gives each
photo a made-up vector. No real photos and no real model.
"""

from __future__ import annotations

import datetime as dt
import json

import httpx
import numpy as np
import pytest
from starlette.testclient import TestClient
from test_check import SEES
from test_learned import ADMIN, ML_URL, MODEL, NAME
from test_teach import ALBUM, TEnv

from siftar import carry_on, effort, worker
from siftar.api.app import create_app
from siftar.check import pictures
from siftar.db import tx, utcnow
from siftar.jobs import JobKind, JobMode, JobState, ask_stop, create_job, job_row
from siftar.learned import answers, find, group, piles
from siftar.learned import job as ljob
from siftar.learned import store as lstore
from siftar.learned.answers import AnswersRefused
from siftar.leave import store as leave
from siftar.leave.store import Kind
from siftar.routing.clip import MlClient, reencode
from siftar.tagging import scores
from siftar.tagging.job import DryRunRequired
from siftar.testing.mock_immich import CANARY

RED, BLUE = range(0, 30), range(30, 54)  # two piles; the rest are all different
DIM = 256
ASK = {"step": "ask", "round": 1}


class PileML:
    """Immich's ML service, pretend: a made-up vector for each photo it knows."""

    def __init__(self, vectors: dict[bytes, np.ndarray]) -> None:
        self.vectors = vectors
        self.seen: list[bytes] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ping":
            return httpx.Response(200, text="pong")
        body = request.content
        raw = body[body.index(b"\xff\xd8") : body.rindex(b"\xff\xd9") + 2]
        self.seen.append(raw)
        return httpx.Response(200, json={"clip": json.dumps(self.vectors[raw].tolist())})

    def client(self, breaker) -> MlClient:  # noqa: ANN001
        return MlClient(
            ML_URL, "ViT-B-32__openai", breaker, transport=httpx.MockTransport(self._handle)
        )


def vectors(n: int, seed: int = 5) -> np.ndarray:
    """Like CLIP's: all share a direction, a pile shares another one."""
    rng = np.random.default_rng(seed)
    base, red, blue = np.eye(DIM)[:3] * 3
    x = base + rng.normal(size=(n, DIM)) * 0.12
    x[list(RED)] += red
    x[list(BLUE)] += blue
    return x


class PEnv(TEnv):
    def __init__(self, *a) -> None:  # noqa: ANN002
        super().__init__(*a)
        self.x = vectors(len(self.ids))
        by = {reencode(self.immich.previews[a]): self.x[i] for i, a in enumerate(self.ids)}
        assert len(by) == len(self.ids)
        self.at = {raw: i for i, raw in enumerate(by)}
        self.pml = PileML(by)
        with tx(self.conn):
            for a in self.ids:
                scores.put(self.conn, "main", a, SEES, "1.0.0", {"sky": 0.0, "child": 0.0})

    def run(self, jid: int):  # noqa: ANN201
        return find.run_piles_job(
            self.conn,
            self.cfg,
            "main",
            self.client,
            jid,
            ml=self.pml.client(self.ml_breaker),
            sleep=self.clock.sleep,
            clock=self.clock,
        )[1]

    def find(self, most: int = 0):  # noqa: ANN201
        res = self.run(piles.start(self.conn, self.cfg, "main", most))
        assert res.state is JobState.DONE
        return res

    def piles(self) -> list[dict]:
        return piles.view(self.conn, self.cfg, "main")["piles"]

    def members(self, pid: int, close: int = 0) -> set[int]:
        return {
            self.ids.index(r["asset_id"])
            for r in self.conn.execute(
                "SELECT asset_id FROM pile_items WHERE pile_id = ? AND close = ?", (pid, close)
            )
        }

    def asked_ml(self) -> set[int]:
        return {self.at[raw] for raw in self.pml.seen}

    def look(self, pid: int) -> int:
        rid, _ = piles.look(self.conn, self.cfg, pid)
        self.work()
        return rid

    def learn_named(self, jid: int):  # noqa: ANN201
        return ljob.run_learn_job(
            self.conn,
            self.cfg,
            "main",
            self.client,
            jid,
            ml=self.pml.client(self.ml_breaker),
            sleep=self.clock.sleep,
            clock=self.clock,
        )[1]

    def embeddings(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "_fs_type", lambda p: "tmpfs")
    e = PEnv(cfg, conn, breaker, clock, tmp_path)
    yield e
    e.client.close()


# -- grouping ----------------------------------------------------------------------------


def test_finds_the_piles_and_leaves_the_rest():
    x = vectors(300)
    out = group.find(x, group.usual(x[60:]))
    red, blue = (set(p.items) for p in out)
    # One that only just resembles its pile may stay out. A wrong one never gets in.
    assert red <= set(RED) and len(red) >= len(RED) - 1
    assert blue <= set(BLUE) and len(blue) >= len(BLUE) - 1
    assert group.find(x[60:], group.usual(x[60:])) == []


def test_a_burst_is_one_photo_and_its_copies_go_with_a_pile():
    x = vectors(300)
    burst = np.repeat(x[100:101], 40, axis=0)
    both = np.vstack([x, burst, np.repeat(x[:1], 5, axis=0)])
    out = group.find(both, group.usual(x[60:]))
    assert len(out) == 2
    assert set(out[0].items) == set(RED) | set(range(340, 345))
    assert out[0].different == len(RED)


def test_photos_that_were_not_compared_are_placed():
    x = vectors(300)
    mean = group.usual(x[60:])
    new = vectors(300, seed=9)
    found = group.find(x, mean)
    at, close = group.place(new, mean, found)
    red = set(np.flatnonzero(at == 0))
    assert red <= set(RED) and len(red) >= len(RED) / 3
    assert set(np.flatnonzero(at == 1)) <= set(BLUE)
    assert not close[60:].any()
    assert close[list(red), 0].all()


def test_comparing_can_be_stopped():
    class Stop(Exception):
        pass

    def pause() -> None:
        raise Stop

    with pytest.raises(Stop):
        group.find(vectors(100), np.zeros(DIM), pause=pause)


# -- which photos --------------------------------------------------------------------------


def test_the_piles_of_a_library(env):
    before = env.immich.writes
    res = env.find()
    assert env.immich.writes == before
    got = env.piles()
    assert [env.members(p["id"]) for p in got] == [set(RED), set(BLUE)]
    assert [(p["number"], p["photos"]) for p in got] == [(1, 30), (2, 24)]
    c = res.report.counts()
    assert c["piles_found"] == 2 and c["photos_without_tags"] == len(env.ids)


def test_only_photos_every_model_looked_at_and_none_tagged(env):
    with tx(env.conn):
        for i in (0, 1):
            scores.put(env.conn, "main", env.ids[i], MODEL, "1.0.0", {"sky": 0.9})
        for i in (2, 3, 4):
            env.conn.execute(
                "DELETE FROM scores WHERE asset_id = ? AND model = ?", (env.ids[i], MODEL)
            )
    env.find()
    v = piles.view(env.conn, env.cfg, "main")
    assert env.members(v["piles"][0]["id"]) == set(RED) - set(range(5))
    assert v["search"]["waiting"] == 3
    assert not env.asked_ml() & {2, 3, 4}


def test_at_most_two_tags_counts_photos_with_a_tag(env):
    with tx(env.conn):
        for i in RED:
            scores.put(env.conn, "main", env.ids[i], MODEL, "1.0.0", {"sky": 0.9})
    env.find()
    assert [env.members(p["id"]) for p in env.piles()] == [set(BLUE)]
    env.find(most=2)
    assert [env.members(p["id"]) for p in env.piles()] == [set(RED), set(BLUE)]


def stop_five(env) -> set[int]:
    """Flagged, held, not cleared, on the list, and someone under 18."""
    with tx(env.conn):
        scores.put(env.conn, "main", env.ids[0], SEES, "1.0.0", {"child": 0.5})
        env.conn.execute(
            "INSERT INTO safety_holds(instance, asset_id, source, at) VALUES ('main', ?, 'ocr', ?)",
            (env.ids[1], utcnow()),
        )
        env.conn.execute("DELETE FROM scores WHERE asset_id = ? AND model = ?", (env.ids[2], SEES))
    env.immich.albums[ALBUM] = {"id": ALBUM, "albumName": "x", "assets": {env.ids[3]}}
    leave.add(env.conn, "main", Kind.ALBUM, ALBUM, "Siftar")
    env.immich._by_id[env.ids[4]]["_people"] = [
        {"id": "p", "name": CANARY, "birthDate": "2020-01-01", "isHidden": False}
    ]
    return set(range(5))


def test_stopped_and_listed_photos_never_reach_the_picture_model_or_a_count(env):
    out = stop_five(env)
    res = env.find()
    assert not env.asked_ml() & out
    p = env.piles()[0]
    assert env.members(p["id"]) == set(RED) - out and p["photos"] == len(RED) - len(out)
    s = piles.view(env.conn, env.cfg, "main")["search"]
    assert s["photos"] == len(env.ids) - len(out)
    c = res.report.counts()
    # One number for everything the child-safety check kept back.
    assert c["pictures_kept_back_for_safety"] == 3 and c["assets_left_alone"] == 1


def test_a_photo_stopped_between_looking_and_grouping_is_left_out(env, monkeypatch):
    real = find._Search._group

    def late(self) -> None:  # noqa: ANN001
        with tx(env.conn):
            scores.put(env.conn, "main", env.ids[0], SEES, "1.0.0", {"child": 0.5})
        real(self)

    monkeypatch.setattr(find._Search, "_group", late)
    env.find()
    assert env.members(env.piles()[0]["id"]) == set(RED) - {0}


def test_no_safety_model_no_piles(env):
    with tx(env.conn):
        env.conn.execute("UPDATE models SET status = 'inactive' WHERE name = ?", (SEES,))
    env.find()
    v = piles.view(env.conn, env.cfg, "main")
    assert v["search"]["code"] == "no_safety_model" and not v["piles"]
    assert not env.pml.seen


def test_waits_when_the_list_cannot_be_read(env):
    leave.add(env.conn, "main", Kind.ALBUM, ALBUM, "Siftar")  # no such album
    res = env.run(piles.start(env.conn, env.cfg, "main", 0))
    assert res.state is JobState.PAUSED and res.reason.value == "leave_alone"
    assert not env.pml.seen


def test_photos_over_the_limit_are_placed_or_kept_close(env, monkeypatch):
    monkeypatch.setattr(group, "MAX_COMPARED", 100)
    env.find()
    v = piles.view(env.conn, env.cfg, "main")
    assert v["search"]["compared"] == 100 and v["search"]["photos"] == len(env.ids)
    p = v["piles"][0]["id"]
    near = env.members(p) | env.members(p, close=1)
    assert near <= set(RED) and len(near) >= len(RED) - 3


# -- stopping and going on -------------------------------------------------------------------


def _stop_after(env, monkeypatch, n: int) -> int:
    jid = piles.start(env.conn, env.cfg, "main", 0)
    real, seen = find._Search.work, []

    def work(self, a: str, batch: int) -> None:  # noqa: ANN001
        real(self, a, batch)
        seen.append(a)
        if len(seen) == n:
            with tx(env.conn):
                ask_stop(env.conn, jid)

    monkeypatch.setattr(find._Search, "work", work)
    assert env.run(jid).state is JobState.FAILED
    monkeypatch.setattr(find._Search, "work", real)
    return jid


@pytest.mark.parametrize(("level", "times"), [("full", 0), ("half", 1), ("quarter", 3)])
def test_comparing_rests_as_the_server_load_says(env, monkeypatch, level, times):
    jid = piles.start(env.conn, env.cfg, "main", 0)
    with tx(env.conn):
        effort.set_level(env.conn, effort.Effort(level))
    rested = []

    def busy(y, mean, *, pause, **kw):  # noqa: ANN001, ANN003, ANN202
        pause()
        for _ in range(3):
            env.clock.t += 8  # a block
            assert effort.TURN.locked() == (level != "full")
            began = env.clock()
            pause()
            rested.append(env.clock() - began)
        return []

    monkeypatch.setattr(group, "find", busy)
    assert env.run(jid).state is JobState.DONE
    assert rested == [8 * times] * 3
    assert not effort.TURN.locked()


def test_a_rest_while_comparing_can_be_stopped(env, monkeypatch):
    jid = piles.start(env.conn, env.cfg, "main", 0)
    with tx(env.conn):
        effort.set_level(env.conn, effort.Effort.QUARTER)
    real, began = env.clock.sleep, []

    def sleep(s: float) -> None:
        real(s)
        if began:  # in the rest after the block
            with tx(env.conn):
                ask_stop(env.conn, jid)

    def busy(y, mean, *, pause, **kw):  # noqa: ANN001, ANN003, ANN202
        env.clock.t += 60
        began.append(env.clock())
        pause()
        raise AssertionError("not stopped")

    monkeypatch.setattr(env.clock, "sleep", sleep)
    monkeypatch.setattr(group, "find", busy)
    assert env.run(jid).state is JobState.FAILED
    assert env.clock() - began[0] < 10  # of a rest of 180 seconds
    assert not effort.TURN.locked()


def test_a_stopped_search_goes_on_where_it_was(env, monkeypatch):
    jid = _stop_after(env, monkeypatch, 40)
    row = job_row(env.conn, jid)
    assert carry_on.refusal(env.conn, env.cfg, row) is None
    with tx(env.conn):
        carry_on.go_on(env.conn, row)
    assert carry_on.may_start(env.conn, env.cfg, job_row(env.conn, jid))
    assert env.run(jid).state is JobState.DONE
    assert len(env.pml.seen) == len(env.ids)  # none twice
    assert [env.members(p["id"]) for p in env.piles()] == [set(RED), set(BLUE)]


@pytest.mark.parametrize("what", ["models", "mapping", "list"])
def test_a_stopped_search_does_not_go_on_after_a_change(env, monkeypatch, what):
    jid = _stop_after(env, monkeypatch, 40)
    if what == "models":
        with tx(env.conn):
            env.conn.execute("UPDATE models SET version = '1.0.1' WHERE name = ?", (MODEL,))
    elif what == "mapping":
        env.mapping_path.write_text(env.mapping_path.read_text() + "\n# more\n")
    else:
        leave.add(env.conn, "main", Kind.ALBUM, ALBUM, "Siftar")
    assert carry_on.refusal(env.conn, env.cfg, job_row(env.conn, jid)) == "stopped_changed"


def test_one_search_at_a_time(env):
    piles.start(env.conn, env.cfg, "main", 0)
    with pytest.raises(AnswersRefused, match="piles_busy"):
        piles.start(env.conn, env.cfg, "main", 0)


def test_only_the_search_runs_next_to_models(env):
    find_job = job_row(env.conn, piles.start(env.conn, env.cfg, "main", 0))
    look = create_job(
        env.conn,
        JobKind.PILES,
        JobMode.DRY_RUN,
        instance="main",
        params=ASK,
    )
    assert worker._finds_piles(find_job)
    assert not worker._finds_piles(job_row(env.conn, look))
    # Two searches are the same work, whatever the server; a model isn't.
    assert worker._works_as(find_job) == ("piles",)


# -- looking -----------------------------------------------------------------------------------


def test_looking_shows_a_few_from_typical_to_least(env):
    env.find()
    p = env.piles()[0]["id"]
    rid = env.look(p)
    ready = [env.ids.index(a) for a in env.items(rid, "ready")]
    order = [
        env.ids.index(r["asset_id"])
        for r in env.conn.execute(
            "SELECT asset_id FROM pile_items WHERE pile_id = ? AND close = 0 ORDER BY ord", (p,)
        )
    ]
    assert len(ready) == find.Look.ask and set(ready) <= set(RED)
    assert ready[0] == order[0] and [order.index(i) for i in ready] == sorted(
        order.index(i) for i in ready
    )
    q = env.web.get(f"/api/teach/rounds/{rid}/next").json()
    assert q["kind"] == "pile" and q["pile"]["number"] == 1 and q["ask"] is None
    assert env.web.get(f"/api/teach/items/{q['item']}/picture").status_code == 200


def test_the_gate_is_asked_when_picking_and_when_serving(env):
    env.find()
    p = env.piles()[0]["id"]
    first = env.conn.execute(
        "SELECT asset_id FROM pile_items WHERE pile_id = ? AND ord = 0 AND close = 0", (p,)
    ).fetchone()["asset_id"]
    with tx(env.conn):
        scores.put(env.conn, "main", first, SEES, "1.0.0", {"child": 0.5})
    rid = env.look(p)
    assert first not in env.items(rid, "ready", "wait")
    q = env.web.get(f"/api/teach/rounds/{rid}/next").json()
    url = f"/api/teach/items/{q['item']}/picture"
    assert env.web.get(url).status_code == 200
    a = answers.item_row(env.conn, q["item"])["asset_id"]
    with tx(env.conn):
        env.conn.execute(
            "INSERT INTO safety_holds(instance, asset_id, source, at) VALUES ('main', ?, 'ocr', ?)",
            (a, utcnow()),
        )
    assert env.web.get(url).status_code == 404
    assert piles.about(env.conn, p)["photos"] == len(RED) - 1


def test_answers_about_a_pile_can_be_taken_back(env):
    env.find()
    p = env.piles()[0]["id"]
    rid = env.look(p)
    env.give(rid, lambda a: "no", most=2)
    assert piles.about(env.conn, p)["no"] == 2
    answers.back(env.conn, env.cfg, rid)
    assert piles.about(env.conn, p)["no"] == 1
    assert env.conn.execute("SELECT COUNT(*) FROM teach_answers").fetchone()[0] == 0


@pytest.mark.parametrize("what", ["models", "list"])
def test_old_piles_are_not_looked_at_or_named(env, what):
    env.find()
    p = env.piles()[0]["id"]
    if what == "models":
        with tx(env.conn):
            env.conn.execute("UPDATE models SET version = '1.0.1' WHERE name = ?", (MODEL,))
    else:
        leave.add(env.conn, "main", Kind.TAG, "Family", "Siftar")
    assert not piles.view(env.conn, env.cfg, "main")["current"]
    with pytest.raises(AnswersRefused, match="piles_old"):
        piles.look(env.conn, env.cfg, p)
    with pytest.raises(AnswersRefused, match="piles_old"):
        piles.name(env.conn, env.cfg, p, NAME, None)


def test_a_leftover_job_ends_quietly_when_its_round_is_gone(env):
    env.find()
    p = env.piles()[0]["id"]
    rid, jid = piles.look(env.conn, env.cfg, p)
    with tx(env.conn):
        env.conn.execute("DELETE FROM teach_rounds")
    env.work()
    assert job_row(env.conn, jid)["state"] == "done"
    # The same number again, but another job's round.
    rid2, jid2 = piles.look(env.conn, env.cfg, p)
    old = create_job(
        env.conn,
        JobKind.PILES,
        JobMode.DRY_RUN,
        instance="main",
        params={**ASK, "round": rid2},
    )
    assert env.run(old).state is JobState.DONE
    assert answers.round_row(env.conn, rid2)["state"] == "sampling"


# -- naming --------------------------------------------------------------------------------------


def named(env, said=lambda a: "yes") -> tuple[int, int, dict[str, str]]:  # noqa: ANN001
    env.find()
    p = env.piles()[0]["id"]
    got = env.give(env.look(p), said)
    lid, jid = piles.name(env.conn, env.cfg, p, NAME, None)
    return lid, jid, got


def test_a_named_pile_is_an_own_tag_with_its_photos_as_examples(env):
    n = iter(range(99))
    lid, jid, got = named(env, lambda a: "no" if next(n) % 4 == 0 else "yes")
    no = {a for a, v in got.items() if v == "no"}
    assert no
    t = lstore.row(env.conn, lid)
    assert (t["source_kind"], t["source_name"], t["check_state"]) == ("pile", "", "passed")
    # The no answers are the tag's now, and those photos aren't examples.
    assert answers.usable(env.conn, lid)[1] == no
    have = {
        r["asset_id"]
        for r in env.conn.execute("SELECT asset_id FROM learned_examples WHERE close = 0")
    }
    assert have == {env.ids[i] for i in RED} - no
    # The pile is gone, and nothing is on yet.
    assert [p["number"] for p in env.piles()] == [2]
    assert t["active_version"] is None
    assert env.learn_named(jid).state is JobState.DONE
    assert lstore.version_row(env.conn, lid, 1)["examples"] == len(have)
    with pytest.raises(DryRunRequired):
        env.tag(live=True)
    assert not env.custom()


def test_the_pile_is_never_learned_as_something_else(env, monkeypatch):
    seen = {}
    real = ljob._sample_others

    def spy(conn, inst, types, exclude, n, seed):  # noqa: ANN001, ANN202
        seen["not"] = exclude
        return real(conn, inst, types, exclude, n, seed)

    monkeypatch.setattr(ljob, "_sample_others", spy)
    env.find()
    p = env.piles()[0]["id"]
    with tx(env.conn):  # one that is close to the pile but not in it
        env.conn.execute(
            "INSERT INTO pile_items(pile_id, asset_id, ord, close) VALUES (?, ?, 99, 1)"
            " ON CONFLICT DO UPDATE SET close = 1",
            (p, env.ids[100]),
        )
    _, jid = piles.name(env.conn, env.cfg, p, NAME, None)
    # Stopped after naming: not an example any more, and not "something else".
    with tx(env.conn):
        scores.put(env.conn, "main", env.ids[5], SEES, "1.0.0", {"child": 0.5})
    env.learn_named(jid)
    assert {env.ids[i] for i in RED} | {env.ids[100]} <= seen["not"]
    v = env.conn.execute("SELECT examples FROM learned_versions").fetchone()
    assert v["examples"] == len(RED) - 1


def test_the_name_is_checked_like_any_other(env):
    env.find()
    p = env.piles()[0]["id"]
    for bad, why in (("a/b", "name_invalid"), ("teen", "name_safety")):
        r = env.web.post(f"/api/piles/{p}/name", json={"name": bad})
        assert r.status_code == 409 and r.json()["error"] == why
    r = env.web.post(f"/api/piles/{p}/name", json={"name": "Fine", "phrase": "a teen"})
    assert r.json()["error"] == "phrase_safety"
    assert env.conn.execute("SELECT COUNT(*) FROM learned_tags").fetchone()[0] == 0
    assert len(env.piles()) == 2


def test_too_few_photos_left_says_so_and_keeps_the_pile(env):
    env.find()
    p = env.piles()[1]["id"]
    with tx(env.conn):
        env.conn.execute(
            "UPDATE pile_items SET answer = 'no' WHERE pile_id = ? AND ord < 6 AND close = 0", (p,)
        )
    with pytest.raises(AnswersRefused, match="pile_too_few"):
        piles.name(env.conn, env.cfg, p, NAME, None)
    assert len(env.piles()) == 2
    assert env.conn.execute("SELECT COUNT(*) FROM learned_tags").fetchone()[0] == 0


def test_a_named_piles_photos_are_not_offered_again(env):
    named(env)
    env.find()
    assert [env.members(p["id"]) for p in env.piles()] == [set(BLUE)]


def test_a_pile_can_not_be_given_as_a_source(env):
    r = env.web.post(
        "/api/learned", json={"instance": "main", "name": "A", "kind": "pile", "source": "x"}
    )
    assert r.status_code == 422 or r.status_code == 400
    with pytest.raises(lstore.LearnedRefused):
        lstore.clean_source("pile", "x", "Siftar")


def test_checking_the_examples_of_a_named_pile_asks_immich_nothing(env):
    lid, _, _ = named(env)
    lstore.recheck(env.conn, lid)

    def none(cfg, name):  # noqa: ANN001, ANN202
        raise AssertionError("asked Immich")

    ljob.run_checks(env.conn, env.cfg, none)
    assert lstore.row(env.conn, lid)["check_state"] == "passed"


# -- what is kept ----------------------------------------------------------------------------------


def test_not_useful_is_not_offered_again_until_forgotten(env):
    env.find()
    piles.hide(env.conn, env.cfg, env.piles()[0]["id"])
    assert len(env.piles()) == 1
    env.find()
    assert [env.members(p["id"]) for p in env.piles()] == [set(BLUE)]
    piles.forget(env.conn, env.cfg, "main")
    env.find()
    assert len(env.piles()) == 2


def _age(env, days: int) -> None:
    then = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat(timespec="seconds")
    with tx(env.conn):
        env.conn.execute("UPDATE pile_searches SET at = ?", (then,))
        env.conn.execute("UPDATE jobs SET updated_at = ? WHERE kind = 'piles'", (then,))


def test_records_are_kept_for_thirty_days_or_while_a_tag_needs_them(env, monkeypatch):
    env.find()
    assert env.embeddings() == len(env.ids)
    _age(env, 29)
    piles.tidy(env.conn, env.cfg)
    assert env.embeddings() and len(env.piles()) == 2
    _age(env, 31)
    piles.tidy(env.conn, env.cfg)
    assert not env.embeddings() and not env.piles()
    # A stopped search counts from when it stopped.
    _stop_after(env, monkeypatch, 40)
    piles.tidy(env.conn, env.cfg)
    assert env.embeddings()
    _age(env, 31)
    piles.tidy(env.conn, env.cfg)
    assert not env.embeddings()


@pytest.mark.parametrize("state", ["stopped", "paused"])
def test_a_newer_search_does_not_keep_old_piles(env, monkeypatch, state):
    env.find()
    hidden = env.piles()[1]["id"]
    piles.hide(env.conn, env.cfg, hidden)
    jid = _stop_after(env, monkeypatch, 40)
    if state == "paused":
        with tx(env.conn):
            env.conn.execute("UPDATE jobs SET state = 'paused' WHERE id = ?", (jid,))
    begun = env.conn.execute("SELECT COUNT(*) FROM pile_candidates").fetchone()[0]
    assert begun and len(env.piles()) == 1
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=31)).isoformat(timespec="seconds")
    with tx(env.conn):
        env.conn.execute("UPDATE pile_searches SET at = ?", (old,))
    piles.tidy(env.conn, env.cfg)
    v = piles.view(env.conn, env.cfg, "main")
    assert not v["piles"] and v["search"] is None
    left = {r["pile_id"] for r in env.conn.execute("SELECT pile_id FROM pile_items")}
    assert left == {hidden}  # only what was marked as not useful
    # What the newer search has so far stays, and so do the records it needs.
    assert env.conn.execute("SELECT COUNT(*) FROM pile_candidates").fetchone()[0] == begun
    assert env.embeddings()


def test_an_own_tag_keeps_the_records_and_a_search_does_after_it(env):
    env.find()
    lid = env.new("Another")
    piles.forget(env.conn, env.cfg, "main")
    assert env.embeddings()
    env.find()
    lstore.remove(env.conn, lid, actor="test")
    assert env.embeddings()  # the search is still there
    piles.forget(env.conn, env.cfg, "main")
    assert not env.embeddings()


def test_removing_a_tag_made_from_a_pile_forgets_its_photos(env):
    lid, jid, _ = named(env)
    env.learn_named(jid)
    lstore.remove(env.conn, lid, actor="test")
    assert env.conn.execute("SELECT COUNT(*) FROM learned_examples").fetchone()[0] == 0


def test_photos_that_left_immich_go(env):
    env.find()
    with tx(env.conn):
        env.conn.execute(
            "UPDATE assets SET seen_at = '2000-01-01T00:00:00+00:00' WHERE asset_id = ?",
            (env.ids[0],),
        )
    piles.tidy(env.conn, env.cfg)
    assert 0 not in env.members(env.piles()[0]["id"])


# -- over the web, and privacy ------------------------------------------------------


def test_the_routes(env):
    r = env.web.post("/api/piles", json={"instance": "main"})
    assert r.status_code == 201
    v = env.web.get("/api/learned").json()["piles"]["main"]
    assert v["job"]["id"] == r.json()["job"] and v["search"] is None
    r2 = env.web.post("/api/piles/forget", json={"instance": "main"})
    assert r2.json()["error"] == "piles_busy"
    env.run(r.json()["job"])
    p = env.web.get("/api/learned").json()["piles"]["main"]["piles"][0]
    assert p["photos"] == 30 and p["open"] is None
    assert env.web.post("/api/piles", json={"instance": "main", "most": 5}).status_code >= 400
    assert env.web.post("/api/piles/999/hide", json={}).status_code == 404
    got = env.web.post(f"/api/piles/{p['id']}/look", json={}).json()
    env.work()
    v = env.web.get("/api/learned").json()["piles"]["main"]["piles"][0]
    assert v["open"]["id"] == got["round"] and v["open"]["state"] == "ready"
    ok = env.web.post(f"/api/piles/{p['id']}/name", json={"name": NAME})
    assert ok.status_code == 201
    assert not env.files()  # the round ended, its pictures are gone
    assert env.web.post("/api/piles/forget", json={"instance": "main"}).status_code == 200
    assert (
        TestClient(create_app(env.cfg, admin_key=ADMIN)).post("/api/piles", json={}).status_code
        == 401
    )


def test_nothing_private_in_logs_reports_or_audit(env, logbuf):
    lid, jid, _ = named(env)
    env.learn_named(jid)
    said = logbuf.getvalue()
    jobs = json.dumps([dict(r) for r in env.conn.execute("SELECT * FROM jobs")])
    audit = json.dumps([dict(r) for r in env.conn.execute("SELECT * FROM audit")])
    for text in (said, audit, jobs):
        assert CANARY not in text and NAME not in text
    for r in env.conn.execute("SELECT params, counters FROM jobs WHERE kind = 'piles'"):
        assert not any(a in r["params"] + (r["counters"] or "") for a in env.ids)
    assert not any(a in audit for a in env.ids)


def test_the_migration_keeps_tags_and_answers(tmp_path, monkeypatch):
    import siftar.db as db
    from siftar.db.schema import MIGRATIONS

    c = db.connect(tmp_path / "old.db")
    monkeypatch.setattr(db, "MIGRATIONS", MIGRATIONS[:28])
    monkeypatch.setattr(db, "SCHEMA_VERSION", 28)
    assert db.migrate(c) == 28
    now = utcnow()
    with tx(c):
        c.execute("INSERT INTO instances(id) VALUES ('main')")
        c.execute(
            "INSERT INTO learned_tags(id, instance, name, source_kind, source_name, check_state,"
            " created_at, updated_at) VALUES (1, 'main', 'One', 'tag', 'T', 'passed', ?, ?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO teach_answers(learned_id, instance, asset_id, answer, answered_at)"
            " VALUES (1, 'main', 'a', 'yes', ?)",
            (now,),
        )
    monkeypatch.undo()
    assert db.migrate(c) == len(MIGRATIONS) - 28
    assert [tuple(r) for r in c.execute("SELECT learned_id, answer FROM teach_answers")] == [
        (1, "yes")
    ]
    assert c.execute("SELECT source_name FROM learned_tags").fetchone()[0] == "T"
    assert not c.execute("PRAGMA foreign_key_check").fetchall()
    c.close()
