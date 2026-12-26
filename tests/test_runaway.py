"""Tags on nearly everything: the dry run names them, the operator answers, and
a real run stops only at a tag without an answer. Made-up tags only."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient
from test_api import AUTH, KEY
from test_autotag import _later, _make_env
from test_tagging import Env, _cfg

from siftar import autotag
from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.instances import make_client
from siftar.jobs import (
    JobKind,
    JobMode,
    JobState,
    ask_stop,
    create_job,
    dismiss,
    job_row,
    recent_dry_run,
    set_state,
)
from siftar.leave import store as leave_store
from siftar.rails import PauseReason, RailTripped, SameTagNote, SameTagStop
from siftar.tagging import layer as tag_layer
from siftar.tagging import runaway
from siftar.tagging.job import DryRunRequired, TagsUnanswered, run_tag_job, tag_rules_version
from siftar.tagging.undo import run_undo
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.worker import run_one

SKY, BEACH, DOG = "Scene/Sky", "Scene/Beach", "Animal/Dog"


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    c = _cfg(cfg, same_tag_min_assets=5, same_tag_ratio=0.8)
    e = Env(c, conn, breaker, clock, tmp_path, MockImmich(n_images=12))
    for i in range(12):
        e.score(i, {"sky": 0.9, "dog": 0.9 if i % 2 else 0.0})
    yield e
    e.client.close()


def names(conn, jid) -> list[str]:
    doc = runaway.found(job_row(conn, jid))
    return [t for t, _, _ in doc["tags"]] if doc else []


def say(conn, jid, tag, answer) -> None:
    with tx(conn):
        runaway.answer(conn, job_row(conn, jid), tag, answer)


# -- the check -----------------------------------------------------------------------


def test_a_right_tag_never_hides_the_next_one():
    s = SameTagStop(ratio=0.9, min_assets=5)
    s.ignore = frozenset({"a"})
    for _ in range(4):
        s.observe(["a", "b"])
    with pytest.raises(RailTripped):
        s.observe(["a", "b"])
    assert s.over == {"b"}


@pytest.mark.parametrize("n_early", [5, 9, 30])
def test_a_dry_run_notes_what_a_real_run_would_stop_on(n_early):
    items = [["a", "b"] if i < n_early else ["b"] if i % 3 else [] for i in range(40)]
    note, stop = SameTagNote(0.9, 5), SameTagStop(0.9, 5)
    for x in items:
        note.observe(x)
    with pytest.raises(RailTripped):
        for x in items:
            stop.observe(x)
    assert stop.over <= note.over == {"a", "b"}
    assert note.count("a") == n_early and note.assets == 40


# -- the flow ------------------------------------------------------------------------


def test_the_dry_run_finishes_and_names_the_tag(env, logbuf):
    jid, res = env.run(False)
    assert res.state is JobState.DONE and env.immich.writes == 0
    doc = runaway.found(job_row(env.conn, jid))
    ((tag, n, ids),) = doc["tags"]
    assert (tag, n, doc["items"]) == (SKY, 12, 12)
    assert len(ids) == runaway.EXAMPLES and set(ids) <= set(env.ids)
    row = job_row(env.conn, jid)
    assert "Sky" not in row["counters"] and "Sky" not in logbuf.getvalue()
    with pytest.raises(TagsUnanswered):
        env.run(True)


def test_right_keeps_the_dry_run_and_can_be_taken_back(env):
    jid, _ = env.run(False)
    say(env.conn, jid, SKY, runaway.Answer.RIGHT)
    _, res = env.run(True)
    assert res.state is JobState.DONE
    assert all("Siftar/Scene/Sky" in env.siftar_tags(i) for i in range(12))
    # Another dry run lists it with its answer, and doesn't ask again.
    jid, _ = env.run(False)
    assert names(env.conn, jid) == [SKY]
    assert runaway.state(env.conn, job_row(env.conn, jid)) == "right"
    say(env.conn, jid, SKY, None)
    with pytest.raises(TagsUnanswered):
        env.run(True)


def test_a_real_run_still_stops_at_a_tag_without_an_answer(env):
    jid, _ = env.run(False)
    say(env.conn, jid, SKY, runaway.Answer.RIGHT)
    # The dogs are everywhere by the time it is written.
    for i in range(12):
        env.score(i, {"sky": 0.9, "dog": 0.9})
    live, res = env.run(True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.SAME_TAG
    assert names(env.conn, live) == [DOG]
    assert sum(bool(env.siftar_tags(i)) for i in range(12)) == 4  # as before: not the fifth
    say(env.conn, live, DOG, runaway.Answer.RIGHT)
    _, res = env.run(True, job_id=live)
    assert res.state is JobState.DONE and names(env.conn, live) == []


def test_leave_out_needs_a_new_dry_run_and_takes_the_tag_off(env):
    jid, _ = env.run(False)
    say(env.conn, jid, SKY, runaway.Answer.RIGHT)
    env.run(True)
    say(env.conn, jid, SKY, runaway.Answer.OUT)
    with pytest.raises(DryRunRequired):
        env.run(True)
    mine = env.immich.asset_ids()[0]
    before = {t for t in env.immich.tag_values(mine) if not t.startswith("Siftar/")}
    jid, dry = env.run(False)
    assert dry.report["tags_left_out_by_you"] == 12 and dry.report["tags_removed"] == 12
    assert names(env.conn, jid) == []
    live, res = env.run(True, force_shift=True)
    assert res.state is JobState.DONE
    assert not any("Siftar/Scene/Sky" in env.siftar_tags(i) for i in range(12))
    assert "Siftar/Animal/Dog" in env.siftar_tags(1)
    assert before == {t for t in env.immich.tag_values(mine) if not t.startswith("Siftar/")}
    run_undo(env.conn, env.cfg, "main", env.client, live, live=True)
    assert all("Siftar/Scene/Sky" in env.siftar_tags(i) for i in range(12))


def test_leave_out_meets_the_shift_check(env):
    jid, _ = env.run(False)
    say(env.conn, jid, SKY, runaway.Answer.RIGHT)
    env.run(True)
    say(env.conn, jid, SKY, runaway.Answer.OUT)
    env.run(False)
    _, res = env.run(True)
    assert res.reason is PauseReason.SHIFT


def test_a_dry_run_in_two_parts_names_the_same_tags(env):
    # On all of the first eight items only: the rest alone would not name it.
    for i in range(12):
        env.score(i, {"beach": 0.9 if i < 8 else 0.0, "dog": 0.5 if i % 2 else 0.0})
    whole, _ = env.run(False)
    want = runaway.found(job_row(env.conn, whole))
    assert [t[0] for t in want["tags"]] == [BEACH] and want["tags"][0][1] == 8

    calls = 0

    observe = SameTagNote.observe

    def stopping(self, keys):
        nonlocal calls
        observe(self, keys)
        calls += 1
        if calls == 6:
            with tx(env.conn):
                ask_stop(env.conn, whole + 1)

    SameTagNote.observe = stopping
    try:
        part, res = env.run(False)
    finally:
        SameTagNote.observe = observe
    assert res.state is JobState.FAILED and part == whole + 1
    assert names(env.conn, part) == []
    _, res = env.run(False, job_id=part)
    assert res.state is JobState.DONE
    assert runaway.found(job_row(env.conn, part)) == want
    assert res.report["assets_ok"] == 12


def test_a_dry_run_an_older_siftar_stopped_goes_on(env):
    """Its first batch is saved, and nothing says what was in it."""
    jid, _ = env.run(False)
    want = runaway.found(job_row(env.conn, jid))
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET state = 'paused', pause_reason = 'same_tag', cursor = ?, batch = 1,"
            " counters = '{\"assets_ok\": 4}', params = json_remove(params, '$.runaway')"
            " WHERE id = ?",
            (env.ids[3], jid),
        )
    assert runaway.state(env.conn, job_row(env.conn, jid)) is None
    _, res = env.run(False, job_id=jid)
    assert res.state is JobState.DONE and runaway.found(job_row(env.conn, jid)) == want


# -- what an answer is about -----------------------------------------------------------


def test_an_answer_is_about_the_tag_as_it_was(env):
    jid, _ = env.run(False)
    say(env.conn, jid, SKY, runaway.Answer.RIGHT)
    merged = tag_layer.Layer(merges={BEACH: SKY})
    away = tag_layer.Layer(merges={SKY: DOG})
    assert runaway.load(env.conn, "main").right == {SKY}
    assert runaway.load(env.conn, "main", merged).right == set()
    assert DOG not in runaway.load(env.conn, "main", away).right


def test_only_leave_out_changes_the_rules_version(env):
    def version():
        return tag_rules_version(env.conn, env.mapping_path, "main")

    plain = version()
    jid, _ = env.run(False)
    say(env.conn, jid, SKY, runaway.Answer.RIGHT)
    assert version() == plain
    say(env.conn, jid, SKY, runaway.Answer.OUT)
    assert version() != plain
    assert runaway.load(env.conn, "other") == runaway.Said()
    say(env.conn, jid, SKY, None)
    assert version() == plain


def test_no_answer_about_a_tag_that_was_not_asked(env):
    jid, _ = env.run(False)
    for tag in (DOG, "Scene/Child", "Siftar/Scene/Sky"):
        with pytest.raises(runaway.AnswerRefused):
            say(env.conn, jid, tag, runaway.Answer.RIGHT)


def test_examples_leave_out_stopped_and_left_alone_items(env):
    env.score(0, {"sky": 0.9, "child": 0.9})
    env.score(1, {"sky": 0.9})
    jid, res = env.run(False)
    assert res.report["assets_safety_skipped"] == 1

    def shown():
        (t,) = runaway.view(env.conn, job_row(env.conn, jid), 0.8)["tags"]
        return t["examples"]

    assert shown() == env.ids[1:7]
    with tx(env.conn):  # stopped after the dry run
        env.conn.execute(
            "INSERT INTO safety_holds(instance, asset_id, source, at) VALUES ('main', ?, 'ocr', ?)",
            (env.ids[1], utcnow()),
        )
        leave_store.note(env.conn, "main", env.ids[2], leave_store.Why(listed=True))
    assert shown() == env.ids[3:7]


# -- the page --------------------------------------------------------------------------


@pytest.fixture
def web(env, breaker):
    raw = env.cfg.model_dump(mode="json")
    raw["tagging"] = {"mapping": str(env.mapping_path)}
    cfg = Config.model_validate(raw)

    def factory(c, name):
        return make_client(c, c.instance(name), breaker=breaker, transport=env.immich.transport)

    http = TestClient(create_app(cfg, admin_key=KEY))

    def post(path, body=None):
        return http.post(f"/api/{path}", headers=AUTH, json=body or {})

    def get(path):
        return http.get(f"/api/{path}", headers=AUTH).json()

    def work():
        return run_one(
            env.conn, cfg, client_factory=factory, sleep=env.clock.sleep, clock=env.clock
        )

    yield post, get, work
    http.close()


def test_the_whole_flow_on_the_page(web, env):
    post, get, work = web
    dry = post("jobs", {"kind": "tag", "instance": "main"}).json()["job"]
    work()
    p = get(f"jobs/{dry}/plan")
    assert p["job"]["state"] == "done" and p["job"]["runaway"] == "ask" and not p["can_write"]
    assert [(t["tag"], t["items"], t["answer"]) for t in p["runaway"]["tags"]] == [(SKY, 12, None)]
    assert SKY not in json.dumps([get("jobs"), get("status"), get("history")])
    r = post(f"jobs/{dry}/write")
    assert r.status_code == 409 and r.json() == {"error": "tags_unanswered"}

    r = post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": "right"})
    assert r.json()["runaway"]["tags"][0]["answer"] == "right"
    assert get(f"jobs/{dry}/plan")["can_write"]
    live = post(f"jobs/{dry}/write").json()["job"]
    assert "runaway" not in json.loads(job_row(env.conn, live)["params"])
    work()
    assert get(f"jobs/{live}")["state"] == "done"

    # Taken back: the next real run is refused, and an old one stops.
    dry = post("jobs", {"kind": "tag", "instance": "main"}).json()["job"]
    work()
    assert get(f"jobs/{dry}/plan")["can_write"]
    live = post(f"jobs/{dry}/write").json()["job"]
    post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": None})
    work()
    p = get(f"jobs/{live}/plan")
    assert p["job"]["reason"] == "same_tag" and p["job"]["runaway"] == "ask"
    assert post(f"jobs/{live}/continue").json() == {"error": "tags_unanswered"}
    post(f"jobs/{live}/tag-answer", {"tag": SKY, "answer": "right"})
    assert post(f"jobs/{live}/continue").status_code == 200
    work()
    assert get(f"jobs/{live}")["state"] == "done"

    # Left out: what the dry run planned is out of date.
    post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": "out"})
    assert post(f"jobs/{dry}/write").json() == {"error": "tags_left_out"}
    dry = post("jobs", {"kind": "tag", "instance": "main"}).json()["job"]
    work()
    p = get(f"jobs/{dry}/plan")
    assert p["can_write"] and p["runaway"]["tags"] == []
    assert p["runaway"]["others"] == [{"tag": SKY, "answer": "out"}]

    acts = [r[0] for r in env.conn.execute("SELECT action FROM audit").fetchall()]
    assert acts.count("tag_answer.right") == 2 and "tag_answer.back" in acts
    assert not any("Sky" in a for a in acts)


def test_a_real_run_from_before_leave_out_stops(web, env):
    post, get, work = web
    dry = post("jobs", {"kind": "tag", "instance": "main"}).json()["job"]
    work()
    post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": "right"})
    live = post(f"jobs/{dry}/write").json()["job"]
    post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": "out"})
    work()
    assert get(f"jobs/{live}")["reason"] == "rules_changed" and env.immich.writes == 0


def test_a_stopped_real_run_waits_for_an_answer_taken_back(web, env):
    post, get, work = web
    dry = post("jobs", {"kind": "tag", "instance": "main"}).json()["job"]
    work()
    post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": "right"})
    live = post(f"jobs/{dry}/write").json()["job"]
    post(f"jobs/{live}/stop")
    assert get(f"jobs/{live}")["can_continue"]
    post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": None})
    assert get(f"jobs/{live}")["no_continue"] == "tags_unanswered"
    r = post(f"jobs/{live}/continue")
    assert r.status_code == 409 and r.json() == {"error": "tags_unanswered"}
    post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": "right"})
    assert post(f"jobs/{live}/continue").status_code == 200
    work()
    assert get(f"jobs/{live}")["state"] == "done"


def test_answers_need_a_session_and_a_known_tag(web, env):
    post, _, work = web
    dry = post("jobs", {"kind": "tag", "instance": "main"}).json()["job"]
    work()
    assert post(f"jobs/{dry}/tag-answer", {"tag": DOG, "answer": "right"}).status_code == 409
    assert post(f"jobs/{dry}/tag-answer", {"tag": SKY, "answer": "maybe"}).status_code == 422
    assert post(f"jobs/{dry}/tag-answer", {"tag": SKY}).status_code == 422
    with TestClient(create_app(env.cfg, admin_key=KEY)) as http:
        r = http.post(f"/api/jobs/{dry}/tag-answer", json={"tag": SKY, "answer": "right"})
        assert r.status_code == 401


# -- tag new uploads -------------------------------------------------------------------


def test_new_uploads_name_the_tag_and_follow_the_answer(
    cfg, conn, breaker, clock, tmp_path, logbuf
):
    e = _make_env(cfg, conn, breaker, clock, tmp_path, autotag={"batch_size": 2})
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    raw = e.cfg.model_dump(mode="json")
    raw["rails"].update(same_tag_min_assets=4, same_tag_ratio=0.9)
    e.cfg = Config.model_validate(raw)
    e.immich.add_uploads(6, updated_at=_later(1))
    e.tend()
    e.work()
    e.tend()
    (job,) = e.work()
    assert job_row(conn, job)["pause_reason"] == "same_tag"
    found = runaway.found(job_row(conn, job))
    tag = f"Scene/{CANARY}"
    assert CANARY not in logbuf.getvalue()
    assert [(t, n) for t, n, _ in found["tags"]] == [(tag, 4)] and found["items"] == 4
    say(conn, job, tag, runaway.Answer.RIGHT)
    with tx(conn):  # Continue, without starting the check over
        conn.execute("UPDATE jobs SET state = 'pending', pause_reason = NULL WHERE id = ?", (job,))
    e.work()
    assert job_row(conn, job)["state"] == "done"


def test_uploads_wait_for_the_answer(cfg, conn, breaker, clock, tmp_path):
    e = _make_env(cfg, conn, breaker, clock, tmp_path)
    e.backfill()
    row = conn.execute(
        "SELECT * FROM jobs WHERE kind = 'tag' AND mode = 'dry_run' ORDER BY id DESC"
    ).fetchone()
    params = {**json.loads(row["params"]), "runaway": {"items": 9, "tags": [[SKY, 9, []]]}}
    with tx(conn):
        conn.execute("UPDATE jobs SET params = ? WHERE id = ?", (json.dumps(params), row["id"]))
    assert e.view()["refused"] == "tags_unanswered"
    with pytest.raises(autotag.CannotSwitchOn):
        autotag.switch_on(conn, e.cfg, "main")
    say(conn, row["id"], SKY, runaway.Answer.RIGHT)
    autotag.switch_on(conn, e.cfg, "main")


def test_dismissing_is_no_answer(cfg, conn, breaker, clock, tmp_path):
    """An older dry run that asked nothing doesn't count while the newest one,
    dismissed, still asks."""
    e = _make_env(cfg, conn, breaker, clock, tmp_path)
    e.backfill()
    old = conn.execute(
        "SELECT * FROM jobs WHERE kind = 'tag' AND mode = 'dry_run' ORDER BY id DESC"
    ).fetchone()
    version = old["rules_version"]
    http = TestClient(create_app(e.cfg, admin_key=KEY))

    def newer(asks: bool) -> int:
        params = json.loads(old["params"])
        if asks:
            params["runaway"] = {"items": 9, "tags": [[SKY, 9, []]]}
        jid = create_job(
            conn,
            JobKind.TAG,
            JobMode.DRY_RUN,
            instance="main",
            rules_version=version,
            params=params,
        )
        with tx(conn):
            set_state(conn, jid, JobState.DONE)
        return jid

    def put_aside(jid: int, on: bool = True) -> None:
        with tx(conn):
            dismiss(conn, jid, on)

    def held() -> bool:
        no = not recent_dry_run(conn, JobKind.TAG, "main", version, 72)
        assert runaway.asks(conn, "main", version) is no
        assert (e.view()["refused"] == "tags_unanswered") is no
        if no:
            with pytest.raises(autotag.CannotSwitchOn) as exc:
                autotag.switch_on(conn, e.cfg, "main")
            assert exc.value.reason is autotag.Refused.TAGS_UNANSWERED
            # Nor can the older dry run be written, from the page or by command.
            r = http.post(f"/api/jobs/{old['id']}/write", headers=AUTH, json={})
            assert (r.status_code, r.json()) == (409, {"error": "tags_unanswered"})
            with pytest.raises(TagsUnanswered):
                run_tag_job(conn, e.cfg, "main", e.client, live=True, **e.kw())
        return no

    assert not held()
    asking = newer(asks=True)
    assert held()
    put_aside(asking)
    assert held() and e.view()["dry_run"] == asking  # the page to answer on

    # An answer on the dismissed run frees it; taking that back holds again.
    say(conn, asking, SKY, runaway.Answer.RIGHT)
    assert not held()
    say(conn, asking, SKY, None)
    assert held()
    # So does a newer dry run that asks nothing.
    newer(asks=False)
    assert not held()
    autotag.switch_on(conn, e.cfg, "main")
    r = http.post(f"/api/jobs/{old['id']}/write", headers=AUTH, json={})
    assert r.status_code == 201
    http.close()


def test_the_migration(tmp_path, monkeypatch):
    import siftar.db as db
    from siftar.db.schema import MIGRATIONS

    c = db.connect(tmp_path / "old.db")
    monkeypatch.setattr(db, "MIGRATIONS", MIGRATIONS[:30])
    monkeypatch.setattr(db, "SCHEMA_VERSION", 30)
    assert db.migrate(c) == 30
    monkeypatch.undo()
    assert db.migrate(c) == len(MIGRATIONS) - 30
    assert not c.execute("SELECT * FROM tag_answers").fetchall()
    c.close()
