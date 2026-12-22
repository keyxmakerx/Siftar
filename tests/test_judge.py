"""Second opinions on tags from a large picture model.

Pictures are generated flat colours and the tags are everyday words. The
"model" is a stand-in that answers by colour. No real photos, and no real
model, are used.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import math
import tempfile
import tomllib
from pathlib import Path

import httpx
import pytest
from PIL import Image

from siftar.api.judge_routes import view
from siftar.captions import lease as L
from siftar.captions import selftest as shapes
from siftar.captions.server import Code, Supervisor, command, memory_mb
from siftar.config import Config, JudgeConfig
from siftar.db import kv_get, tx
from siftar.describe import state as dstate
from siftar.describe.blocks import Kind
from siftar.describe.job import DryRunRequired, SwitchedOff
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobMode, JobState, ask_stop, create_job
from siftar.judge import client as jc
from siftar.judge import job as jjob
from siftar.judge import nightly, questions, selftest, state
from siftar.judge.client import Answer, JudgeClient, JudgeError, parse
from siftar.models import store as ms
from siftar.models.catalogue import CATALOGUE_DIR, get
from siftar.models.manifest import dump_manifest, load_manifest
from siftar.models.store import ModelStatus, ModelStore
from siftar.rails import PauseReason, RailTripped
from siftar.tagging import job as tjob
from siftar.tagging import layer as tag_layer
from siftar.tagging import safety, scores
from siftar.tagging.job import Look, run_tag_job, tag_rules_version
from siftar.tagging.layer import Layer
from siftar.tagging.plan import ModelScores, plan_tags
from siftar.tagging.vocab import Mapping
from siftar.testing.mock_immich import MockImmich
from siftar.undo import run_undo

UTC = dt.UTC
NIGHT = dt.datetime(2026, 12, 20, 2, 0, tzinfo=UTC)
DAY = dt.datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
MODEL = "qwen4-35b"
TAGGER = "example-tagger"

MAPPING = """
[families.Scene]
min_sources = 2
[families.Quiet]
enabled = false
[questions]
"Scene/Beach" = "a zebrafinch beside the sea"
[judge_alone]
"Object/Marblerun" = true
[[labels]]
model = "example-tagger"
label = "sky"
tag = "Scene/Skylark"
[[labels]]
model = "example-tagger"
label = "beach"
tag = "Scene/Beach"
[[labels]]
model = "example-tagger"
label = "kite"
tag = "Object/Kitestring"
[[labels]]
model = "example-tagger"
label = "hush"
tag = "Quiet/Hush"
"""
# Words of the mapping above that must never leave it.
WORDS = ["Skylark", "zebrafinch", "Beach", "Marblerun", "Kitestring"]

# picture i (red value i * 30) -> what the stand-in says. None: could be a minor.
SKY, BEACH, KITE, MARBLE = (
    "Scene: Skylark",
    "a zebrafinch beside the sea",
    "Object: Kitestring",
    "Object: Marblerun",
)
SAYS: dict[int, tuple[set[str], set[str]] | None] = {
    0: ({SKY}, set()),
    1: ({KITE}, {SKY}),
    2: ({MARBLE}, set()),
    3: None,
    4: (set(), {BEACH}),
    5: ({SKY, BEACH}, set()),
}
N = len(SAYS)


def png(color) -> bytes:  # noqa: ANN001
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, "PNG")
    return buf.getvalue()


class StandIn:
    """Answers by colour, and passes the shapes test."""

    def __init__(self) -> None:
        self.seen: list[int] = []
        self.asked: list[list[str]] = []

    def ask(self, jpeg: bytes, texts) -> Answer:  # noqa: ANN001
        if tuple(texts) == selftest.TAGS:
            if jpeg == selftest.sign():
                return Answer(False)
            return Answer(True, frozenset({shapes.pictures().index(jpeg)}))
        i = round(Image.open(io.BytesIO(jpeg)).convert("RGB").getpixel((0, 0))[0] / 30)
        self.seen.append(i)
        self.asked.append(list(texts))
        return self.say(i, list(texts))

    def say(self, i: int, texts: list[str]) -> Answer:
        s = SAYS[i]
        if s is None:
            return Answer(False)
        sure, maybe = (frozenset(k for k, t in enumerate(texts) if t in x) for x in s)
        return Answer(True, sure, maybe)

    def close(self) -> None:
        pass


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path, monkeypatch):
    run = Path(tempfile.mkdtemp(prefix="judge", dir="/tmp"))
    mapping = tmp_path / "mapping.toml"
    mapping.write_text(MAPPING)
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["tagging"]["mapping"] = str(mapping)
    raw["captions"].update(run_dir=str(run), timezone="UTC")
    raw["judge"].update(start_timeout_s=0.01)
    c2 = Config.model_validate(raw)
    store = ModelStore(tmp_path / "models")
    store.ensure()
    m = load_manifest(CATALOGUE_DIR / f"{MODEL}.toml")
    store.manifest_path(m.name, m.version).write_text(dump_manifest(m))
    ms.record(conn, m, ModelStatus.ACTIVE)
    tagger = m.model_copy(
        update={"name": TAGGER, "files": [m.files[0].model_copy(update={"path": "model.onnx"})]}
    )
    ms.record(conn, tagger, ModelStatus.ACTIVE)
    # The tagger is the model with the child-safety labels.
    real = tjob.safety_models
    monkeypatch.setattr(
        tjob,
        "safety_models",
        lambda c, v: real(c, {k: x for k, x in v.items() if k != TAGGER}) | ({TAGGER} & set(v)),
    )
    L.write_status(run, L.Status("ready", model=m.key, backend="cpu", at=1.0))
    immich = MockImmich(n_images=N, n_videos=2)
    ids = immich.asset_ids()[:N]
    for i, aid in enumerate(ids):
        immich.previews[aid] = png((i * 30, 200, 200))
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    for i, aid in enumerate(ids):
        tag(conn, aid, {"sky": 0.9 if i in (0, 3) else 0.1, "kite": 0.9 if i == 1 else 0.0})
    yield c2, client, immich, ids
    client.close()
    for p in run.iterdir():
        p.unlink()
    run.rmdir()


def tag(conn, aid: str, sc: dict[str, float], model: str = TAGGER) -> None:  # noqa: ANN001
    with tx(conn):
        scores.put(conn, "main", aid, model, "1.0.0", sc)


def go(conn, c2, client, clock, *, now=NIGHT, model=None, **kw):  # noqa: ANN001, ANN201
    return jjob.run_judge_job(
        conn,
        c2,
        "main",
        client,
        MODEL,
        judge_client=model or StandIn(),
        now=now if callable(now) else lambda: now,
        sleep=clock.sleep,
        clock=clock,
        **kw,
    )


def on(conn) -> None:  # noqa: ANN001
    state.set_on(conn, MODEL, True)


def tags(immich, aid: str) -> set[str]:  # noqa: ANN001
    return {t for t in immich.tag_values(aid) if t.startswith("Siftar/")}


def tag_now(conn, c2, client, clock, **kw):  # noqa: ANN001, ANN201
    """A tag dry run and its live run."""
    run_tag_job(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    return run_tag_job(
        conn, c2, "main", client, live=True, force_shift=True, sleep=clock.sleep, clock=clock, **kw
    )


# -- questions --------------------------------------------------------------------


def _q(mapping: str = MAPPING, key: bytes = b"k") -> list[questions.Question]:
    return questions.build(Mapping.model_validate(tomllib.loads(mapping)), key)


def test_questions_come_from_the_mapping():
    qs = {q.tag: q.text for q in _q()}
    assert qs == {
        "Object/Kitestring": KITE,
        "Object/Marblerun": MARBLE,  # only in [judge_alone]
        "Scene/Beach": BEACH,  # worded in [questions]
        "Scene/Skylark": SKY,
    }  # and not Quiet/Hush: its family is off


def test_question_labels_are_keyed_and_say_nothing():
    a, b = _q(), _q(key=b"other")
    assert {q.label for q in a}.isdisjoint(q.label for q in b)
    assert not any(safety.indicates_minor(q.label) for q in a)
    assert not any(w.lower() in repr(q).lower() for q in a for w in WORDS)
    # A new wording is a new question; the others stay the same.
    c = _q(MAPPING.replace("beside the sea", "by the sea"))
    assert len({q.label for q in a} & {q.label for q in c}) == len(a) - 1


def test_nothing_about_minors_is_ever_asked():
    qs = _q(
        MAPPING
        + '[[labels]]\nmodel = "example-tagger"\nlabel = "x"\ntag = "People/Child"\n'
        + '[[labels]]\nmodel = "example-tagger"\nlabel = "teen"\ntag = "People/Crowd"\n'
    )
    assert not {"People/Child", "People/Crowd"} & {q.tag for q in qs}
    worded = MAPPING.replace("a zebrafinch beside the sea", "a kid on a beach")
    assert "Scene/Beach" not in {q.tag for q in _q(worded)}


# -- the request and the answer ------------------------------------------------------


def test_request_forces_the_answer_format():
    b = jc.body(b"jpeg", ["Scene: Sky", "Object: Kite", "Scene: Sky"])
    sch = b["response_format"]["json_schema"]["schema"]
    assert list(sch["properties"]) == ["minor", "sure", "maybe"]  # age first
    assert sch["properties"]["minor"]["enum"] == ["yes", "no", "unsure"]
    assert sch["properties"]["sure"]["items"]["enum"] == ["Scene: Sky", "Object: Kite"]
    assert b["temperature"] == 0 and b["chat_template_kwargs"] == {"enable_thinking": False}
    # The list comes before the picture, so the server can keep it.
    assert "- Object: Kite" in b["messages"][0]["content"]
    assert b["messages"][1]["content"][0]["type"] == "image_url"


T = ["a", "b", "b"]


def test_a_clear_no_gives_tags():
    a = parse('{"minor": "no", "sure": ["b"], "maybe": ["a", "b"]}', T)
    assert a == Answer(True, frozenset({1, 2}), frozenset({0}))  # sure wins over maybe


@pytest.mark.parametrize(
    "text",
    [
        '{"minor": "yes", "sure": [], "maybe": []}',
        '{"minor": "unsure", "sure": ["a"], "maybe": []}',
        '{"sure": ["a"], "maybe": []}',  # no answer about age
        '{"minor": "No.", "sure": [], "maybe": []}',
        '{"minor": null, "sure": [], "maybe": []}',
        '{"minor": "yes", "sure": ["a", "b',  # cut off after the answer that counts
        '{"minor":"unsure","sure":["zz"]}',
    ],
)
def test_anything_but_a_clear_no_holds(text):
    assert parse(text, T) == Answer(False)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "no",
        "[]",
        '{"minor": "no", "sure": ["a"',
        '{"minor": "no", "sure": ["c"], "maybe": []}',
        '{"minor": "no", "sure": [1], "maybe": []}',
        '{"minor": "no", "sure": "a", "maybe": []}',
        '{"minor": "no"}',
    ],
)
def test_an_answer_that_cant_be_read_is_a_failure_not_a_no(text):
    with pytest.raises(JudgeError):
        parse(text, T)


def test_client_failures(tmp_path):
    def reply(r: httpx.Response) -> JudgeClient:
        return JudgeClient(tmp_path, transport=httpx.MockTransport(lambda _: r))

    ok = {"choices": [{"message": {"content": '{"minor":"no","sure":["a"],"maybe":[]}'}}]}
    with reply(httpx.Response(200, json=ok)) as c:
        assert c.ask(b"x", T) == Answer(True, frozenset({0}))
    for bad in (httpx.Response(400), httpx.Response(200, text="x")):
        with reply(bad) as c, pytest.raises(JudgeError):
            c.ask(b"x", T)
    with reply(httpx.Response(503)) as c, pytest.raises(RailTripped):
        c.ask(b"x", T)
    with JudgeClient(tmp_path) as c, pytest.raises(RailTripped):  # nothing listening
        c.ask(b"x", T)


def test_shapes_test_wants_the_right_shape_and_a_clear_no():
    assert selftest.passed(StandIn().ask)
    assert not selftest.passed(lambda j, t: Answer(True, frozenset({0})))
    assert not selftest.passed(lambda j, t: Answer(False))
    assert not selftest.passed(lambda j, t: Answer(True, frozenset(range(len(t)))))

    def misses_the_sign(j, t):  # noqa: ANN001, ANN202
        return Answer(True, frozenset({0})) if j == selftest.sign() else StandIn().ask(j, t)

    assert not selftest.passed(misses_the_sign)

    def fails(j, t):  # noqa: ANN001, ANN202
        raise JudgeError()

    assert not selftest.passed(fails)


# -- one tag at a time ----------------------------------------------------------------


def _word(yes: float, no: float) -> dict:
    top = [{"token": " Yes", "logprob": math.log(yes)}, {"token": "no", "logprob": math.log(no)}]
    return {"logprobs": {"content": [{"top_logprobs": top}]}}


def one_by_one(tmp_path, age: str, minor=(0.01, 0.99), tags=None):  # noqa: ANN001, ANN201
    asked: list[str] = []

    def answer(req: httpx.Request) -> httpx.Response:
        content = json.loads(req.content)["messages"][1]["content"]
        assert content[0]["type"] == "image_url"  # first, so it is read only once
        q = content[1]["text"]
        asked.append(q)
        if q == jc.ASK_AGE:
            return httpx.Response(200, json={"choices": [{"message": {"content": age}}]})
        p = minor if q == jc.ASK_MINOR else next(v for k, v in (tags or {}).items() if k in q)
        return httpx.Response(200, json={"choices": [_word(*p)]})

    return jc.OneByOneClient(tmp_path, transport=httpx.MockTransport(answer)), asked


ADULT = '{"text": "", "age": "26 to 40"}'


def test_one_by_one_reads_how_sure_it_is(tmp_path):
    p = {'"kite"': (0.9, 0.1), '"sky"': (0.3, 0.7), '"dog"': (0.05, 0.95)}
    c, asked = one_by_one(tmp_path, ADULT, tags=p)
    a = c.ask(b"x", ["kite", "sky", "dog", "kite"])
    assert a == Answer(True, frozenset({0, 3}), frozenset({1}))
    assert len(asked) == 5  # age, minors, three different tags


@pytest.mark.parametrize(
    "age",
    [
        '{"text": "", "age": "13 to 17"}',
        '{"text": "", "age": "0 to 12"}',
        '{"text": "", "age": "dunno"}',
        '{"text": ""}',
        '{"text": "I am 15 years old", "age": "over 40"}',
        '{"text": "Sam, age 16", "age": "18 to 25"}',
        '{"text": "f 17 y/o", "age": "18 to 25"}',
        '{"text": "8-year-old", "age": "nobody shown"}',
        '{"text": "teen party", "age": "nobody shown"}',
        '{"text": "fifteen years old", "age": "nobody shown"}',
        '{"text": "ages 13,14,15", "age": "18 to 25"}',
        '{"text": "15yrsoldgirl", "age": "18 to 25"}',
    ],
)
def test_one_by_one_holds_on_any_sign_of_a_minor(tmp_path, age):
    c, asked = one_by_one(tmp_path, age)
    assert c.ask(b"x", ["kite"]) == Answer(False)
    assert asked == [jc.ASK_AGE]  # and nothing more is asked


@pytest.mark.parametrize("text", ["Open 9 to 5 o'clock", "35 years old", "age 34", "Est. 1917"])
def test_other_numbers_are_not_ages_under_18(text):
    assert jc.age_clear(json.dumps({"text": text, "age": "nobody shown"}))


def test_one_by_one_holds_unless_sure_of_no(tmp_path):
    c, _ = one_by_one(tmp_path, ADULT, minor=(0.2, 0.8))
    assert c.ask(b"x", ["kite"]) == Answer(False)


def test_one_by_one_unreadable_answers_are_failures(tmp_path):
    for age in ("", "[]", '{"age": "over 40"}', '{"text": "a'):
        c, _ = one_by_one(tmp_path, age)
        with pytest.raises(JudgeError):
            c.ask(b"x", ["kite"])
    c, _ = one_by_one(tmp_path, ADULT, minor=(0.01, 0.02))  # neither yes nor no
    with pytest.raises(JudgeError):
        c.ask(b"x", ["kite"])
    for bad in ({}, {"logprobs": None}, {"logprobs": {"content": []}}):
        with pytest.raises(JudgeError):
            jc.yes_share(bad)


def test_joycaption_is_asked_one_by_one(tmp_path):
    for model, kind in (("joycaption", jc.OneByOneClient), (MODEL, JudgeClient)):
        with jc.client_for(model, tmp_path, timeout_s=1) as c:
            assert type(c) is kind
        get(model)  # in the catalogue
        assert model in JudgeConfig().models


# -- the safety gate ------------------------------------------------------------------


def look(conn, c2, aid: str) -> Look:  # noqa: ANN001
    m = jjob.load(c2)
    return tjob._Planner(conn, c2, "main", m, tjob.model_versions(conn, m), None).look(aid)[0]


def test_only_cleared_pictures_may_be_seen(env, conn, monkeypatch):
    c2, _, _, ids = env
    on(conn)
    assert look(conn, c2, ids[0]) is Look.CLEARED
    with tx(conn):
        conn.execute("DELETE FROM scores WHERE asset_id = ?", (ids[1],))
        safety.hold(conn, "main", ids[2], "ocr")
    tag(conn, ids[4], {"sky": 0.9, "child": 0.3})
    assert look(conn, c2, ids[1]) is Look.NOT_CLEARED
    assert look(conn, c2, ids[2]) is Look.HELD
    assert look(conn, c2, ids[4]) is Look.FLAGGED
    monkeypatch.setattr(tjob, "safety_models", lambda c, v: frozenset())
    assert look(conn, c2, ids[0]) is Look.NOT_CLEARED  # no such model at all
    monkeypatch.setattr(tjob, "safety_models", lambda c, v: frozenset({TAGGER}))
    monkeypatch.setattr(tjob, "detector_models", lambda c, v: frozenset({TAGGER}))
    assert look(conn, c2, ids[0]) is Look.NOT_CLEARED  # only a detector


def test_a_judge_named_in_the_mapping_is_not_a_safety_model(env, conn, monkeypatch):
    """A rule that names the judge must not make it the model that clears pictures."""
    c2, _, _, ids = env
    path = Path(c2.tagging.mapping)
    path.write_text(
        MAPPING.replace(TAGGER, "absent-tagger")
        + f'[[labels]]\nmodel = "{MODEL}"\nlabel = "x"\ntag = "Scene/X"\n'
    )
    m = jjob.load(c2)
    for switched_on in (False, True):
        state.set_on(conn, MODEL, switched_on)
        assert tjob.model_versions(conn, m) == {}
        assert look(conn, c2, ids[0]) is Look.NOT_CLEARED
    # Nor when it is handed over as an ordinary model, by its own manifest.
    assert tjob.safety_models(c2, {MODEL: "1.0.0"}) == frozenset()
    # Nor do its stored answers count as another model's.
    with tx(conn):
        scores.put(conn, "main", ids[0], "stray", "1.0.0", {"q1": 0.9}, asked="s")
    monkeypatch.setattr(tjob, "safety_models", lambda c, v: frozenset({"stray"}))
    p = tjob._Planner(conn, c2, "main", m, {"stray": "1.0.0"}, None)
    assert p.look(ids[0])[0] is Look.NOT_CLEARED


def test_no_picture_is_fetched_before_it_is_cleared(env, conn, clock, monkeypatch):
    c2, client, _, ids = env
    on(conn)
    with tx(conn):
        conn.execute("DELETE FROM scores")
    fetched: list[str] = []
    real = client.preview
    monkeypatch.setattr(client, "preview", lambda a: (fetched.append(a), real(a))[1])
    model = StandIn()
    _, res = go(conn, c2, client, clock, model=model)
    assert res.state is JobState.DONE and fetched == [] and model.seen == []
    assert res.report["pictures_not_cleared"] == N
    # And the model was never even loaded for it.
    assert L.read_lease(c2.captions.run_dir) is None and kv_get(conn, state.TESTED_KV) is None


def test_pictures_left_alone_are_never_shown_to_the_model(env, conn, clock):
    """On the leave-alone list, or of someone who was under 18 (see test_leave.py)."""
    from siftar.leave import store as leave

    c2, client, immich, ids = env
    on(conn)
    who = immich.person([ids[0]], born="1980-06-01")
    leave.add(conn, "main", leave.Kind.PERSON, who, "Siftar")
    immich.person([ids[1]], born="2015-06-01")
    looked: list[str] = []
    real = client.preview
    client.preview = lambda a: (looked.append(a), real(a))[1]
    _, res = go(conn, c2, client, clock)
    assert res.state is JobState.DONE and res.report["assets_left_alone"] == 1
    assert set(looked) == set(ids[2:])


def test_the_gate_is_checked_again_for_every_picture(env, conn, clock):
    """A flag stored after the run began still keeps the picture from the model."""
    c2, client, _, ids = env
    on(conn)

    class Flags(StandIn):
        def say(self, i: int, texts: list[str]) -> Answer:
            for aid in ids:
                tag(conn, aid, {"sky": 0.1, "child": 0.9})
            return super().say(i, texts)

    model = Flags()
    _, res = go(conn, c2, client, clock, model=model)
    assert len(model.seen) == 1 and res.report["assets_safety_skipped"] == N - 1


# -- dry run and live run ----------------------------------------------------------------


def test_off_by_default_and_live_needs_a_dry_run(env, conn, clock):
    c2, client, _, _ = env
    with pytest.raises(SwitchedOff):
        go(conn, c2, client, clock)
    on(conn)
    with pytest.raises(DryRunRequired):
        go(conn, c2, client, clock, live=True)


def test_dry_run_keeps_only_counts(env, conn, clock):
    c2, client, immich, ids = env
    on(conn)
    before = conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
    _, res = go(conn, c2, client, clock, now=DAY)  # any time of day
    c = res.report.counts()
    assert res.state is JobState.DONE
    assert c["pictures_judged"] == N - 1 and c["pictures_held"] == 1
    assert c["videos_skipped"] == 2 and c["questions_asked"] == 4
    assert c["tags_reaching_agreement"] == 2  # the sky it backs, and the tag allowed alone
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM safety_holds").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0
    assert L.read_lease(c2.captions.run_dir) is None


def test_live_run_stores_answers_and_the_tag_job_uses_them(env, conn, clock):
    c2, client, immich, ids = env
    tag_now(conn, c2, client, clock)
    assert not tags(immich, ids[0])  # Scene needs two models, and there is one
    assert tags(immich, ids[1]) == {"Siftar/Object/Kitestring"}
    before = tag_rules_version(conn, c2.tagging.mapping, "main")
    on(conn)
    assert tag_rules_version(conn, c2.tagging.mapping, "main") != before  # new dry run needed
    go(conn, c2, client, clock)
    _, res = go(conn, c2, client, clock, live=True)
    assert res.state is JobState.DONE and res.report["pictures_judged"] == N - 1
    assert tags(immich, ids[1]) == {"Siftar/Object/Kitestring"}  # it wrote no tag itself
    _, res = tag_now(conn, c2, client, clock)
    assert tags(immich, ids[0]) == {"Siftar/Scene/Skylark"}  # the tagger and the judge agree
    assert tags(immich, ids[2]) == {"Siftar/Object/Marblerun"}  # allowed alone
    assert tags(immich, ids[4]) == tags(immich, ids[5]) == set()  # "maybe"; judge only
    assert res.report["tags_only_second_opinion"] == 2
    # Switched off again, its answers stop counting.
    state.set_on(conn, MODEL, False)
    tag_now(conn, c2, client, clock)
    assert not tags(immich, ids[0]) and not tags(immich, ids[2])


def test_held_picture_loses_siftars_tags_and_undo_keeps_them_off(env, conn, clock):
    c2, client, immich, ids = env
    path = Path(c2.tagging.mapping)
    path.write_text(MAPPING.replace("min_sources = 2", "min_sources = 1"))
    tag_now(conn, c2, client, clock)
    immich.set_description(ids[3], "my words")
    from siftar.describe.writer import DescribeWriter
    from siftar.rails import WriteBudget, WriteLimits
    from siftar.safelog import Report

    j = create_job(conn, JobKind.CAPTION, JobMode.LIVE, instance="main")
    with tx(conn):
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (j,))
    DescribeWriter(
        conn,
        client,
        "main",
        Kind.CAPTION,
        job_id=j,
        live=True,
        budget=WriteBudget(WriteLimits()),
        report=Report(JobKind.CAPTION),
        model="m",
    ).apply(ids[3], "my words", "A grey wall.", 1)
    assert tags(immich, ids[3]) and "[Siftar" in immich.description(ids[3])
    on(conn)
    go(conn, c2, client, clock)
    job, res = go(conn, c2, client, clock, live=True)
    assert safety.held(conn, "main", ids[3]) and res.report["pictures_held"] == 1
    assert not tags(immich, ids[3]) and immich.description(ids[3]) == "my words"
    assert scores.asked(conn, "main", ids[3], MODEL, "1.0.0-p1") is None
    _, und = run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    assert und.state is JobState.DONE and und.report["tags_kept_off_for_safety"] == 1
    assert not tags(immich, ids[3])
    tag_now(conn, c2, client, clock)
    assert not tags(immich, ids[3])


def test_a_hold_that_was_cut_off_is_tidied_up_next_time(env, conn, clock):
    c2, client, immich, ids = env
    Path(c2.tagging.mapping).write_text(MAPPING.replace("min_sources = 2", "min_sources = 1"))
    tag_now(conn, c2, client, clock)
    on(conn)
    go(conn, c2, client, clock)
    with tx(conn):  # held, but the run stopped before its tags came off
        safety.hold(conn, "main", ids[3], "judge")
    model = StandIn()
    go(conn, c2, client, clock, live=True, model=model)
    assert not tags(immich, ids[3]) and 3 not in model.seen


@pytest.mark.parametrize("cut_off", [False, True])
def test_a_held_picture_loses_what_an_ai_app_put_on(env, conn, clock, cut_off):
    """Also when nothing of Siftar's own is on it, and after a cut-off hold."""
    from ai_helpers import ai_app_put

    c2, client, immich, ids = env
    aid = ai_app_put(conn, client, ids[3], "Siftar/Scene/Sun")
    on(conn)
    go(conn, c2, client, clock)
    if cut_off:
        with tx(conn):
            safety.hold(conn, "main", ids[3], "judge")
    go(conn, c2, client, clock, live=True)
    assert safety.held(conn, "main", ids[3])
    assert not tags(immich, ids[3]) and ids[3] not in client.album_members(aid)


def test_a_new_tag_asks_only_the_new_question(env, conn, clock):
    c2, client, _, ids = env
    on(conn)
    go(conn, c2, client, clock)
    go(conn, c2, client, clock, live=True)
    model = StandIn()
    go(conn, c2, client, clock, live=True, model=model)
    assert model.seen == []  # nothing left to ask
    with Path(c2.tagging.mapping).open("a") as fh:
        fh.write('[[labels]]\nmodel = "example-tagger"\nlabel = "l"\ntag = "Object/Lamp"\n')
    with pytest.raises(DryRunRequired):
        go(conn, c2, client, clock, live=True)
    go(conn, c2, client, clock)
    go(conn, c2, client, clock, live=True, model=model)
    assert len(model.seen) == N - 1 and all(a == ["Object: Lamp"] for a in model.asked)
    _, kept = scores.asked(conn, "main", ids[0], MODEL, "1.0.0-p1")
    assert list(kept.values()) == [state.SURE]  # the earlier answer is still there


def test_pictures_it_can_help_with_go_first(env, conn, clock):
    c2, client, _, _ = env
    on(conn)
    go(conn, c2, client, clock)
    model = StandIn()
    go(conn, c2, client, clock, live=True, model=model)
    # 0 and 3 have a tagger waiting for a second model to agree.
    assert sorted(model.seen[:2]) == [0, 3] and sorted(model.seen) == list(range(N))


# -- never alone ------------------------------------------------------------------------------


def _alone(**extra) -> Mapping:  # noqa: ANN003
    rules = [{"model": m, "label": "k", "tag": "Object/Kite"} for m in ("t", "j1", "j2")]
    return Mapping.model_validate({"labels": rules, **extra})


def _out(model: str, judge: bool) -> ModelScores:
    return ModelScores(model, {"k": 0.9}, judge=judge)


def test_judges_alone_never_add_a_tag():
    for m in (_alone(), _alone(min_sources={"Object/Kite": 2})):  # one is enough; two judges
        p = plan_tags([_out("j1", True), _out("j2", True)], m, parent="Siftar", max_per_asset=9)
        assert p.tags == frozenset() and p.judge_only == 1


def test_a_judge_backs_a_tagger_and_can_be_allowed_alone():
    two = _alone(min_sources={"Object/Kite": 2})
    p = plan_tags([_out("t", False), _out("j1", True)], two, parent="Siftar", max_per_asset=9)
    assert p.tags == {"Siftar/Object/Kite"} and p.judge_only == 0
    p = plan_tags([_out("t", False)], two, parent="Siftar", max_per_asset=9)
    assert p.tags == frozenset() and p.short_of_agreement == 1
    ok = _alone(judge_alone={"Object/Kite": True})
    p = plan_tags([_out("j1", True)], ok, parent="Siftar", max_per_asset=9)
    assert p.tags == {"Siftar/Object/Kite"}


def _merged(*outs: ModelScores, mapping: Mapping, **layer):  # noqa: ANN003, ANN202
    la = Layer(merges={"Object/Kite": "Toy/Kite"}, **layer)
    return plan_tags(list(outs), mapping, parent="Siftar", max_per_asset=9, layer=la)


def test_never_alone_holds_for_merged_tags_too():
    judge, tagger = _out("j1", True), _out("t", False)
    toy = {"families": {"Object": {}, "Toy": {}}}
    p = _merged(judge, mapping=_alone(**toy))
    assert p.tags == frozenset() and p.judge_only == 1
    # The entry of the tag that was merged away still holds...
    ok = _alone(**toy, judge_alone={"Object/Kite": True})
    assert _merged(judge, mapping=ok).tags == {"Siftar/Toy/Kite"}
    # ...unless the tag it is written as says otherwise.
    no = _alone(**toy, judge_alone={"Object/Kite": True, "Toy/Kite": False})
    assert _merged(judge, mapping=no).tags == frozenset()
    # Agreement asked for on the page counts for a judge like for any model.
    two = {"agreement": {"Toy/Kite": 2}}
    assert _merged(tagger, mapping=_alone(**toy), **two).tags == frozenset()
    assert _merged(tagger, judge, mapping=_alone(**toy), **two).tags == {"Siftar/Toy/Kite"}


def test_being_allowed_alone_doesnt_spread_to_the_tag_it_is_merged_into():
    rules = [
        {"model": "j1", "label": "k", "tag": "Toy/Kite"},
        {"model": "t", "label": "k", "tag": "Object/Kite"},
    ]
    m = Mapping.model_validate({"labels": rules, "judge_alone": {"Object/Kite": True}})
    assert _merged(_out("j1", True), mapping=m).tags == frozenset()


def test_what_the_page_saved_decides_whether_it_can_change_a_tag():
    m = _alone()
    qs = questions.build(m, b"k")
    assert not questions.can_change_a_tag(m, Layer(), qs)
    assert questions.can_change_a_tag(m, Layer(agreement={"Object/Kite": 2}), qs)
    merged = {"Object/Kite": "Toy/Kite"}
    assert questions.can_change_a_tag(m, Layer(merges=merged, agreement={"Toy/Kite": 2}), qs)
    # A setting on a tag that was merged away does nothing.
    assert not questions.can_change_a_tag(m, Layer(merges=merged, agreement={"Object/Kite": 2}), qs)
    ok = _alone(judge_alone={"Object/Kite": True})
    assert questions.can_change_a_tag(ok, Layer(merges=merged), qs)


def test_saved_agreement_and_merges_reach_the_page_the_job_and_the_plan(env, conn, clock):
    c2, client, _, ids = env
    path = Path(c2.tagging.mapping)
    path.write_text(
        MAPPING.replace("min_sources = 2", "min_sources = 1").replace(
            '"Object/Marblerun" = true', ""
        )
    )
    on(conn)
    assert not view(conn, c2)["can_change_a_tag"]
    _, res = go(conn, c2, client, clock)
    assert res.report["judge_changes_nothing"] == 1
    changes = [
        {"op": "merge", "tags": ["Scene/Beach"], "into": "Scene/Skylark"},
        {"op": "agree", "tag": "Scene/Skylark", "models": 2},
    ]
    tag_layer.save(conn, c2, {"base": None, "changes": changes})
    assert view(conn, c2)["can_change_a_tag"]
    _, res = go(conn, c2, client, clock)
    assert "judge_changes_nothing" not in res.report.counts()
    assert res.report["tags_reaching_agreement"] == 1  # picture 0: tagger and judge
    model = StandIn()
    go(conn, c2, client, clock, live=True, model=model)
    assert sorted(model.seen[:2]) == [0, 3]  # those waiting for a second model go first
    m = jjob.load(c2)
    p = tjob._Planner(conn, c2, "main", m, tjob.model_versions(conn, m), None).plan(ids[0])
    assert p.tags == {"Siftar/Scene/Skylark"}


def test_a_flag_from_a_model_that_is_off_keeps_a_picture_from_it(env, conn, clock):
    c2, client, _, ids = env
    tag(conn, ids[0], {"child": 0.4}, model="switched-off-model")
    on(conn)
    model = StandIn()
    go(conn, c2, client, clock, model=model)
    go(conn, c2, client, clock, live=True, model=model)
    assert 0 not in model.seen and 1 in model.seen


def test_answers_are_held_back_while_no_safety_model_has_looked(env, conn, clock, monkeypatch):
    c2, client, _, ids = env
    on(conn)
    go(conn, c2, client, clock)
    go(conn, c2, client, clock, live=True)
    m = jjob.load(c2)
    monkeypatch.setattr(tjob, "safety_models", lambda c, v: frozenset())
    p = tjob._Planner(conn, c2, "main", m, tjob.model_versions(conn, m), None).plan(ids[2])
    assert p.tags == frozenset() and p.judge_held == 1


# -- time, turns and trouble ---------------------------------------------------------------------


def ready_to_go(env, conn, clock):  # noqa: ANN001, ANN201
    c2, client, _, _ = env
    on(conn)
    go(conn, c2, client, clock)
    return c2, client


def test_live_runs_wait_for_the_night_unless_all_day(env, conn, clock):
    c2, client = ready_to_go(env, conn, clock)
    job, res = go(conn, c2, client, clock, live=True, now=DAY)
    assert res.reason is PauseReason.NIGHT_WINDOW
    state.set_flag(conn, state.ALLDAY_KV, True)
    _, res = go(conn, c2, client, clock, live=True, now=DAY, job_id=job)
    assert res.state is JobState.DONE


def test_it_gives_way_and_goes_on(env, conn, clock, monkeypatch):
    c2, client = ready_to_go(env, conn, clock)
    monkeypatch.setattr(jjob, "BATCH", 2)
    other = create_job(conn, JobKind.TAG, JobMode.DRY_RUN, instance="main")
    model = StandIn()
    job, res = go(conn, c2, client, clock, live=True, model=model)
    assert res.reason is PauseReason.JUDGE_TURN and model.seen == []
    assert nightly.tend(conn, c2, now=lambda: NIGHT) is None  # the other job is first
    with tx(conn):
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (other,))
    assert nightly.tend(conn, c2, now=lambda: NIGHT) == job
    # Its own turn is limited too. The model stays loaded for a while.
    t = [NIGHT]

    class Slow(StandIn):
        def say(self, i: int, texts: list[str]) -> Answer:
            t[0] += dt.timedelta(minutes=10)
            return super().say(i, texts)

    slow = Slow()
    _, res = go(conn, c2, client, clock, live=True, job_id=job, model=slow, now=lambda: t[0])
    assert res.reason is PauseReason.JUDGE_TURN and len(slow.seen) == 2
    lease = L.read_lease(c2.captions.run_dir)
    assert lease is not None and lease.until > t[0].timestamp()
    _, res = go(conn, c2, client, clock, live=True, job_id=job, model=model)
    assert res.state is JobState.DONE and len(model.seen) == N - 2
    assert res.report["pictures_judged"] == N - 1


def test_the_night_ends_and_the_model_stops(env, conn, clock):
    c2, client = ready_to_go(env, conn, clock)
    t = [NIGHT]

    class Dawn(StandIn):
        def say(self, i: int, texts: list[str]) -> Answer:
            t[0] = DAY
            return super().say(i, texts)

    _, res = go(conn, c2, client, clock, live=True, model=Dawn(), now=lambda: t[0])
    assert res.reason is PauseReason.NIGHT_WINDOW
    assert L.read_lease(c2.captions.run_dir) is None


def test_switching_off_and_stopping(env, conn, clock):
    c2, client = ready_to_go(env, conn, clock)

    class Off(StandIn):
        def say(self, i: int, texts: list[str]) -> Answer:
            state.set_on(conn, MODEL, False)
            return super().say(i, texts)

    _, res = go(conn, c2, client, clock, live=True, model=Off())
    assert res.reason is PauseReason.OPERATOR
    on(conn)
    # Asked to stop while the model is still loading.
    L.write_status(c2.captions.run_dir, L.Status("starting", model=f"{MODEL}@1.0.0"))
    job = create_job(
        conn,
        JobKind.JUDGE,
        JobMode.LIVE,
        instance="main",
        rules_version=jjob.version(conn, c2, MODEL),
    )
    raw = c2.model_dump(mode="json")
    raw["judge"]["start_timeout_s"] = 60
    calls = []

    def sleep(s: float) -> None:
        calls.append(s)
        with tx(conn):
            ask_stop(conn, job)

    clock.sleep = sleep
    _, res = go(conn, Config.model_validate(raw), client, clock, live=True, job_id=job)
    assert res.state is JobState.FAILED and res.reason is PauseReason.OPERATOR and calls


def test_captioner_missing_or_failing_pauses(env, conn, clock):
    c2, client = ready_to_go(env, conn, clock)
    run = c2.captions.run_dir
    L.write_status(run, L.Status("failed", model=f"{MODEL}@1.0.0", code="not_enough_memory"))
    job, res = go(conn, c2, client, clock, live=True)
    assert res.reason is PauseReason.CAPTIONER_NOT_READY
    assert res.report["captioner.not_enough_memory"] == 1
    (run / L.STATUS).unlink()  # never started
    _, res = go(conn, c2, client, clock, live=True)
    assert res.reason is PauseReason.CAPTIONER_NOT_READY
    # Tried again, but not at once.
    soon = dt.datetime.now(UTC)
    state.set_flag(conn, state.ALLDAY_KV, True)
    assert nightly.tend(conn, c2, now=lambda: soon) is None
    assert nightly.tend(conn, c2, now=lambda: soon + dt.timedelta(hours=1)) == job


def test_a_model_that_fails_the_shapes_test_is_shown_no_picture(env, conn, clock):
    c2, client, _, _ = env
    on(conn)

    class Blind(StandIn):
        def ask(self, jpeg: bytes, texts) -> Answer:  # noqa: ANN001
            if tuple(texts) == selftest.TAGS:
                return Answer(True, frozenset({4}))
            return super().ask(jpeg, texts)

    model = Blind()
    _, res = go(conn, c2, client, clock, model=model)
    assert res.reason is PauseReason.JUDGE_ANSWERS and model.seen == []


def test_answers_that_cant_be_read_stop_the_run(env, conn, clock):
    c2, client, _, _ = env
    on(conn)

    class Garbage(StandIn):
        def say(self, i: int, texts: list[str]) -> Answer:
            raise JudgeError()

    model = Garbage()
    _, res = go(conn, c2, client, clock, model=model)
    assert res.reason is PauseReason.JUDGE_ANSWERS and len(model.seen) == jjob.BAD_ANSWERS
    assert conn.execute("SELECT COUNT(*) FROM safety_holds").fetchone()[0] == 0


def test_too_many_holds_pause_until_the_operator_has_looked(env, conn, clock, monkeypatch):
    c2, client = ready_to_go(env, conn, clock)
    monkeypatch.setattr(jjob, "HOLD_MIN", 2)

    class Nervous(StandIn):
        def say(self, i: int, texts: list[str]) -> Answer:
            return Answer(False)

    job, res = go(conn, c2, client, clock, live=True, model=Nervous())
    assert res.reason is PauseReason.JUDGE_HOLDS
    n = "SELECT COUNT(*) FROM safety_holds"
    assert conn.execute(n).fetchone()[0] == 2
    assert nightly.tend(conn, c2, now=lambda: NIGHT) is None  # not by itself
    _, res = go(conn, c2, client, clock, live=True, job_id=job)
    assert res.reason is PauseReason.JUDGE_HOLDS  # nor by a plain Continue
    _, res = go(conn, c2, client, clock, live=True, job_id=job, confirm=True, model=Nervous())
    assert res.state is JobState.DONE
    assert conn.execute(n).fetchone()[0] == N  # the rule itself never got looser


def test_every_night_starts_one_run_a_day(env, conn, clock):
    c2, client, _, _ = env
    on(conn)
    state.set_flag(conn, state.NIGHTLY_KV, True)
    now = dt.datetime.now(UTC).replace(hour=2, minute=0)
    assert nightly.tend(conn, c2, now=lambda: now) is None  # no dry run yet
    go(conn, c2, client, clock)
    assert nightly.tend(conn, c2, now=lambda: now.replace(hour=12)) is None
    job = nightly.tend(conn, c2, now=lambda: now)
    assert job is not None
    _, res = go(conn, c2, client, clock, live=True, job_id=job)
    assert res.state is JobState.DONE
    assert nightly.tend(conn, c2, now=lambda: now) is None
    state.set_on(conn, MODEL, False)
    assert not state.flag(conn, state.NIGHTLY_KV)  # off with the last model


def test_worker_waits_when_switched_off_or_the_tags_changed(env, conn, clock):
    from siftar import worker

    c2, client = ready_to_go(env, conn, clock)
    v = jjob.version(conn, c2, MODEL)
    with Path(c2.tagging.mapping).open("a") as fh:
        fh.write('[[labels]]\nmodel = "example-tagger"\nlabel = "l"\ntag = "Object/Lamp"\n')
    row = "SELECT state, pause_reason FROM jobs WHERE id = ?"
    for is_on, mode in ((True, JobMode.LIVE), (False, JobMode.DRY_RUN)):
        state.set_on(conn, MODEL, is_on)
        job = create_job(
            conn,
            JobKind.JUDGE,
            mode,
            instance="main",
            rules_version=v,
            params={"model": MODEL},
        )
        worker.run_one(conn, c2, client_factory=lambda c, i: client)
        assert tuple(conn.execute(row, (job,)).fetchone()) == ("paused", "rules_changed")


# -- privacy ------------------------------------------------------------------------------------


def test_tag_names_and_questions_never_leave_the_mapping(env, conn, clock, logbuf):
    c2, client, _, _ = env
    on(conn)
    go(conn, c2, client, clock)
    _, res = go(conn, c2, client, clock, live=True)
    dump = "\n".join(conn.iterdump())
    import zlib

    for (blob,) in conn.execute("SELECT output FROM scores WHERE model = ?", (MODEL,)):
        dump += zlib.decompress(blob).decode()
    run = "".join(p.read_text() for p in c2.captions.run_dir.iterdir())
    for text in (dump, logbuf.getvalue(), res.report.to_json(), run):
        assert not any(w.lower() in text.lower() for w in WORDS)


# -- the captioner: memory -------------------------------------------------------------------------


def test_memory_is_the_smaller_of_limit_and_free(tmp_path):
    cg, mi = tmp_path / "max", tmp_path / "meminfo"
    assert memory_mb(cg, mi) is None
    mi.write_text("MemTotal: 1 kB\nMemAvailable:   41943040 kB\n")
    cg.write_text("max\n")
    assert memory_mb(cg, mi) == 40960
    cg.write_text(str(6 * 1024**3))
    assert memory_mb(cg, mi) == 6144


def test_a_model_that_does_not_fit_is_refused_before_it_starts(env):
    c2, _, _, _ = env
    started = []
    sup = Supervisor(c2, memory=lambda: 6144, popen=lambda *a, **k: started.append(a))
    sup.start(L.Lease(MODEL, "1.0.0", "cpu", 1e12))
    st = L.read_status(c2.captions.run_dir)
    assert st is not None and st.state == "failed" and st.code == Code.NOT_ENOUGH_MEMORY.value
    assert started == []


def test_server_is_told_not_to_think_aloud(cfg, tmp_path):
    a = command(cfg, tmp_path, tmp_path, tmp_path, tmp_path, gpu=False)
    assert a[a.index("--reasoning") + 1] == "off" and a[a.index("-c") + 1] == "8192"


def test_catalogue_entry_is_pinned_and_says_what_it_needs():
    e = get(MODEL)
    assert e.manifest.locked and e.manifest.license == "apache-2.0"
    card = e.card()
    assert card["bytes"] == 36_910_737_824 and card["ram_bytes"] == 28000 * 1024**2


# -- the page's API -----------------------------------------------------------------


def test_api(env, conn):
    from starlette.testclient import TestClient

    from siftar.api.app import create_app

    c2, _, _, _ = env
    key = "k" * 24
    auth = {"authorization": f"Bearer {key}"}
    job = {"kind": "judge", "instance": "main", "model": MODEL}
    with TestClient(create_app(c2, admin_key=key)) as http:

        def post(path: str, body: dict) -> tuple[int, dict]:
            r = http.post(path, headers=auth, json=body)
            return r.status_code, r.json()

        v = http.get("/api/judge", headers=auth).json()
        assert [m["on"] for m in v["models"]] == [False, False] and v["tags_asked"] == 4
        assert v["can_change_a_tag"] and not any(w in json.dumps(v) for w in WORDS)
        assert post("/api/jobs", job) == (409, {"error": "judge_off"})
        assert post("/api/jobs", {**job, "model": "other"})[1]["error"] == "judge_unknown"
        assert post("/api/judge", {"allday": True}) == (409, {"error": "judge_off"})
        code, v = post("/api/judge", {"model": MODEL, "on": True, "allday": True})
        assert code == 200 and v["models"][0]["on"] and v["allday"]
        assert post("/api/judge", {"model": "other", "on": True})[0] == 422
        code, r = post("/api/jobs", job)
        assert code == 201
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET state = 'paused', pause_reason = 'judge_turn' WHERE id = ?",
                (r["job"],),
            )
        assert http.get("/api/status", headers=auth).json()["waiting"] == []
        p = http.get(f"/api/jobs/{r['job']}/plan", headers=auth).json()
        assert p["job"]["model"] == MODEL and not p["can_write"]
        assert "judge_not_alone" in {c["name"] for c in p["checks"]}


def test_state_key_is_the_databases_own(env, conn):
    c2, _, _, _ = env
    assert questions.build(jjob.load(c2), dstate.key(conn))


def test_the_tag_map_counts_what_a_tag_run_writes(env, conn, clock):
    from siftar.tagging import tagmap

    c2, client, immich, ids = env

    def compare() -> dict[str, int]:
        tag_now(conn, c2, client, clock)
        assert tagmap.run_count_job(conn, c2, "main")[1].state is JobState.DONE
        v = tagmap.view(conn, c2, "main")
        got = {t: n for t, n in zip(v["tags"], v["items"], strict=True) if n}
        written = [t.removeprefix("Siftar/") for a in ids for t in tags(immich, a)]
        assert got == {t: written.count(t) for t in set(written)}
        # Counts and names only: never a question's hashed label.
        asked = {q.label for q in _q(key=dstate.key(conn))}
        assert not asked & {label for _, _, label, _ in v["labels"]}
        return got

    before = compare()  # no second opinion yet: Scene needs two models
    assert "Scene/Skylark" not in before and "Object/Marblerun" not in before
    on(conn)
    go(conn, c2, client, clock)
    go(conn, c2, client, clock, live=True)
    assert not tagmap.view(conn, c2, "main")["counted"]["current"]
    after = compare()
    assert after["Scene/Skylark"] == 1  # the tagger and the second opinion agree
    assert after["Object/Marblerun"] == 1  # allowed alone
    state.set_on(conn, MODEL, False)
    assert compare() == before


def test_a_stopped_run_can_go_on_until_its_settings_change(env, conn, clock):
    from siftar import carry_on
    from siftar.jobs import job_row, stop_now

    c2, _ = ready_to_go(env, conn, clock)
    job = create_job(
        conn,
        JobKind.JUDGE,
        JobMode.LIVE,
        instance="main",
        rules_version=jjob.version(conn, c2, MODEL),
        params={"model": MODEL},
    )
    with tx(conn):
        stop_now(conn, job_row(conn, job), keep=True)
        assert carry_on.refusal(conn, c2, job_row(conn, job)) is None
    state.set_on(conn, MODEL, False)
    assert carry_on.refusal(conn, c2, job_row(conn, job)) == "stopped_changed"
