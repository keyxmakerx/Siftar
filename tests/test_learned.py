"""Learned tags (teach by example): checks, learning, the tag plan, safety, undo.

Everything is generated and safe for work. Pictures are flat colour blocks:
the examples are warm-coloured, the other items any colour. A pretend Immich
machine-learning service turns a picture into a small "embedding" from its
colours, so the probe has something real to learn. No real photos, no real
embeddings, no real model.
"""

from __future__ import annotations

import io
import json
import random
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image
from starlette.testclient import TestClient

from siftar import autotag
from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.health import BreakerConfig, CircuitBreaker
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobState, job_row
from siftar.learned import embed, probe
from siftar.learned import job as ljob
from siftar.learned import store as lstore
from siftar.ledger import Action
from siftar.rails import PauseReason
from siftar.routing.clip import MlClient
from siftar.tagging import runaway, scores
from siftar.tagging.job import DryRunRequired, run_tag_job
from siftar.testing.mock_immich import CANARY, USER_TAG, MockImmich
from siftar.undo import run_undo

ML_URL = "http://immich-machine-learning:3003"
ADMIN = "a" * 24
AUTH = {"authorization": f"Bearer {ADMIN}"}
MODEL = "example-tagger"
MAPPING = """
[[labels]]
model = "example-tagger"
label = "sky"
tag = "Scene/Sky"
"""
N = 120
N_EXAMPLES = 30
# The operator's own tag and learned tag name carry the canary: they must
# never reach a log line, a report or an audit row.
SOURCE = f"{CANARY}/Kites"
NAME = "Canary7f3a9e Kites"
KITES_TAG = "7a6a0000-0000-4000-8000-00000000bbbb"
ALBUM = "a1b00000-0000-4000-8000-00000000bbbb"


def _jpeg(rgb: tuple[int, int, int], spot: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (160, 120), rgb)
    img.paste(spot, (0, 0, 80, 60))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def make_immich(n: int = N, n_examples: int = N_EXAMPLES) -> MockImmich:
    immich = MockImmich(n_images=n)
    rng = random.Random(7)
    immich.tags[KITES_TAG] = {"id": KITES_TAG, "name": "Kites", "value": SOURCE, "parentId": None}
    ids = immich.asset_ids()
    for i, aid in enumerate(ids):
        if i < n_examples:
            # Warm pictures with a sky-blue corner.
            base = (200 + rng.randint(0, 55), 60 + rng.randint(0, 40), 40 + rng.randint(0, 40))
            spot = (60 + rng.randint(0, 40), 150 + rng.randint(0, 40), 220 + rng.randint(0, 35))
            immich._by_id[aid]["tags"].append({"id": KITES_TAG})
        else:
            base = (rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255))
            spot = tuple(max(0, min(255, c + rng.randint(-30, 30))) for c in base)
        immich.previews[aid] = _jpeg(base, spot)  # type: ignore[arg-type]
    immich.albums[ALBUM] = {"id": ALBUM, "albumName": f"{CANARY} trip", "assets": set(ids[:25])}
    return immich


class ColourML:
    """Immich's ML service, pretend: an embedding from the picture's colours."""

    def __init__(self) -> None:
        self.image_calls = 0
        self.up = True

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ping":
            return httpx.Response(200 if self.up else 503, text="pong")
        if not self.up:
            return httpx.Response(503)
        body = request.content
        assert b'"visual"' in body
        self.image_calls += 1
        start = body.index(b"\xff\xd8")
        end = body.rindex(b"\xff\xd9") + 2
        img = Image.open(io.BytesIO(body[start:end])).convert("RGB").resize((4, 4))
        a = np.asarray(img, dtype=np.float64).reshape(-1, 3) / 255.0
        vec = np.concatenate([a.mean(axis=0), a[:8].mean(axis=0), a[8:].mean(axis=0), [0.3]])
        return httpx.Response(200, json={"clip": json.dumps(vec.tolist())})

    def client(self, breaker) -> MlClient:  # noqa: ANN001
        return MlClient(ML_URL, "ViT-B-32__openai", breaker, transport=self.transport)


class Env:
    def __init__(self, cfg, conn, breaker, clock, tmp_path, immich) -> None:  # noqa: ANN001
        self.cfg, self.conn, self.breaker, self.clock, self.immich = (
            cfg,
            conn,
            breaker,
            clock,
            immich,
        )
        self.ml = ColourML()
        # Its own breaker, as in real use (Immich and its ML service fail apart).
        self.ml_breaker = CircuitBreaker(
            "main-ml", BreakerConfig(consecutive_failures=5, cooldown_s=300), clock=clock
        )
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

    def factory(self):  # noqa: ANN201
        return lambda cfg, name: make_client(
            cfg, cfg.instance(name), breaker=self.breaker, transport=self.immich.transport
        )

    def score_model(self, idx=None, sc=None) -> None:  # noqa: ANN001
        with tx(self.conn):
            for i in idx if idx is not None else range(len(self.ids)):
                scores.put(self.conn, "main", self.ids[i], MODEL, "1.0.0", sc or {"sky": 0.1})

    def new(self, name: str = NAME, kind: str = "tag", source: str = SOURCE) -> int:
        return lstore.create(self.conn, "main", name, kind, source, "Siftar")

    def check(self) -> None:
        ljob.run_checks(self.conn, self.cfg, self.factory())

    def learn(self, lid: int, step: str = "train"):  # noqa: ANN201
        jid = ljob.queue(self.conn, lid, step)
        return ljob.run_learn_job(
            self.conn,
            self.cfg,
            "main",
            self.client,
            jid,
            ml=self.ml.client(self.ml_breaker),
            sleep=self.clock.sleep,
            clock=self.clock,
        )

    def ready(self) -> int:
        """A learned tag, checked, learned and switched on."""
        lid = self.new()
        self.check()
        _, res = self.learn(lid)
        assert res.state is JobState.DONE
        lstore.switch(self.conn, lid, 1, actor="test")
        return lid

    def tag(self, live: bool, **kw):  # noqa: ANN201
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

    def custom(self) -> set[int]:
        out = set()
        for i, aid in enumerate(self.ids):
            if any(t.startswith("Siftar/Custom/") for t in self.immich.tag_values(aid)):
                out.add(i)
        return out


def _cfg(cfg: Config, **rails) -> Config:
    raw = cfg.model_dump(mode="json")
    raw["siftar"]["batch_size"] = 16
    raw["video"] = {"enabled": False}
    raw["instances"][0]["ml_url"] = ML_URL
    raw["rails"].update(rails)
    return Config.model_validate(raw)


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    e = Env(_cfg(cfg), conn, breaker, clock, tmp_path, make_immich())
    yield e
    e.client.close()


# -- the probe ------------------------------------------------------------------------


def test_probe_learns_and_reports_held_out_counts():
    rng = np.random.default_rng(3)
    c = rng.normal(size=32)
    x = np.vstack([rng.normal(size=(40, 32)) + 0.8 * c, rng.normal(size=(300, 32))])
    y = np.r_[np.ones(40), np.zeros(300)]
    out = probe.learn(x, y)
    st = next(s for s in out.steps if abs(s["at"] - out.threshold) < 1e-9)
    assert st["found"] + st["missed"] == 40 and st["wrong"] <= 300
    assert out.meets_target and probe.precision(st) >= probe.TARGET_PRECISION
    # The default is the lowest step that keeps precision on target.
    lower = [s for s in out.steps if s["at"] < out.threshold]
    assert all(not s["found"] or probe.precision(s) < probe.TARGET_PRECISION for s in lower)
    p2 = probe.Probe.from_bytes(out.probe.to_bytes())
    assert np.allclose(p2.scores(x[:5]), out.probe.scores(x[:5]), atol=1e-5)


def test_probe_says_when_it_cannot_reach_the_target():
    rng = np.random.default_rng(4)
    x = rng.normal(size=(200, 16))
    y = np.r_[np.ones(40), np.zeros(160)]  # labels unrelated to the data
    out = probe.learn(x, y)
    assert not out.meets_target


# -- names and checks ------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Kids", "teen pictures", "Little girl", "School Kindergarten"])
def test_names_that_suggest_a_minor_are_refused(env, name):
    with pytest.raises(lstore.LearnedRefused) as e:
        env.new(name=name)
    assert e.value.reason is lstore.Refused.NAME_SAFETY
    with pytest.raises(lstore.LearnedRefused) as e:
        env.new(name="Kites", source=f"Holidays/{name}")
    assert e.value.reason is lstore.Refused.SOURCE_SAFETY


def test_safety_refusal_has_no_setting():
    import inspect

    src = inspect.getsource(lstore.clean_name) + inspect.getsource(lstore.clean_source)
    assert "cfg" not in src and "config" not in src.lower()


@pytest.mark.parametrize("name", ["", "a/b", "x" * 80, "\x00bad"])
def test_bad_names_are_refused(env, name):
    with pytest.raises(lstore.LearnedRefused) as e:
        env.new(name=name)
    assert e.value.reason is lstore.Refused.NAME


def test_siftar_tags_cannot_be_examples_and_names_are_unique(env):
    with pytest.raises(lstore.LearnedRefused) as e:
        env.new(source="Siftar/Scene/Sky")
    assert e.value.reason is lstore.Refused.SOURCE_SIFTAR
    env.new()
    with pytest.raises(lstore.LearnedRefused) as e:
        env.new(name=NAME.upper())
    assert e.value.reason is lstore.Refused.NAME_TAKEN


def test_check_finds_tag_and_album_examples(env, logbuf):
    tag_id = env.new()
    album_id = env.new(name="Trip", kind="album", source=f"{CANARY} trip")
    missing = env.new(name="Missing", source="No/Such/Tag")
    env.check()
    t = lstore.row(env.conn, tag_id)
    assert (t["check_state"], t["source_id"], t["check_count"]) == ("passed", KITES_TAG, N_EXAMPLES)
    a = lstore.row(env.conn, album_id)
    assert (a["check_state"], a["source_id"], a["check_count"]) == ("passed", ALBUM, 25)
    m = lstore.row(env.conn, missing)
    assert (m["check_state"], m["check_code"]) == ("failed", "not_found")
    assert CANARY not in logbuf.getvalue()


def test_check_refuses_too_few_and_two_albums_of_one_name(env):
    env.immich.albums["a1b00000-0000-4000-8000-00000000cccc"] = {
        "id": "a1b00000-0000-4000-8000-00000000cccc",
        "albumName": f"{CANARY} trip",
        "assets": set(),
    }
    two = env.new(name="Trip", kind="album", source=f"{CANARY} trip")
    env.immich.tags["7a6a0000-0000-4000-8000-00000000dddd"] = {
        "id": "7a6a0000-0000-4000-8000-00000000dddd",
        "name": "few",
        "value": "Few",
        "parentId": None,
    }
    env.immich._by_id[env.ids[0]]["tags"].append({"id": "7a6a0000-0000-4000-8000-00000000dddd"})
    few = env.new(name="Few", source="Few")
    env.check()
    assert lstore.row(env.conn, two)["check_code"] == "ambiguous"
    assert lstore.row(env.conn, few)["check_code"] == "too_few"
    with pytest.raises(lstore.LearnedRefused) as e:
        ljob.queue(env.conn, few, "train")
    assert e.value.reason is lstore.Refused.NOT_CHECKED


# -- learning --------------------------------------------------------------------------


def test_learn_makes_a_version_with_held_out_counts_and_scores_everything(env, logbuf):
    lid = env.new()
    env.check()
    jid, res = env.learn(lid)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["examples_used"] == N_EXAMPLES and c["others_used"] == N - N_EXAMPLES
    assert c["versions_made"] == 1 and c["items_scored"] == N
    v = lstore.version_row(env.conn, lid, 1)
    curve = json.loads(v["curve"])
    st = next(s for s in curve["steps"] if abs(s["at"] - v["threshold"]) < 1e-9)
    assert st["found"] + st["missed"] == N_EXAMPLES
    assert st["found"] >= 20 and curve["meets_target"]
    # Each item was read once; scoring reused the cached embeddings.
    assert env.ml.image_calls == N
    assert env.conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == N
    # Nothing was written to Immich, and nothing is switched on yet.
    assert env.immich.writes == 0
    assert lstore.row(env.conn, lid)["active_version"] is None
    # Reports and logs hold counts only.
    counters = job_row(env.conn, jid)["counters"]
    assert CANARY not in counters and "Kites" not in counters
    assert CANARY not in logbuf.getvalue() and "Kites" not in logbuf.getvalue()


def test_learn_again_reuses_embeddings_and_score_job_only_scores_new_items(env):
    lid = env.new()
    env.check()
    env.learn(lid)
    calls = env.ml.image_calls
    _, res = env.learn(lid)
    assert res.state is JobState.DONE and env.ml.image_calls == calls
    assert res.report["embeddings_fetched"] == 0
    assert lstore.version_row(env.conn, lid, 2)["weights"] == 2
    lstore.switch(env.conn, lid, 2, actor="test")
    _, res = env.learn(lid, "score")
    assert res.report["items_scored"] == 0 and env.ml.image_calls == calls


def test_too_few_usable_examples_fails_with_a_count(env):
    lid = env.new()
    env.check()
    # The ML service can't read most examples.
    for aid in env.ids[:15]:
        env.immich.asset_status[aid] = 415
    jid, res = env.learn(lid)
    assert res.state is JobState.FAILED
    c = json.loads(job_row(env.conn, jid)["counters"])
    assert c["examples"] == 15
    assert not env.conn.execute("SELECT 1 FROM learned_versions").fetchone()


def test_ml_outage_pauses_and_resumes(env):
    lid = env.new()
    env.check()
    env.ml.up = False
    jid, res = env.learn(lid)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.BREAKER
    env.ml.up = True
    _, res = ljob.run_learn_job(
        env.conn,
        env.cfg,
        "main",
        env.client,
        jid,
        ml=env.ml.client(env.ml_breaker),
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    assert res.state is JobState.DONE
    assert lstore.version_row(env.conn, lid, 1)


# -- the tag plan ----------------------------------------------------------------------


def test_switched_on_tag_goes_through_dry_run_and_undo(env):
    env.score_model()
    lid = env.ready()
    _, dry = env.tag(False)
    assert dry.state is JobState.DONE and env.immich.writes == 0
    assert dry.report["tags_added"] > 0
    jid, live = env.tag(True)
    assert live.state is JobState.DONE
    got = env.custom()
    assert len(got & set(range(N_EXAMPLES))) >= 25  # finds the examples
    assert len(got - set(range(N_EXAMPLES))) <= 15  # and few others
    path = f"Siftar/Custom/{NAME}"
    assert env.immich.tag_id(path) is not None
    for aid in env.ids:
        assert USER_TAG["value"] in env.immich.tag_values(aid)
    # The operator's own tag is only read.
    assert all(
        any(t["id"] == KITES_TAG for t in env.immich._by_id[a]["tags"])
        for a in env.ids[:N_EXAMPLES]
    )
    # Undo takes the learned tag off again.
    run_undo(
        env.conn,
        env.cfg,
        "main",
        env.client,
        jid,
        live=True,
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    assert env.custom() == set()
    assert lid


def test_a_change_of_version_needs_a_new_dry_run(env):
    env.score_model()
    lid = env.ready()
    env.tag(False)
    env.tag(True)
    v = lstore.nudge(env.conn, lid, 0.95, actor="test")
    lstore.switch(env.conn, lid, v, actor="test")
    with pytest.raises(DryRunRequired):
        env.tag(True)
    # The stricter version shares the weights: nothing to score again.
    assert lstore.version_row(env.conn, lid, v)["weights"] == 1
    before = env.custom()
    env.tag(False)
    _, res = env.tag(True)
    if res.state is JobState.PAUSED:
        # Many of its tags would go: the shift check asks first, as for a model change.
        assert res.reason is PauseReason.SHIFT and env.custom() == before
        _, res = env.tag(True, force_shift=True)
    assert res.state is JobState.DONE
    assert env.custom() < before


def test_switch_off_removes_its_tags_on_the_next_run(env):
    env.score_model()
    lid = env.ready()
    env.tag(False)
    env.tag(True)
    assert env.custom()
    lstore.switch(env.conn, lid, None, actor="test")
    env.tag(False)
    _, res = env.tag(True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.SHIFT
    _, res = env.tag(True, force_shift=True)
    assert res.state is JobState.DONE
    assert env.custom() == set()


def test_no_learned_tag_before_the_safety_models_have_run(env):
    env.score_model(idx=range(N_EXAMPLES, N))  # the examples have no model scores yet
    env.ready()
    env.tag(False)
    _, res = env.tag(True)
    assert res.report["learned_held_for_safety"] >= 25
    assert not env.custom() & set(range(N_EXAMPLES))


def test_safety_flag_skips_the_item_entirely(env):
    env.score_model()
    env.score_model(idx=range(10), sc={"child": 0.6})
    env.ready()
    env.tag(False)
    _, res = env.tag(True)
    assert res.report["assets_safety_skipped"] == 10
    assert not env.custom() & set(range(10))


def test_items_held_for_text_safety_get_no_learned_tag(env):
    from siftar.tagging.safety import hold

    env.score_model()
    env.ready()
    with tx(env.conn):
        for aid in env.ids[:10]:
            hold(env.conn, "main", aid, "ocr")
    env.tag(False)
    _, res = env.tag(True)
    assert res.report["assets_safety_skipped"] == 10
    assert not env.custom() & set(range(10))
    assert env.custom() & set(range(10, N_EXAMPLES))  # the rest still get it


def test_learned_tags_are_never_exempt_from_the_runaway_tag_stop(
    cfg, conn, breaker, clock, tmp_path
):
    c = _cfg(cfg, same_tag_ratio=0.5, same_tag_min_assets=20, same_tag_exempt=["Custom"])
    e = Env(c, conn, breaker, clock, tmp_path, make_immich())
    try:
        e.score_model()
        lid = e.ready()
        v = lstore.nudge(conn, lid, 0.05, actor="test")  # very loose: nearly everything
        lstore.switch(conn, lid, v, actor="test")
        jid, res = e.tag(False)
        assert res.state is JobState.DONE
        row = job_row(conn, jid)
        assert runaway.state(conn, row) == "ask"
        ((tag, _, _),) = runaway.found(row)["tags"]
        with tx(conn):
            runaway.answer(conn, row, tag, runaway.Answer.RIGHT)
        assert runaway.state(conn, row) == "right"
        # The answer was about that version: a looser one is asked about again.
        v = lstore.nudge(conn, lid, 0.1, actor="test")
        lstore.switch(conn, lid, v, actor="test")
        assert runaway.state(conn, row) == "ask"
    finally:
        e.client.close()


def test_switch_is_in_the_ledger_and_can_be_switched_back(env):
    lid = env.new()
    env.check()
    env.learn(lid)
    jid = lstore.switch(env.conn, lid, 1, actor="test")
    r = env.conn.execute("SELECT * FROM ledger WHERE job_id = ?", (jid,)).fetchone()
    assert r["action"] == Action.LEARNED_SWITCH.value and r["target"] == f"learned-{lid}"
    preview = lstore.undo_switch(env.conn, jid, live=False, actor="test")
    assert preview == {"learned": lid, "from": 1, "to": None, "live": False}
    assert lstore.row(env.conn, lid)["active_version"] == 1
    lstore.undo_switch(env.conn, jid, live=True, actor="test")
    assert lstore.row(env.conn, lid)["active_version"] is None
    with pytest.raises(lstore.LearnedRefused):
        lstore.undo_switch(env.conn, jid, live=True, actor="test")


def test_tag_new_uploads_waits_after_a_switch(env):
    env.score_model()
    raw = env.cfg.model_dump(mode="json")
    raw["tagging"]["mapping"] = str(env.mapping_path)
    env.cfg = Config.model_validate(raw)
    before = autotag.fingerprint(env.conn, env.cfg, "main")
    env.ready()
    after = autotag.fingerprint(env.conn, env.cfg, "main")
    assert before != after and before[1] == after[1]


def test_autotag_batch_scores_learned_tags_for_new_items(env, monkeypatch):
    env.score_model()
    lid = env.ready()
    with tx(env.conn):
        env.conn.execute("DELETE FROM scores WHERE model = ?", (f"learned-{lid}",))
        env.conn.execute("DELETE FROM embeddings")
    monkeypatch.setattr(embed, "ml_for", lambda cfg, inst: env.ml.client(env.ml_breaker))
    sc = autotag._learned(env.conn, env.cfg, "main", env.client)
    from siftar.safelog import Report

    rep = Report(JobKind.TAG)
    for aid in env.ids[:5]:
        sc.score(aid, rep)
    assert rep["items_scored"] == 5 and rep["embeddings_fetched"] == 5
    sc.emb.ml.close()


# -- embeddings ------------------------------------------------------------------------


def test_embeddings_go_with_the_clip_model_and_with_items_that_left(env):
    lid = env.new()
    env.check()
    env.learn(lid)
    # An item Immich no longer has: the next library check doesn't see it.
    gone = env.ids[-1]
    with tx(env.conn):
        env.conn.execute(
            "UPDATE assets SET seen_at = '2000-01-01T00:00:00+00:00' WHERE asset_id = ?", (gone,)
        )
    assert embed.tidy(env.conn, "main", env.cfg.routing.clip_model) == 1
    assert embed.tidy(env.conn, "main", "ViT-L-14__openai") == N - 1
    assert env.conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0


def test_removing_the_last_learned_tag_drops_its_embeddings(env):
    lid = env.new()
    env.check()
    env.learn(lid)
    lstore.switch(env.conn, lid, 1, actor="test")
    with pytest.raises(lstore.LearnedRefused):
        lstore.remove(env.conn, lid, actor="test")  # switch it off first
    lstore.switch(env.conn, lid, None, actor="test")
    lstore.remove(env.conn, lid, actor="test")
    for table in ("embeddings", "learned_versions", "learned_tags"):
        assert env.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0  # noqa: S608
    assert not env.conn.execute("SELECT 1 FROM scores WHERE model LIKE 'learned-%'").fetchone()


def test_audit_rows_never_hold_names(env):
    lid = env.ready()
    lstore.nudge(env.conn, lid, 0.5, actor="test")
    rows = env.conn.execute("SELECT action FROM audit").fetchall()
    assert rows and all(CANARY not in r["action"] and "Kites" not in r["action"] for r in rows)


# -- the worker and the web page -------------------------------------------------------


def test_worker_runs_a_learn_job(env, monkeypatch):
    from siftar import worker

    monkeypatch.setattr(ljob, "ml_for", lambda cfg, inst: env.ml.client(env.ml_breaker))
    lid = env.new()
    worker.tend_learned(env.conn, env.cfg, client_factory=env.factory())
    assert lstore.row(env.conn, lid)["check_state"] == "passed"
    jid = ljob.queue(env.conn, lid, "train")
    worker.run_one(
        env.conn, env.cfg, client_factory=env.factory(), sleep=env.clock.sleep, clock=env.clock
    )
    assert job_row(env.conn, jid)["state"] == "done"
    assert lstore.version_row(env.conn, lid, 1)


@pytest.fixture
def http(env):
    c = TestClient(create_app(env.cfg, admin_key=ADMIN))
    yield c
    c.close()


def test_api_flow(env, http, monkeypatch):
    r = http.post(
        "/api/learned",
        json={"instance": "main", "name": "Kids", "kind": "tag", "source": SOURCE},
        headers=AUTH,
    )
    assert r.status_code == 409 and r.json()["error"] == "name_safety"
    r = http.post(
        "/api/learned",
        json={"instance": "main", "name": NAME, "kind": "tag", "source": SOURCE},
        headers=AUTH,
    )
    assert r.status_code == 201
    lid = r.json()["id"]
    assert (
        http.post(f"/api/learned/{lid}/learn", json={}, headers=AUTH).json()["error"]
        == "learned_not_checked"
    )
    env.check()
    r = http.post(f"/api/learned/{lid}/learn", json={}, headers=AUTH)
    assert r.status_code == 201
    jid = r.json()["job"]
    ljob.run_learn_job(
        env.conn,
        env.cfg,
        "main",
        env.client,
        jid,
        ml=env.ml.client(env.ml_breaker),
        sleep=env.clock.sleep,
        clock=env.clock,
    )
    view = http.get("/api/learned", headers=AUTH).json()
    t = view["learned"][0]
    assert t["name"] == NAME and t["versions"][0]["current_clip"] and t["items_scored"] == N
    assert t["library_items"] == N and view["servers"]["main"]["ml"]
    r = http.post(f"/api/learned/{lid}/switch", json={"version": 1}, headers=AUTH)
    assert r.status_code == 201
    switch_job = r.json()["job"]
    r = http.post(f"/api/learned/{lid}/threshold", json={"at": 0.9}, headers=AUTH)
    assert r.status_code == 201 and r.json()["version"] == 2 and r.json()["job"]
    assert (
        http.post(f"/api/learned/{lid}/threshold", json={"at": 0.91}, headers=AUTH).json()["error"]
        == "threshold_step"
    )
    # Switching back goes through the usual undo, with a preview first.
    r = http.post(f"/api/jobs/{r.json()['job']}/undo", json={"live": False}, headers=AUTH)
    assert r.status_code == 200 and r.json()["to"] == 1
    assert (
        http.post(f"/api/learned/{lid}/remove", json={}, headers=AUTH).json()["error"]
        == "learned_busy"
    )
    assert switch_job


def test_web_page_has_the_screen_and_its_words():
    js = (Path(__file__).parent.parent / "src/siftar/web/app.js").read_text()
    assert "SCREENS.learned" in js and '"learned", "Your own tags"' in js
    for code in [r.value for r in lstore.Refused] + ["clip_changed", "ml_missing"]:
        assert f"{code}:" in js, code


def test_no_safety_model_at_all_holds_every_learned_tag(env, monkeypatch):
    from siftar.tagging import job as tjob

    env.score_model()
    env.ready()
    # No model in use knows any child-safety label: fail closed.
    monkeypatch.setattr(tjob, "safety_models", lambda cfg, versions: frozenset())
    _, dry = env.tag(False)
    assert dry.report["learned_held_for_safety"] >= 25
    _, res = env.tag(True)
    assert res.state is JobState.DONE and env.custom() == set()


def test_precision_is_judged_on_the_whole_library_for_a_rare_tag():
    # 1 wrong pick in 150 sampled others looks fine, but the library has
    # 50,000 others: about 333 wrong tags against 30 right ones.
    step = {"at": 0.5, "found": 30, "missed": 0, "wrong": 1}
    assert probe.precision(step) > 0.9
    assert probe.precision(step, 150, 50_000) < 0.1
    steps = [step, {"at": 0.9, "found": 25, "missed": 5, "wrong": 0}]
    assert probe.default_threshold(steps) == (0.5, True)
    assert probe.default_threshold(steps, 150, 50_000) == (0.9, True)
    # A rare class end to end: the default moves stricter as the library grows.
    rng = np.random.default_rng(5)
    c = rng.normal(size=16)
    x = np.vstack([rng.normal(size=(30, 16)) + 0.9 * c, rng.normal(size=(150, 16))])
    y = np.r_[np.ones(30), np.zeros(150)]
    small = probe.learn(x, y, library_others=150)
    big = probe.learn(x, y, library_others=50_000)
    assert big.threshold >= small.threshold
    assert big.steps == small.steps  # the stored counts stay the raw held-out ones


def test_view_says_when_no_safety_model_is_set(env, http):
    view = http.get("/api/learned", headers=AUTH).json()
    assert view["servers"]["main"]["safety_model"] is False
