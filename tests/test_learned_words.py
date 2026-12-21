"""Tags from words: a learned tag's phrase seeds its probe.

Everything is generated and safe for work. The pretend ML service answers a
text request with a fixed vector near the warm, sky-cornered examples of
``test_learned``; numbers only, no real model. The phrase carries the canary:
it must never reach a log line, a report, job params or an audit row.
"""

from __future__ import annotations

import json

import httpx
import numpy as np
import pytest
from test_learned import ADMIN, AUTH, ML_URL, NAME, SOURCE, ColourML, Env, _cfg, make_immich

from siftar.api.app import create_app
from siftar.db import connect, migrate
from siftar.jobs import JobState, job_row
from siftar.learned import probe
from siftar.learned import store as lstore
from siftar.routing.clip import MlClient
from siftar.testing.mock_immich import CANARY

PHRASE = f"{CANARY} a red kite against a blue sky"
# Near the examples' colour embedding (warm overall, blue in the top corner).
TEXT_VEC = [0.75, 0.35, 0.3, 0.55, 0.5, 0.6, 0.85, 0.3, 0.25, 0.3]


class WordsML(ColourML):
    """ColourML that also answers text requests, and records what it was sent."""

    def __init__(self, text=None, status: int = 200) -> None:  # noqa: ANN001
        super().__init__()
        self.text = TEXT_VEC if text is None else text
        self.status = status
        self.texts: list[bytes] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/predict" and b'"textual"' in request.content:
            self.texts.append(request.content)
            if self.status != 200:
                return httpx.Response(self.status)
            return httpx.Response(200, json={"clip": json.dumps(self.text)})
        return super()._handle(request)

    def client(self, breaker) -> MlClient:  # noqa: ANN001
        return MlClient(ML_URL, "ViT-B-32__openai", breaker, transport=self.transport)


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    e = Env(_cfg(cfg), conn, breaker, clock, tmp_path, make_immich())
    e.ml = WordsML()
    yield e
    e.client.close()


def _new(env, phrase: str | None = PHRASE) -> int:  # noqa: ANN001
    return lstore.create(env.conn, "main", NAME, "tag", SOURCE, "Siftar", phrase)


# -- the maths --------------------------------------------------------------------------


def _unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def _auc(scores: np.ndarray, y: np.ndarray) -> float:
    pos, neg = scores[y > 0], scores[y == 0]
    return float((pos[:, None] > neg[None, :]).mean())


def _concept(rng: np.random.Generator, d: int = 128):  # noqa: ANN202
    c = _unit(rng.normal(size=d))
    gap = _unit(rng.normal(size=d))  # text and pictures sit apart in CLIP space

    def items(n: int, pos: bool) -> np.ndarray:
        return rng.normal(size=(n, d)) + (2.0 * c if pos else 0.0)

    t = _unit(c + 1.5 * gap + 0.5 * _unit(rng.normal(size=d)))
    return items, t


def test_the_starting_point_is_the_words_alone(monkeypatch):
    rng = np.random.default_rng(3)
    items, t = _concept(rng)
    x = np.vstack([items(40, True), items(200, False)])
    y = np.r_[np.ones(40), np.zeros(200)]
    a, b = probe.calibrate(x, y, t)
    assert a > 0
    # With no fitting steps, the probe is exactly the words' logistic on the cosine.
    monkeypatch.setattr(probe, "ITERS", 0)
    p = probe.fit(x, y, t)
    assert np.allclose(p.scores(x), probe.words_scores(x, t, (a, b)), atol=1e-9)


def test_words_help_when_examples_are_few():
    better = 0
    for s in range(5):
        rng = np.random.default_rng(10 + s)
        items, t = _concept(rng)
        x = np.vstack([items(20, True), items(200, False)])
        y = np.r_[np.ones(20), np.zeros(200)]
        xt = np.vstack([items(200, True), items(2000, False)])
        yt = np.r_[np.ones(200), np.zeros(2000)]
        plain = _auc(probe.fit(x, y).scores(xt), yt)
        seeded = _auc(probe.fit(x, y, t).scores(xt), yt)
        better += seeded > plain
    assert better >= 4


def test_words_that_point_away_add_nothing():
    rng = np.random.default_rng(5)
    items, t = _concept(rng)
    x = np.vstack([items(40, True), items(200, False)])
    y = np.r_[np.ones(40), np.zeros(200)]
    away = -_unit(np.mean(x[:40], axis=0))
    assert probe.calibrate(x, y, away) == (0.0, 0.0)
    a = probe.fit(x, y)
    b = probe.fit(x, y, away)
    assert np.allclose(a.w, b.w) and a.b == pytest.approx(b.b)


def test_learn_keeps_words_alone_counts_on_the_same_folds():
    rng = np.random.default_rng(8)
    items, t = _concept(rng)
    x = np.vstack([items(30, True), items(200, False)])
    y = np.r_[np.ones(30), np.zeros(200)]
    out = probe.learn(x, y, t=t)
    assert out.words is not None and len(out.words) == len(out.steps)
    assert all(w["found"] + w["missed"] == 30 for w in out.words)
    assert probe.learn(x, y).words is None


# -- the phrase -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase", ["kids flying kites", "a little girl on a beach", "Teen at school"]
)
def test_words_that_suggest_a_minor_are_refused(env, phrase):
    with pytest.raises(lstore.LearnedRefused) as e:
        _new(env, phrase)
    assert e.value.reason is lstore.Refused.PHRASE_SAFETY
    lid = _new(env, None)
    with pytest.raises(lstore.LearnedRefused) as e:
        lstore.set_phrase(env.conn, lid, phrase)
    assert e.value.reason is lstore.Refused.PHRASE_SAFETY
    assert lstore.row(env.conn, lid)["phrase"] is None


@pytest.mark.parametrize("phrase", ["a\x01kite", "k" * (lstore.PHRASE_MAX + 1)])
def test_bad_words_are_refused(env, phrase):
    with pytest.raises(lstore.LearnedRefused) as e:
        _new(env, phrase)
    assert e.value.reason is lstore.Refused.PHRASE


def test_words_are_tidied_and_blank_means_none():
    assert lstore.clean_phrase("  a   red\tkite \n") == "a red kite"
    assert lstore.clean_phrase("   ") is None
    assert lstore.clean_phrase(None) is None


# -- the learn job ----------------------------------------------------------------------


def test_learning_starts_from_the_words_and_never_shows_them(env, logbuf):
    lid = _new(env)
    env.check()
    jid, res = env.learn(lid)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["seeded_by_words"] == 1 and c["versions_made"] == 1
    # One text request per learn, with the words, to the server's own ML service.
    assert len(env.ml.texts) == 1 and PHRASE.encode() in env.ml.texts[0]
    v = lstore.version_row(env.conn, lid, 1)
    assert v["seeded"] == lstore.phrase_mark(PHRASE)
    curve = json.loads(v["curve"])
    assert len(curve["words"]) == len(curve["steps"])
    assert curve["meets_target"]
    # The words stay in the database: not in logs, reports, params or audit.
    row = job_row(env.conn, jid)
    for text in (row["counters"], row["params"], logbuf.getvalue()):
        assert CANARY not in text and "kite" not in text
    for r in env.conn.execute("SELECT * FROM audit"):
        assert all(CANARY not in str(x) for x in tuple(r))
    # The text embedding is not kept.
    assert env.conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == len(env.ids)


def test_no_words_means_no_text_request(env):
    lid = _new(env, None)
    env.check()
    _, res = env.learn(lid)
    assert res.state is JobState.DONE and not env.ml.texts
    v = lstore.version_row(env.conn, lid, 1)
    assert v["seeded"] is None and "words" not in json.loads(v["curve"])


@pytest.mark.parametrize("ml", [WordsML(status=400), WordsML(text=[0.1, 0.2, 0.3])])
def test_words_the_service_cannot_use_stop_the_job_with_nothing_made(env, ml):
    env.ml = ml
    lid = _new(env)
    env.check()
    jid, res = env.learn(lid)
    assert res.state is JobState.FAILED and len(ml.texts) >= 1
    assert job_row(env.conn, jid)["state"] == "failed"
    assert lstore._latest(env.conn, lid) is None
    assert env.immich.writes == 0


def test_changed_words_show_on_the_page_and_need_a_new_version(env):
    lid = _new(env)
    env.check()
    env.learn(lid)
    lstore.switch(env.conn, lid, 1, actor="test")
    fp = lstore.fingerprint(env.conn, "main")
    assert lstore.set_phrase(env.conn, lid, "a green kite in a grey sky")
    assert not lstore.set_phrase(env.conn, lid, " a green  kite in a grey sky ")
    # What is on stays on; the page says the words changed.
    assert lstore.row(env.conn, lid)["active_version"] == 1
    assert lstore.fingerprint(env.conn, "main") == fp
    (t,) = lstore.listing(env.conn)
    assert t["versions"][0]["seeded"] and t["versions"][0]["words_changed"]
    # A strictness change keeps the seeded mark of its weights.
    v2 = lstore.nudge(env.conn, lid, 0.9, actor="test")
    assert lstore.version_row(env.conn, lid, v2)["seeded"] == lstore.phrase_mark(PHRASE)
    # Learning again with the new words: a new version, and switching to it
    # changes the plan's fingerprint (so a new dry run is needed).
    _, res = env.learn(lid)
    assert res.state is JobState.DONE
    v3 = lstore._latest(env.conn, lid)
    assert lstore.version_row(env.conn, lid, v3)["seeded"] == lstore.phrase_mark(
        "a green kite in a grey sky"
    )
    lstore.switch(env.conn, lid, v3, actor="test")
    assert lstore.fingerprint(env.conn, "main") != fp
    # Clearing the words: the next learn has none.
    assert lstore.set_phrase(env.conn, lid, None)
    (t,) = lstore.listing(env.conn)
    assert t["phrase"] is None and t["versions"][-1]["words_changed"]


def test_words_cannot_change_while_learning(env):
    from siftar.learned import job as ljob

    lid = _new(env)
    env.check()
    ljob.queue(env.conn, lid, "train")
    with pytest.raises(lstore.LearnedRefused) as e:
        lstore.set_phrase(env.conn, lid, "a kite")
    assert e.value.reason is lstore.Refused.BUSY


def test_undo_of_switching_on_a_seeded_version(env):
    lid = _new(env)
    env.check()
    env.learn(lid)
    jid = lstore.switch(env.conn, lid, 1, actor="test")
    out = lstore.undo_switch(env.conn, jid, live=True, actor="test")
    assert out["to"] is None and lstore.row(env.conn, lid)["active_version"] is None


# -- the API ----------------------------------------------------------------------------


@pytest.fixture
def http(env):
    from starlette.testclient import TestClient

    c = TestClient(create_app(env.cfg, admin_key=ADMIN))
    yield c
    c.close()


def test_api_words(env, http, logbuf):
    r = http.post(
        "/api/learned",
        json={
            "instance": "main",
            "name": NAME,
            "kind": "tag",
            "source": SOURCE,
            "phrase": "children at a party",
        },
        headers=AUTH,
    )
    assert r.status_code == 409 and r.json()["error"] == "phrase_safety"
    r = http.post(
        "/api/learned",
        json={"instance": "main", "name": NAME, "kind": "tag", "source": SOURCE, "phrase": PHRASE},
        headers=AUTH,
    )
    assert r.status_code == 201
    lid = r.json()["id"]
    # Before it has learned, new words just wait for the first learn.
    r = http.post(f"/api/learned/{lid}/phrase", json={"phrase": "a kite"}, headers=AUTH)
    assert r.status_code == 200 and r.json() == {"id": lid, "changed": True, "job": None}
    env.check()
    env.learn(lid)
    # After it has learned, new words queue a learn at once (a new version).
    r = http.post(f"/api/learned/{lid}/phrase", json={"phrase": PHRASE}, headers=AUTH)
    jid = r.json()["job"]
    assert r.status_code == 200 and jid
    assert CANARY not in job_row(env.conn, jid)["params"]
    view = http.get("/api/learned", headers=AUTH).json()
    assert view["learned"][0]["phrase"] == PHRASE and view["phrase_max"] == lstore.PHRASE_MAX
    assert CANARY not in logbuf.getvalue()


def test_web_page_has_the_words():
    from pathlib import Path

    js = (Path(__file__).parent.parent / "src/siftar/web/app.js").read_text()
    for s in ("phrase_invalid:", "phrase_safety:", "seeded_by_words:", "learned/${t.id}/phrase"):
        assert s in js, s
    assert "smart search" in js


# -- the database -----------------------------------------------------------------------


def test_upgrade_from_14_keeps_learned_tags(tmp_path):
    from siftar.db import schema

    path = tmp_path / "old.db"
    c = connect(path)
    for i, script in enumerate(schema.MIGRATIONS[:14], start=1):
        for stmt in [s.strip() for s in script.split(";") if s.strip()]:
            c.execute(stmt)
        c.execute(f"PRAGMA user_version = {i}")
    c.commit()
    assert migrate(c) == len(schema.MIGRATIONS) - 14
    cols = {r[1] for r in c.execute("PRAGMA table_info(learned_tags)")}
    assert "phrase" in cols
    cols = {r[1] for r in c.execute("PRAGMA table_info(learned_versions)")}
    assert "seeded" in cols
    c.close()
