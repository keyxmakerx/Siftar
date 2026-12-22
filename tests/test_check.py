"""The accuracy check: sampling, estimates, the safety gate, pictures, answers.

Everything is generated and safe for work: pictures are flat colour blocks, a
made-up model has made-up labels, plus one with a word on the minor-safety
list. No real photos and no real model.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import random
from collections import Counter
from pathlib import Path

import pytest
from PIL import Image
from starlette.testclient import TestClient

from siftar.api.app import create_app
from siftar.auth import store as auth_store
from siftar.check import gate, pictures, store
from siftar.check import job as cjob
from siftar.check.sample import Reservoir, Source, advise, draw_tag, rate
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.describe import state as dstate
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobMode, JobState, create_job, job_row
from siftar.judge import questions
from siftar.judge import state as jstate
from siftar.models import store as model_store
from siftar.models.catalogue import CATALOGUE_DIR
from siftar.models.manifest import Manifest, dump_manifest, load_manifest
from siftar.models.store import ModelStore
from siftar.rails import PAUSE_KV
from siftar.tagging import layer as tag_layer
from siftar.tagging import safety, scores
from siftar.tagging.job import model_versions
from siftar.tagging.vocab import load_mapping
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.worker import run_one, tend_check

ADMIN = "a" * 24
AUTH = {"authorization": f"Bearer {ADMIN}"}
SEES = "example-tagger"  # carries a label on the safety list
OTHER = "example-second"  # doesn't
TAG = f"Scene/{CANARY}"  # the tag carries the canary: never in a log or report
SKY = "Scene/Sky"
MAPPING = f"""
[families.Scene]
threshold = 0.5

[[labels]]
model = "{SEES}"
label = "beach"
tag = "{TAG}"

[[labels]]
model = "{SEES}"
label = "sky"
tag = "{SKY}"

[[labels]]
model = "{OTHER}"
label = "seaside"
tag = "{TAG}"
threshold = 0.4
"""


def install(root: Path, name: str, labels: list[str]) -> None:
    ms = ModelStore(root)
    ms.ensure()
    raw = {
        "name": name,
        "version": "1.0.0",
        "task": "tag",
        "format": "onnx",
        "output": "multilabel",
        "license": "MIT",
        "source": {"repo": "example-org/example", "revision": "0" * 40},
        "files": [
            {"path": "model.onnx", "role": "model"},
            {"path": "labels.txt", "role": "labels"},
        ],
        "input": {"size": 16},
    }
    d = ms.final_dir(Manifest.model_validate(raw))
    d.mkdir(parents=True, exist_ok=True)
    (d / "model.onnx").write_bytes(b"not used here")
    (d / "labels.txt").write_text("\n".join(labels) + "\n")
    for f in raw["files"]:
        data = (d / f["path"]).read_bytes()
        f |= {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    m = Manifest.model_validate(raw)
    ms.manifest_path(name, "1.0.0").write_text(dump_manifest(m))


class Env:
    def __init__(self, cfg, conn, breaker, clock, tmp_path, n) -> None:  # noqa: ANN001
        raw = cfg.model_dump(mode="json")
        self.folder = tmp_path / "ram"
        self.folder.mkdir()
        raw["models"]["dir"] = str(tmp_path / "models")
        raw["siftar"]["batch_size"] = 16
        raw["tagging"]["mapping"] = str(tmp_path / "mapping.toml")
        raw["check"] = {"pictures_dir": str(self.folder)}
        self.cfg = Config.model_validate(raw)
        self.cfg.tagging.mapping.write_text(MAPPING)
        self.conn, self.breaker, self.clock = conn, breaker, clock
        self.immich = MockImmich(n_images=n, n_videos=2)
        install(self.cfg.models.dir, SEES, ["beach", "sky", "child"])
        install(self.cfg.models.dir, OTHER, ["seaside"])
        with self.client() as c:
            run_inventory(conn, self.cfg, "main", c, sleep=clock.sleep, clock=clock)
        with tx(conn):
            for m in (SEES, OTHER):
                conn.execute(
                    "INSERT INTO models(name, version, files, source, status, updated_at)"
                    " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
                    (m, utcnow()),
                )
        self.ids = self.immich.asset_ids()[:n]
        self.web = TestClient(create_app(self.cfg, admin_key=ADMIN), headers=AUTH)

    def client(self):  # noqa: ANN201
        return self.factory(self.cfg, "main")

    def factory(self, cfg, name):  # noqa: ANN001, ANN201
        return make_client(
            cfg, cfg.instance(name), breaker=self.breaker, transport=self.immich.transport
        )

    def score(self, i: int, sees: dict | None = None, other: dict | None = None) -> None:
        with tx(self.conn):
            for model, sc in ((SEES, sees), (OTHER, other)):
                if sc is not None:
                    scores.put(self.conn, "main", self.ids[i], model, "1.0.0", sc)

    def score_all(self) -> None:
        for i in range(len(self.ids)):
            self.score(i, {"beach": 0.9, "sky": 0.1}, {"seaside": 0.1})

    def run(self) -> int | None:
        jid = run_one(
            self.conn,
            self.cfg,
            client_factory=self.factory,
            sleep=self.clock.sleep,
            clock=self.clock,
        )
        tend_check(self.conn, self.cfg)
        return jid

    def start(self, kind: str = "quick", tag: str | None = None) -> int:
        rid, _ = store.start(self.conn, self.cfg, "main", kind, tag)
        self.run()
        return rid

    def answer_all(self, rid: int, fn=lambda item: "yes") -> int:  # noqa: ANN001
        n = 0
        while (q := store.next_item(self.conn, self.cfg, rid))["state"] == "ask":
            store.answer(self.conn, self.cfg, q["item"], fn(store.item_row(self.conn, q["item"])))
            n += 1
        assert q["state"] == "closed"
        return n

    def view(self) -> dict:
        return store.view(self.conn, self.cfg, "main")

    def files(self) -> list[Path]:
        return list(self.folder.iterdir())

    def items(self, rid: int) -> list:
        return self.conn.execute(
            "SELECT * FROM check_items WHERE round_id = ? ORDER BY ord", (rid,)
        ).fetchall()


@pytest.fixture
def ram(monkeypatch):
    """The test folder isn't a RAM disk; say it is (test_only_a_ram_disk checks the real thing)."""
    monkeypatch.setattr(pictures, "_fs_type", lambda p: "tmpfs")


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path, ram):
    return Env(cfg, conn, breaker, clock, tmp_path, 40)


# -- sampling and figures --------------------------------------------------------------


def test_reservoir_draws_every_item_equally_often():
    hits: Counter[int] = Counter()
    for seed in range(3000):
        r = Reservoir(5, random.Random(seed))
        for i in range(20):
            r.add(i)
        got = r.draw()
        assert len(set(got)) == 5 and r.seen == 20
        hits.update(got)
    assert all(abs(hits[i] / 3000 - 0.25) < 0.04 for i in range(20))


def test_rate_matches_the_known_wilson_range():
    r = rate([(i < 82, 1.0) for i in range(100)])
    assert (r.yes, r.answered, round(r.low * 100), round(r.high * 100)) == (82, 100, 73, 88)
    assert rate([]) is None
    # Unequal weights make the range wider, never narrower.
    w = rate([(i < 82, 1.0 + (i % 5)) for i in range(100)])
    assert w.high - w.low > r.high - r.low


def test_tag_round_estimates_a_known_library_without_bias():
    """A made-up library where the truth is known: right more often at high
    scores, two models that overlap. The weighted estimate must centre on it."""
    rng = random.Random(1)
    truth: dict[str, bool] = {}
    a, b = Source("a", "x", 0.5), Source("b", "y", 0.4)
    for i in range(4000):
        s = rng.random()
        truth[str(i)] = rng.random() < s
        if s > 0.35:
            a.scored.append((s, str(i)))
        t = min(1.0, max(0.0, s + rng.uniform(-0.3, 0.3)))
        if t > 0.25:
            b.scored.append((t, str(i)))
    for k, src in enumerate((a, b)):
        over = [x for s, x in src.scored if s >= src.at]
        real = sum(truth[x] for x in over) / len(over)
        est, covered = [], 0
        for seed in range(300):
            got = draw_tag([a, b], random.Random(seed))
            r = rate((truth[d.asset_id], d.weight) for d in got if d.scores.get(k, 0.0) >= src.at)
            est.append(r.share)
            covered += r.low <= real <= r.high
        assert abs(sum(est) / len(est) - real) < 0.02
        assert covered / 300 > 0.9
    # Some pictures just under the cutoff are asked about too.
    assert any(all(s < (0.5, 0.4)[k] for k, s in d.scores.items()) for d in got)


# -- a quick round, from start to figures --------------------------------------------------


def test_quick_round_end_to_end(env, logbuf):
    for i in range(40):
        env.score(i, {"beach": 0.9, "sky": 0.6 if i < 10 else 0.1}, {"seaside": 0.8 * (i < 20)})
    rid = env.start()
    v = env.view()
    assert v["open"]["state"] == "ready" and v["open"]["total"] == 50
    assert len(env.files()) == 50
    writes = env.immich.writes
    # Sky is always wrong, the other tag always right.
    assert env.answer_all(rid, lambda it: "no" if it["tag"] == SKY else "yes") == 50
    assert env.files() == [] and env.immich.writes == writes == 0
    v = env.view()
    assert v["open"] is None
    assert v["quick"]["overall"]["right"] == 40 and v["quick"]["overall"]["of"] == 50
    by = {m["model"]: m for m in v["quick"]["models"]}
    assert (by[SEES]["right"], by[SEES]["of"], by[SEES]["few"]) == (40, 50, False)
    assert (by[OTHER]["right"], by[OTHER]["of"]) == (20, 20)
    # The tag that was wrong comes first in what to check next.
    assert [p["tag"] for p in v["proposed"]] == [SKY, TAG]
    assert v["proposed"][0] == {"tag": SKY, "pictures": 10, "wrong": 10}


def test_not_sure_is_not_counted_and_half_a_round_still_gives_figures(env):
    env.score_all()
    rid = env.start()
    for n in range(12):
        q = store.next_item(env.conn, env.cfg, rid)
        store.answer(env.conn, env.cfg, q["item"], "unsure" if n % 3 == 0 else "yes")
    v = env.view()
    assert v["quick"]["overall"]["of"] == 8 and v["quick"]["overall"]["few"]
    assert v["open"]["answered"] == 12


def test_a_second_round_doesnt_ask_again_what_was_answered(env):
    env.score_all()
    env.answer_all(env.start(), lambda it: "no" if it["ord"] < 5 else "yes")
    env.score(0, {"beach": 0.9, "sky": 0.9})
    rid = env.start()
    assert store.progress(env.conn, rid) == {"answered": 0, "total": 1, "carried": 40}
    env.answer_all(rid)
    assert env.view()["quick"]["overall"]["right"] == 36
    assert env.view()["answers"] == 41


def test_answers_taken_over_do_not_tilt_a_half_done_round(env):
    env.score_all()
    env.answer_all(env.start(), lambda it: "no")
    for i in range(40):
        env.score(i, {"beach": 0.9, "sky": 0.9})
    rid = env.start()  # the 40 old ones are all "no"; the 40 new ones are open
    first_open = next(it["ord"] for it in env.items(rid) if it["state"] == "ready")
    assert len(store._answered(env.conn, rid)) == first_open


def test_a_check_just_begun_doesnt_hide_the_last_figures(env):
    env.score_all()
    first = env.start()
    env.answer_all(first)
    for i in range(40):
        env.score(i, {"beach": 0.1, "sky": 0.9})
    second = env.start()
    q = store.next_item(env.conn, env.cfg, second)
    store.answer(env.conn, env.cfg, q["item"], "no")
    assert env.view()["quick"]["round"] == first
    env.answer_all(second)
    assert env.view()["quick"]["round"] == second


def test_merged_tags_take_answers_over(env):
    c = env.conn
    env.score_all()
    rid = env.start()
    env.answer_all(rid)
    a = env.items(rid)[0]["asset_id"]

    def put(parts: list[str], ans: str) -> None:
        with tx(c):
            c.execute("DELETE FROM check_items")
            for p in parts:
                c.execute(
                    "INSERT INTO check_items(round_id, instance, asset_id, tag, parts, ord,"
                    " by_model, state, answer, answered_at)"
                    " VALUES (?, 'main', ?, ?, ?, 0, '[]', 'done', ?, ?)",
                    (rid, a, p, json.dumps([p]), ans, utcnow()),
                )

    def known() -> str | None:
        got = store.known_answer(c, "main", a, ["A/x", "A/y"])
        return got[0] if got else None

    put(["A/x"], "yes")
    assert known() == "yes"  # a yes for one part is a yes for the whole
    put(["A/x"], "no")
    assert known() is None  # a no for one part isn't
    put(["A/x", "A/y"], "no")
    assert known() == "no"
    assert store.known_answer(c, "main", a, ["A/z"]) is None


# -- a tag round ------------------------------------------------------------------------


def _tag_round(env) -> int:
    env.score_all()
    env.answer_all(env.start())
    store.forget(env.conn, env.cfg)
    for i in range(40):
        env.score(i, {"beach": 0.3 + i * 0.0175}, {"seaside": 0.9 if i % 2 else 0.1})
    env.start()
    rnd = store.open_round(env.conn)
    store.end(env.conn, env.cfg, rnd["id"])
    return env.start("tag", TAG)


def test_tag_round_shows_each_model_at_its_cutoff(env):
    rid = _tag_round(env)
    kept = [it for it in env.items(rid) if it["state"] == "ready"]
    assert kept and all(it["tag"] == TAG for it in kept)
    where = {a: i for i, a in enumerate(env.ids)}
    env.answer_all(rid, lambda it: "yes" if where[it["asset_id"]] >= 26 else "no")
    (got,) = env.view()["checked"]
    by = {s["model"]: s for s in got["sources"]}
    assert by[SEES]["cutoff"] == 0.5 and by[OTHER]["cutoff"] == 0.4
    assert by[SEES]["pictures"] == 28 and by[OTHER]["pictures"] == 20
    # 0.3 + i * 0.0175 >= 0.5 from i = 12; right from 26: 14 of 28.
    f = by[SEES]["figure"]
    assert f["low"] < 0.5 < f["high"]
    # A higher saved cutoff is judged from the same answers at once.
    tag_layer_save(env, 0.76)
    (after,) = env.view()["checked"]
    s = next(s for s in after["sources"] if s["model"] == SEES)
    assert s["cutoff"] == 0.76 and s["figure"]["share"] == 1.0


# -- suggested cutoffs --------------------------------------------------------------------


def test_a_suggested_cutoff_is_as_good_as_promised():
    """A made-up library where the truth is known: right more often the higher
    the score. The cutoffs suggested must be right about 9 times in 10."""
    rng = random.Random(3)
    src, truth = Source("a", "x", 0.4), {}
    for i in range(6000):
        s = rng.uniform(0.3, 1.0)
        truth[str(i)] = rng.random() < min(1.0, s * 1.25 - 0.1)
        src.scored.append((s, str(i)))

    def real(c: float) -> float:
        over = [truth[a] for s, a in src.scored if s >= c]
        return sum(over) / len(over)

    assert real(0.4) < 0.8 < 0.9 < real(0.75)
    got = []
    for seed in range(200):
        drawn = draw_tag([src], random.Random(seed))
        a = advise([(d.scores[0], truth[d.asset_id], d.weight) for d in drawn], 0.4)
        if a.state == "raise":
            assert a.of >= 15 and a.right <= a.of and 0 < a.pictures < 1 and a.kept >= a.pictures
            got.append(real(a.at))
    assert len(got) > 120
    # With 40 answers a single suggestion can be off; on average it is close.
    assert sum(got) / len(got) > 0.85 and sorted(got)[len(got) // 10] > 0.79


def test_advice_says_when_it_cannot_help():
    def rows(n: int, right) -> list:  # noqa: ANN001
        return [(0.5 + i * 0.5 / n, right(i), 1.0) for i in range(n)]

    assert advise(rows(10, lambda i: True), 0.5).state == "few"
    assert advise(rows(40, lambda i: True), 0.5).state == "good"
    assert advise(rows(40, lambda i: i % 2 == 0), 0.5).state == "none"
    # Right only for the few highest scores: not enough answers up there.
    assert advise(rows(40, lambda i: i >= 30), 0.5).state == "few"
    up = advise(rows(40, lambda i: i >= 20), 0.5)
    assert (up.state, up.at, up.right, up.of, up.kept) == ("raise", 0.75, 20, 20, 1.0)
    # Scores under the cutoff never count, and a lower one is never suggested.
    low = [(0.4, True, 5.0)] * 30 + rows(40, lambda i: i >= 20)
    assert advise(low, 0.5) == up


def _advised(env) -> dict:
    """Beach is wrong for SEES under 0.76; the other model is right."""
    rid = _tag_round(env)
    where = {a: i for i, a in enumerate(env.ids)}
    env.answer_all(rid, lambda it: "yes" if where[it["asset_id"]] >= 20 else "no")
    (got,) = env.view()["checked"]
    return {s["model"]: s for s in got["sources"]}


def _cut(env) -> dict:
    return dict(tag_layer.load(env.conn).cutoffs)


def test_use_a_suggested_cutoff_and_switch_back(env, logbuf):
    s = _advised(env)[SEES]
    a = s["advice"]
    assert a["state"] == "raise" and s["cutoff"] < a["at"] <= 0.7
    assert a["pictures_then"] < a["pictures_now"] == 28 and a["right"] / a["of"] >= 0.9
    body = {"instance": "main", "cutoffs": [{"model": SEES, "label": "beach", "at": a["at"]}]}
    # Only what is suggested right now is taken.
    for bad in ({"at": 0.95}, {"label": "sky"}, {"model": OTHER}):
        r = env.web.post(
            "/api/check/cutoffs", json={**body, "cutoffs": [{**body["cutoffs"][0], **bad}]}
        )
        assert (r.status_code, r.json()) == (409, {"error": "suggestion_changed"})
    assert _cut(env) == {} and not env.view()["can_switch_back"]

    r = env.web.post("/api/check/cutoffs", json=body)
    assert r.status_code == 201 and _cut(env) == {(SEES, "beach"): a["at"]}
    job = job_row(env.conn, r.json()["job"])
    assert (job["kind"], job["mode"], job["state"]) == ("tag", "dry_run", "pending")
    assert env.immich.writes == 0
    v = env.view()
    s = next(s for s in v["checked"][0]["sources"] if s["model"] == SEES)
    assert s["cutoff"] == a["at"] and s["advice"]["state"] == "good" and v["can_switch_back"]

    r = env.web.post("/api/check/cutoffs/back", json={"instance": "main"})
    assert r.status_code == 201 and _cut(env) == {}
    assert job_row(env.conn, r.json()["job"])["mode"] == "dry_run"
    r = env.web.post("/api/check/cutoffs/back", json={"instance": "main"})
    assert (r.status_code, r.json()) == (409, {"error": "changed_since"})
    rows = [tuple(x) for x in env.conn.execute("SELECT * FROM audit")]
    text = logbuf.getvalue() + json.dumps(rows, default=str)
    assert CANARY not in text and "beach" not in text


def test_switch_back_never_drops_a_later_change(env):
    a = _advised(env)[SEES]["advice"]
    store.use_cutoffs(env.conn, env.cfg, "main", [(SEES, "beach", a["at"])])
    base = tag_layer.version(tag_layer.load(env.conn))
    change = {"op": "cutoff", "model": SEES, "label": "sky", "at": 0.8}
    tag_layer.save(env.conn, env.cfg, {"base": base, "changes": [change]})
    assert not env.view()["can_switch_back"]
    with pytest.raises(store.CheckRefused, match="changed_since"):
        store.switch_back(env.conn)
    assert len(_cut(env)) == 2


def test_no_cutoff_is_suggested_where_models_agree_well(env):
    with env.cfg.tagging.mapping.open("a") as fh:
        fh.write(f'\n[min_sources]\n"{TAG}" = 2\n')
    rid = _tag_round(env)
    # Wrong whenever only one of the two says so, right when both do.
    both = {a for i, a in enumerate(env.ids) if i % 2 and i >= 12}
    env.answer_all(rid, lambda it: "yes" if it["asset_id"] in both else "no")
    (got,) = env.view()["checked"]
    few = got["overall"]["few"]
    assert got["overall"]["share"] == 1.0
    states = {s["advice"]["state"] for s in got["sources"]}
    assert (states == {"good"}) is (not few)


def _judge(env) -> list:
    """A second opinion that is on, and what it is asked."""
    m = load_manifest(CATALOGUE_DIR / "qwen4-35b.toml")
    model_store.record(env.conn, m, model_store.ModelStatus.ACTIVE)
    jstate.set_on(env.conn, m.name, True)
    return questions.build(load_mapping(env.cfg.tagging.mapping), dstate.key(env.conn))


def test_a_second_opinion_in_a_tag_round_never_shows_its_label(env, logbuf):
    env.score_all()
    env.answer_all(env.start())
    store.forget(env.conn, env.cfg)
    (q,) = [q for q in _judge(env) if q.tag == TAG]
    with tx(env.conn):
        for i in range(40):
            # Pictures from 20 on: only the second opinion says so.
            sc = {"beach": 0.9 if i < 20 else 0.4}
            scores.put(env.conn, "main", env.ids[i], SEES, "1.0.0", sc)
            sid = jstate.remember_set(env.conn, [q.label])
            said = {q.label: jstate.SURE}
            scores.put(env.conn, "main", env.ids[i], "qwen4-35b", "1.0.0-p1", said, asked=sid)
    env.start()
    store.end(env.conn, env.cfg, store.open_round(env.conn)["id"])
    rid = env.start("tag", TAG)
    env.answer_all(rid)
    body = env.web.get("/api/check?instance=main").json()
    (got,) = body["checked"]
    by = {s["model"]: s for s in got["sources"]}
    assert by["qwen4-35b"]["second_opinion"] and by["qwen4-35b"]["label"] is None
    assert not by[SEES]["second_opinion"] and by[SEES]["label"] == "beach"
    # A yes or no has no cutoff to move, and can't be given one here.
    assert by["qwen4-35b"]["advice"] is None and by[SEES]["advice"]
    assert by["qwen4-35b"]["figure"]["of"] == len(env.items(rid))
    # Together: only where a tagger says so too, as in the tag plan.
    assert got["overall"]["of"] == by[SEES]["figure"]["of"] < by["qwen4-35b"]["figure"]["of"]
    assert q.label not in json.dumps(body) + logbuf.getvalue()
    for r in env.conn.execute("SELECT params, counters FROM jobs"):
        assert q.label not in r["params"] + r["counters"]


def test_a_second_opinion_never_clears_a_picture(env):
    """Not even one that a mapping rule names, or that is the only model on."""
    with env.cfg.tagging.mapping.open("a") as fh:
        fh.write('[[labels]]\nmodel = "qwen4-35b"\nlabel = "x"\ntag = "Scene/X"\n')
    _judge(env)
    versions = model_versions(env.conn, load_mapping(env.cfg.tagging.mapping))
    assert gate.safety_set(env.cfg, versions) == {SEES: "1.0.0"}
    assert gate.safety_set(env.cfg, {"qwen4-35b": "1.0.0"}) is None
    env.score_all()
    with tx(env.conn):
        env.conn.execute("DELETE FROM scores WHERE model = ?", (SEES,))
        scores.put(env.conn, "main", env.ids[0], "qwen4-35b", "1.0.0-p1", {"q": 0.9}, asked="s")
    need = gate.safety_set(env.cfg, versions)
    assert not gate.clear(env.conn, "main", env.ids[0], need)


def tag_layer_save(env, at: float) -> None:
    with tx(env.conn):
        env.conn.execute(
            "INSERT INTO mapping_cutoffs(model, label, threshold) VALUES (?, 'beach', ?)",
            (SEES, at),
        )


def test_an_unknown_tag_and_a_second_round_are_refused(env):
    env.score_all()
    with pytest.raises(store.CheckRefused, match="tag_unknown"):
        store.start(env.conn, env.cfg, "main", "tag", TAG)
    env.start()
    with pytest.raises(store.CheckRefused, match="check_open"):
        store.start(env.conn, env.cfg, "main", "quick")


# -- child safety -----------------------------------------------------------------------


def test_unsafe_held_and_unscored_pictures_are_never_drawn(env):
    env.score_all()
    env.score(0, {"beach": 0.9, "child": 0.25})
    with tx(env.conn):
        safety.hold(env.conn, "main", env.ids[1], "ocr")
        # Not scored by the model with the safety labels yet.
        env.conn.execute("DELETE FROM scores WHERE asset_id = ? AND model = ?", (env.ids[2], SEES))
        # Flagged by an older version, and by a model that isn't active any more.
        scores.put(env.conn, "main", env.ids[3], SEES, "0.9.0", {"child": 0.5})
        scores.put(env.conn, "main", env.ids[4], "gone-model", "1.0.0", {"child": 0.5})
    env.score(2, None, {"seaside": 0.9})
    rid = env.start()
    drawn = {it["asset_id"] for it in env.items(rid)}
    assert drawn == set(env.ids[5:])
    assert job_row(env.conn, store.round_row(env.conn, rid)["job_id"])["state"] == "done"


def test_tag_rounds_keep_unsafe_pictures_out_too(env):
    env.score_all()
    env.start()
    store.end(env.conn, env.cfg, 1)
    env.score(0, {"beach": 0.9, "child": 0.25})
    with tx(env.conn):
        safety.hold(env.conn, "main", env.ids[1], "ocr")
        scores.put(env.conn, "main", env.ids[3], SEES, "0.9.0", {"child": 0.5})
    rid = env.start("tag", TAG)
    drawn = {it["asset_id"] for it in env.items(rid)}
    assert drawn and not drawn & {env.ids[0], env.ids[1], env.ids[3]}


@pytest.mark.parametrize("how", ["none", "unreadable"])
def test_no_safety_model_means_no_round(env, how):
    env.score_all()
    if how == "none":
        install(env.cfg.models.dir, SEES, ["beach", "sky"])
    else:
        ModelStore(env.cfg.models.dir).manifest_path(SEES, "1.0.0").unlink()
    rid = env.start()
    r = store.round_row(env.conn, rid)
    assert (r["state"], r["code"]) == ("closed", "no_safety_model")
    assert env.items(rid) == [] and env.files() == []
    assert env.view()["last_code"] == "no_safety_model"


def test_a_picture_flagged_after_the_draw_is_never_served(env):
    env.score_all()
    rid = env.start()
    q = env.web.get(f"/api/check/rounds/{rid}/next").json()
    url = f"/api/check/items/{q['item']}/picture"
    assert env.web.get(url).status_code == 200
    asset = store.item_row(env.conn, q["item"])["asset_id"]
    with tx(env.conn):
        safety.hold(env.conn, "main", asset, "ocr")
    assert env.web.get(url).status_code == 404
    q2 = env.web.get(f"/api/check/rounds/{rid}/next").json()
    assert q2["item"] != q["item"]
    assert store.item_row(env.conn, q["item"])["state"] == "dropped" and len(env.files()) == 39


def test_flagged_between_draw_and_fetch(env, monkeypatch):
    env.score_all()
    real = cjob._Round._draw

    def draw(self) -> None:  # noqa: ANN001
        real(self)
        with tx(env.conn):
            safety.hold(env.conn, "main", env.ids[7], "ocr")

    monkeypatch.setattr(cjob._Round, "_draw", draw)
    rid = env.start()
    it = next(i for i in env.items(rid) if i["asset_id"] == env.ids[7])
    assert it["state"] == "dropped" and it["token"] is None and len(env.files()) == 39


def test_a_model_change_closes_the_round(env):
    env.score_all()
    rid = env.start()
    q = store.next_item(env.conn, env.cfg, rid)
    store.answer(env.conn, env.cfg, q["item"], "yes")
    q = store.next_item(env.conn, env.cfg, rid)
    with tx(env.conn):
        env.conn.execute("UPDATE models SET version = '1.1.0' WHERE name = ?", (OTHER,))
    assert env.web.get(f"/api/check/items/{q['item']}/picture").status_code == 404
    got = store.next_item(env.conn, env.cfg, rid)
    assert (got["state"], got["code"]) == ("closed", "models_changed")
    assert env.files() == [] and env.view()["quick"]["overall"]["of"] == 1


def test_the_gate_fails_closed(env):
    env.score_all()
    need = {SEES: "1.0.0"}
    assert gate.clear(env.conn, "main", env.ids[0], need)
    assert not gate.clear(env.conn, "main", env.ids[0], {})
    assert not gate.clear(env.conn, "main", env.ids[0], {SEES: "2.0.0"})
    with tx(env.conn):
        env.conn.execute(
            "UPDATE scores SET output = X'00' WHERE asset_id = ? AND model = ?",
            (env.ids[0], OTHER),
        )
    assert not gate.clear(env.conn, "main", env.ids[0], need)


# -- pictures ---------------------------------------------------------------------------


def test_only_a_ram_disk_will_do(tmp_path):
    assert pictures.problem(tmp_path / "missing") == "pictures_no_folder"
    kind = pictures._fs_type(tmp_path)
    assert kind is not None
    if kind not in pictures.RAM:
        assert pictures.problem(tmp_path) == "pictures_not_ram"
        with pytest.raises(OSError):
            pictures.put(tmp_path, "a" * 32, b"x")
        assert list(tmp_path.iterdir()) == []
    if Path("/dev/shm").is_dir() and pictures._fs_type(Path("/dev/shm")) == "tmpfs":
        assert pictures.problem(Path("/dev/shm")) is None


def test_a_round_is_refused_without_a_ram_disk(env, monkeypatch):
    monkeypatch.setattr(pictures, "_fs_type", lambda p: "ext4")
    r = env.web.post("/api/check", json={"instance": "main", "kind": "quick"})
    assert r.status_code == 409 and r.json() == {"error": "pictures_not_ram"}
    assert env.view()["pictures"] == "pictures_not_ram"


def test_pictures_are_small_and_carry_no_metadata(env):
    raw = env.immich.preview_bytes(env.ids[0])
    assert CANARY.encode() in raw
    got = pictures.shrink(raw)
    assert CANARY.encode() not in got
    img = Image.open(io.BytesIO(got))
    assert img.format == "JPEG" and not img.getexif() and "comment" not in img.info
    big = io.BytesIO()
    Image.new("RGB", (3000, 2000), (9, 90, 200)).save(big, "JPEG")
    assert max(Image.open(io.BytesIO(pictures.shrink(big.getvalue()))).size) == 960


def test_a_token_that_isnt_one_is_refused(tmp_path):
    for bad in ("../../etc/passwd", "", "a" * 31, "a" * 31 + "/"):
        with pytest.raises(ValueError):
            pictures.get(tmp_path, bad)


def test_the_picture_route_and_undo(env):
    env.score_all()
    rid = env.start()
    q = env.web.get(f"/api/check/rounds/{rid}/next").json()
    assert not q["can_undo"] and q["ask"] == TAG and (q["answered"], q["total"]) == (0, 40)
    url = f"/api/check/items/{q['item']}/picture"
    r = env.web.get(url)
    assert r.headers["content-type"] == "image/jpeg" and r.headers["cache-control"] == "no-store"
    assert r.headers["cross-origin-resource-policy"] == "same-origin"
    assert Image.open(io.BytesIO(r.content)).size == (320, 240)
    q2 = env.web.post(f"/api/check/items/{q['item']}/answer", json={"answer": "no"}).json()
    assert q2["item"] != q["item"] and q2["can_undo"] and q2["answered"] == 1
    assert env.web.get(url).status_code == 404  # answered: not served any more
    # Take it back: the same picture is asked about again.
    q3 = env.web.post(f"/api/check/rounds/{rid}/back", json={}).json()
    assert q3["item"] == q["item"] and q3["answered"] == 0
    assert env.web.get(url).status_code == 200
    env.web.post(f"/api/check/items/{q['item']}/answer", json={"answer": "yes"})
    env.web.post(f"/api/check/items/{q2['item']}/answer", json={"answer": "yes"})
    assert len(env.files()) == 39  # only the last answered one is still there
    r = env.web.post(f"/api/check/items/{q['item']}/answer", json={"answer": "yes"})
    assert r.status_code == 409


def test_pictures_go_after_a_day_and_can_be_fetched_again(env):
    env.score_all()
    rid = env.start()
    q = store.next_item(env.conn, env.cfg, rid)
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=25)).isoformat(timespec="seconds")
    with tx(env.conn):
        env.conn.execute("UPDATE check_rounds SET ready_at = ?", (old,))
    assert env.web.get(f"/api/check/items/{q['item']}/picture").status_code == 404
    tend_check(env.conn, env.cfg)
    assert env.files() == []
    assert store.next_item(env.conn, env.cfg, rid)["state"] == "needs_pictures"
    assert env.web.post(f"/api/check/rounds/{rid}/pictures", json={}).status_code == 201
    assert store.next_item(env.conn, env.cfg, rid)["state"] == "waiting"
    env.run()
    assert store.next_item(env.conn, env.cfg, rid)["item"] == q["item"]
    assert len(env.files()) == 40 and env.answer_all(rid) == 40


def test_ending_a_round_deletes_its_pictures(env):
    env.score_all()
    rid = env.start()
    q = store.next_item(env.conn, env.cfg, rid)
    (env.folder / ("b" * 32 + ".jpg")).write_bytes(b"left over")
    tend_check(env.conn, env.cfg)
    assert len(env.files()) == 40
    assert env.web.post(f"/api/check/rounds/{rid}/end", json={}).status_code == 200
    assert env.files() == []
    assert env.web.get(f"/api/check/items/{q['item']}/picture").status_code == 404


def test_a_picture_needs_a_full_session(env):
    env.score_all()
    rid = env.start()
    q = store.next_item(env.conn, env.cfg, rid)
    app = create_app(env.cfg)
    paths = [f"/api/check/items/{q['item']}/picture", f"/api/check/rounds/{rid}/next"]
    for path in paths:
        assert TestClient(app).get(path).status_code == 401
    for level, want in (("enrol", 401), ("pending", 401), ("full", 200)):
        token = _session(env.conn, level)
        for path in paths:
            c = TestClient(app, cookies={"siftar_session": token})
            assert c.get(path).status_code == want, level


def _session(conn, level: str) -> str:  # noqa: ANN001
    return auth_store.new_session(conn, level)


# -- the job ----------------------------------------------------------------------------


def test_a_quick_round_asks_100_and_uses_stand_ins(cfg, conn, breaker, clock, tmp_path, ram):
    env = Env(cfg, conn, breaker, clock, tmp_path, 150)
    env.score_all()
    for a in env.ids[:20]:
        env.immich.previews[a] = b"not a picture"
    rid = env.start()
    states = Counter(it["state"] for it in env.items(rid))
    assert states == {"ready": 100, "dropped": 30} and len(env.files()) == 100
    counts = json.loads(job_row(conn, store.round_row(conn, rid)["job_id"])["counters"])
    assert counts["pictures_ready"] == 100
    # A picture that couldn't be read isn't marked as failed in the library.
    assert conn.execute("SELECT COUNT(*) FROM assets WHERE status = 'failed'").fetchone()[0] == 0


def test_a_cut_off_draw_starts_again(env):
    env.score_all()
    rid, jid = store.start(env.conn, env.cfg, "main", "quick")
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET cursor = ?, batch = 2, counters = '{\"assets_ok\": 32}' WHERE id = ?",
            (env.ids[31], jid),
        )
    env.run()
    assert len(env.items(rid)) == 40


def test_paused_while_fetching_carries_on(env, monkeypatch):
    env.score_all()
    real = cjob._Round._get
    n = 0

    def get(self, item_id: int) -> None:  # noqa: ANN001
        nonlocal n
        n += 1
        real(self, item_id)
        if n == 10:
            with tx(env.conn):
                env.conn.execute(
                    "INSERT OR REPLACE INTO kv(key, value) VALUES (?, '1')", (PAUSE_KV,)
                )

    monkeypatch.setattr(cjob._Round, "_get", get)
    rid = env.start()
    jid = store.round_row(env.conn, rid)["job_id"]
    assert job_row(env.conn, jid)["state"] == JobState.PAUSED.value
    assert env.view()["open"]["state"] == "fetching" and len(env.files()) == 10
    with tx(env.conn):
        env.conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KV,))
        env.conn.execute("UPDATE jobs SET state = 'pending' WHERE id = ?", (jid,))
    env.run()
    assert env.view()["open"]["state"] == "ready" and len(env.files()) == 40


def test_a_stopped_job_closes_its_round(env):
    env.score_all()
    rid, jid = store.start(env.conn, env.cfg, "main", "quick")
    assert env.web.post(f"/api/jobs/{jid}/stop", json={}).status_code == 200
    v = env.view()
    assert v["open"] is None and v["last_code"] == "stopped"
    # Continuing isn't possible, and running it anyway does nothing.
    with tx(env.conn):
        env.conn.execute("UPDATE jobs SET state = 'pending' WHERE id = ?", (jid,))
    env.run()
    assert store.round_row(env.conn, rid)["code"] == "stopped" and env.files() == []


def test_nothing_to_check(env):
    rid = env.start()
    assert store.round_row(env.conn, rid)["code"] == "nothing_to_check"


def test_answers_go_when_a_picture_leaves_immich_and_on_forget(env):
    env.score_all()
    env.answer_all(env.start())
    later = (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=5)).isoformat(timespec="seconds")
    jid = create_job(env.conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance="main")
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET state = 'done', created_at = ? WHERE id = ?", (later, jid)
        )
        env.conn.execute("UPDATE assets SET seen_at = ? WHERE asset_id != ?", (later, env.ids[0]))
    assert env.view()["answers"] == 39
    assert env.web.post("/api/check/forget", json={}).status_code == 200
    v = env.view()
    assert v["answers"] == 0 and v["quick"] is None and v["proposed"] == []


def test_nothing_private_in_logs_reports_or_audit(env, logbuf):
    env.score_all()
    rid = env.start()
    q = env.web.get(f"/api/check/rounds/{rid}/next").json()
    env.web.get(f"/api/check/items/{q['item']}/picture")
    tokens = {f.stem for f in env.files()}
    assert len(tokens) == 40
    env.answer_all(rid)
    env.start("tag", TAG)
    env.web.post("/api/check/forget", json={})
    rows = [
        json.dumps([tuple(r) for r in env.conn.execute(sql)], default=str)
        for sql in ("SELECT * FROM jobs", "SELECT * FROM audit", "SELECT * FROM kv")
    ]
    text = "\n".join([logbuf.getvalue(), *rows]).lower()
    assert "worker.claimed" in text and "check.start" in text
    assert CANARY.lower() not in text and SKY.lower() not in text
    assert not any(a in text for a in env.ids) and not any(t.lower() in text for t in tokens)
