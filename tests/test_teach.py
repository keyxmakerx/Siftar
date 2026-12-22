"""Yes or no about your own tags: which pictures are asked about, the safety
checks, the answers, and learning from them.

Generated colour blocks and a pretend machine-learning service, as in
test_learned.py. No real photos and no real model.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import numpy as np
import pytest
from starlette.testclient import TestClient
from test_check import AUTH, SEES, install
from test_learned import ADMIN, KITES_TAG, NAME, SOURCE, Env, _cfg, make_immich

from siftar import autotag
from siftar.api.app import create_app
from siftar.check import pictures
from siftar.check import store as check_store
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.jobs import JobKind, JobMode, JobState, create_job, job_row
from siftar.learned import answers, ask, model_name, probe
from siftar.learned import store as lstore
from siftar.leave import store as leave
from siftar.leave.store import Kind
from siftar.rails import PauseReason
from siftar.tagging import scores
from siftar.tagging.job import DryRunRequired, tag_rules_version
from siftar.testing.mock_immich import CANARY
from siftar.worker import run_one, tend_check

ALBUM = "a1b00000-0000-4000-8000-00000000cccc"


class TEnv(Env):
    def __init__(self, cfg, conn, breaker, clock, tmp_path) -> None:  # noqa: ANN001
        self.folder = tmp_path / "ram"
        self.folder.mkdir()
        raw = _cfg(cfg).model_dump(mode="json")
        raw["check"] = {"pictures_dir": str(self.folder)}
        raw["models"]["dir"] = str(tmp_path / "models")
        raw["tagging"]["mapping"] = str(tmp_path / "mapping.toml")
        c = Config.model_validate(raw)
        install(c.models.dir, SEES, ["sky", "child"])
        super().__init__(c, conn, breaker, clock, tmp_path, make_immich())
        self.score_model()
        self.web = TestClient(create_app(c, admin_key=ADMIN), headers=AUTH)

    def start(self, lid: int) -> int:
        rid, _ = answers.start(self.conn, self.cfg, lid)
        self.work()
        return rid

    def work(self) -> int | None:
        jid = run_one(
            self.conn,
            self.cfg,
            client_factory=self.factory(),
            sleep=self.clock.sleep,
            clock=self.clock,
        )
        tend_check(self.conn, self.cfg)
        return jid

    def items(self, rid: int, *states: str) -> list[str]:
        return [r["asset_id"] for r in answers._items(self.conn, rid, *states)]

    def give(self, rid: int, fn=lambda a: "no", most: int = 999) -> dict[str, str]:  # noqa: ANN001
        out: dict[str, str] = {}
        while len(out) < most:
            q = answers.next_item(self.conn, self.cfg, rid)
            if q["state"] != "ask":
                break
            a = answers.item_row(self.conn, q["item"])["asset_id"]
            out[a] = fn(a)
            answers.answer(self.conn, self.cfg, q["item"], out[a])
        return out

    def put_scores(self, lid: int, by_index: dict[int, float], version: str = "w1") -> None:
        with tx(self.conn):
            for i, s in by_index.items():
                scores.put(self.conn, "main", self.ids[i], model_name(lid), version, {"match": s})

    def files(self) -> list[Path]:
        return list(self.folder.iterdir())

    def teach(self, lid: int) -> dict:
        return answers.view(self.conn, lid)


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "_fs_type", lambda p: "tmpfs")
    # The pretend embeddings are 10 numbers of colour: far closer than real ones.
    monkeypatch.setattr(ask, "NEAR", 1.1)
    e = TEnv(cfg, conn, breaker, clock, tmp_path)
    yield e
    e.client.close()


# -- which pictures ---------------------------------------------------------------------


def test_asks_about_the_ones_nearest_the_cutoff_and_never_the_examples(env):
    lid = env.ready()
    at = lstore.version_row(env.conn, lid, 1)["threshold"]
    # 0-29 are the examples: right at the cutoff, and still never asked about.
    near = {i: at for i in range(30)}
    near |= {i: min(0.999, at + 0.001 * (i - 29)) for i in range(30, 50)}
    near |= {i: at - 0.001 * (i - 49) for i in range(50, 70)}
    near |= {i: 0.0001 for i in range(70, 120)}
    env.put_scores(lid, near)
    rid = env.start(lid)
    got = {env.ids.index(a) for a in env.items(rid, "ready")}
    assert len(got) == answers.ASK
    assert got == set(range(30, 45)) | set(range(50, 65))
    assert len(env.files()) == answers.ASK
    # The stand-ins were not needed, and their pictures never fetched.
    assert len(env.items(rid, "dropped")) > 0


def test_an_answered_picture_is_not_asked_about_again_even_if_unsure(env):
    lid = env.ready()
    first = env.give(env.start(lid), lambda a: "unsure")
    assert len(first) == answers.ASK
    second = set(env.items(env.start(lid), "ready"))
    assert second and not second & set(first)
    assert env.teach(lid)["new_yes"] == env.teach(lid)["new_no"] == 0


def test_near_copies_are_asked_about_once(env, monkeypatch):
    lid = env.ready()
    monkeypatch.setattr(ask, "NEAR", 0.97)
    vec = np.zeros(10)
    vec[0] = 1.0
    burst = env.ids[40:60]
    from siftar.learned.embed import Embeddings

    emb = Embeddings(env.conn, "main", env.cfg.routing.clip_model)
    for a in burst:
        emb.put(a, vec)
    rid = env.start(lid)
    got = env.items(rid, "ready", "dropped", "wait")
    assert len(set(got) & set(burst)) <= 1


# -- safety -----------------------------------------------------------------------------


def _add_list(env, idx: list[int], read: bool = True) -> None:
    env.immich.albums[ALBUM] = {
        "id": ALBUM,
        "albumName": f"{CANARY} private",
        "assets": {env.ids[i] for i in idx},
    }
    leave.add(env.conn, "main", Kind.ALBUM, ALBUM, "Siftar")


def test_never_asks_about_stopped_held_unscored_or_listed_pictures(env):
    lid = env.ready()
    with tx(env.conn):
        scores.put(env.conn, "main", env.ids[40], SEES, "1.0.0", {"child": 0.5})
        env.conn.execute(
            "INSERT INTO safety_holds(instance, asset_id, source, at) VALUES ('main', ?, 'ocr', ?)",
            (env.ids[41], utcnow()),
        )
        env.conn.execute("DELETE FROM scores WHERE asset_id = ? AND model = ?", (env.ids[42], SEES))
    _add_list(env, [43])
    minor = env.immich._by_id[env.ids[44]]
    minor["_people"] = [{"id": "p", "name": CANARY, "birthDate": "2020-01-01", "isHidden": False}]
    at = lstore.version_row(env.conn, lid, 1)["threshold"]
    env.put_scores(lid, {i: at for i in range(40, 50)})
    rid = env.start(lid)
    asked = {env.ids.index(a) for a in env.items(rid, "ready", "wait")}
    assert asked & set(range(40, 50)) == set(range(45, 50))


def test_a_picture_stopped_after_it_was_fetched_is_not_served(env):
    lid = env.ready()
    rid = env.start(lid)
    q = env.web.get(f"/api/teach/rounds/{rid}/next").json()
    url = f"/api/teach/items/{q['item']}/picture"
    ok = env.web.get(url)
    assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"
    assert TestClient(create_app(env.cfg, admin_key=ADMIN)).get(url).status_code == 401
    a = answers.item_row(env.conn, q["item"])["asset_id"]
    with tx(env.conn):
        scores.put(env.conn, "main", a, SEES, "1.0.0", {"child": 0.5})
    assert env.web.get(url).status_code == 404
    assert env.web.get(f"/api/teach/rounds/{rid}/next").json()["item"] != q["item"]


def test_a_changed_list_shows_nothing_until_it_is_read(env):
    lid = env.ready()
    rid = env.start(lid)
    q = answers.next_item(env.conn, env.cfg, rid)
    _add_list(env, [])
    assert answers.next_item(env.conn, env.cfg, rid)["state"] == "waiting"
    with pytest.raises(KeyError):
        answers.picture(env.conn, env.cfg, q["item"])


def test_no_safety_model_no_pictures(env):
    lid = env.ready()
    install(env.cfg.models.dir, SEES, ["sky"])
    rid = env.start(lid)
    assert answers.round_row(env.conn, rid)["code"] == "no_safety_model"
    assert env.files() == []


def test_a_model_switch_ends_the_round(env):
    lid = env.ready()
    rid = env.start(lid)
    env.give(rid, most=3)
    with tx(env.conn):
        env.conn.execute("UPDATE models SET version = '2.0.0' WHERE name = ?", (SEES,))
    q = answers.next_item(env.conn, env.cfg, rid)
    assert (q["state"], q["code"]) == ("closed", "models_changed")
    assert env.files() == [] and env.teach(lid)["answers"] == 3


# -- answering ----------------------------------------------------------------------------


def test_back_takes_the_last_answer_away(env):
    lid = env.ready()
    rid = env.start(lid)
    (a,) = env.give(rid, most=1)
    assert env.teach(lid)["answers"] == 1
    answers.back(env.conn, env.cfg, rid)
    assert env.teach(lid)["answers"] == 0
    q = answers.next_item(env.conn, env.cfg, rid)
    assert answers.item_row(env.conn, q["item"])["asset_id"] == a and not q["can_undo"]


def test_only_the_last_answered_picture_is_kept_and_none_at_the_end(env):
    lid = env.ready()
    rid = env.start(lid)
    env.give(rid, most=5)
    assert len(env.files()) == answers.ASK - 4
    env.give(rid)
    assert answers.next_item(env.conn, env.cfg, rid)["state"] == "closed"
    assert env.files() == []
    # What was asked goes with the round; only the answers stay.
    assert env.conn.execute("SELECT COUNT(*) FROM teach_items").fetchone()[0] == 0
    assert env.teach(lid)["answers"] == answers.ASK


def test_pictures_expire_and_can_be_fetched_again(env):
    lid = env.ready()
    rid = env.start(lid)
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=25)).isoformat(timespec="seconds")
    with tx(env.conn):
        env.conn.execute("UPDATE teach_rounds SET ready_at = ? WHERE id = ?", (old, rid))
    tend_check(env.conn, env.cfg)
    assert env.files() == []
    assert answers.next_item(env.conn, env.cfg, rid)["state"] == "needs_pictures"
    answers.fetch_again(env.conn, env.cfg, rid)
    env.work()
    assert answers.next_item(env.conn, env.cfg, rid)["state"] == "ask"
    assert len(env.files()) == answers.ASK


def test_one_round_at_a_time_and_none_while_learning(env):
    lid = env.ready()
    answers.start(env.conn, env.cfg, lid)
    r = env.web.post(f"/api/learned/{lid}/ask", json={})
    assert (r.status_code, r.json()["error"]) == (409, "teach_open")
    r = env.web.post(f"/api/learned/{lid}/learn", json={})
    assert (r.status_code, r.json()["error"]) == (409, "learned_busy")
    env.work()
    assert env.web.post(f"/api/learned/{lid}/learn", json={}).status_code == 201
    assert answers.open_round(env.conn) is None  # learning ended it
    r = env.web.post(f"/api/learned/{lid}/ask", json={})
    assert (r.status_code, r.json()["error"]) == (409, "learned_busy")


def test_a_stopped_job_closes_the_round(env):
    lid = env.ready()
    rid, jid = answers.start(env.conn, env.cfg, lid)
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET state = 'failed', pause_reason = ? WHERE id = ?",
            (PauseReason.OPERATOR.value, jid),
        )
    tend_check(env.conn, env.cfg)
    assert answers.round_row(env.conn, rid)["code"] == "stopped"


# -- apart from the accuracy check -----------------------------------------------------------


def test_answers_never_reach_the_accuracy_page(env):
    lid = env.ready()
    before = check_store.view(env.conn, env.cfg, "main")
    env.give(env.start(lid))
    assert check_store.view(env.conn, env.cfg, "main") == before
    for t in ("check_rounds", "check_items"):
        assert env.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


def test_neither_clean_up_deletes_the_others_pictures(env):
    lid = env.ready()
    check_id, _ = check_store.start(env.conn, env.cfg, "main", "quick", None)
    env.score_model(sc={"sky": 0.99})
    env.work()
    mine = {f.name for f in env.files()}
    assert mine
    rid = env.start(lid)
    both = {f.name for f in env.files()}
    assert mine < both and len(both - mine) == answers.ASK
    check_store.tidy(env.conn, env.cfg)
    answers.tidy(env.conn, env.cfg)
    assert {f.name for f in env.files()} == both
    check_store.forget(env.conn, env.cfg)
    assert {f.name for f in env.files()} == both - mine
    answers.end(env.conn, env.cfg, rid)
    assert env.files() == []


# -- learning from the answers -----------------------------------------------------------------


def test_learning_uses_the_answers_and_keeps_the_figures_fair(env, monkeypatch):
    lid = env.ready()
    said = env.give(env.start(lid), lambda a: "yes" if env.ids.index(a) % 2 else "no")
    yes = {a for a, v in said.items() if v == "yes"}
    no = set(said) - yes
    seen: dict = {}
    real = probe.learn

    def spy(x, y, **kw):  # noqa: ANN001, ANN003, ANN202
        seen.update(y=np.asarray(y), counted=kw["counted"])
        return real(x, y, **kw)

    monkeypatch.setattr(probe, "learn", spy)
    # Only some of the others are in the random sample.
    monkeypatch.setattr("siftar.learned.job.MIN_OTHERS", 40)
    monkeypatch.setattr("siftar.learned.job.OTHERS_PER_EXAMPLE", 1)
    _, res = env.learn(lid)
    assert res.state is JobState.DONE
    v = lstore.version_row(env.conn, lid, 2)
    curve = json.loads(v["curve"])
    assert curve["answers"] == {"yes": len(yes), "no": len(no)}
    assert v["examples"] == 30 + len(yes) == int(seen["y"].sum())
    # Counted: the 30 examples and the 40 sampled others, answered no or not.
    step = curve["steps"][0]
    assert step["found"] + step["missed"] == 30
    assert v["others"] == 40 == int(np.sum(seen["counted"] & (seen["y"] == 0)))
    assert len(seen["y"]) > 30 + 40 + len(yes)  # answers outside the sample are read too
    t = env.teach(lid)
    assert (t["new_yes"], t["new_no"], t["answers"]) == (0, 0, len(said))


def test_an_example_in_immich_wins_over_a_no(env):
    lid = env.ready()
    said = env.give(env.start(lid), most=2)
    a = next(iter(said))
    env.immich._by_id[a]["tags"].append({"id": KITES_TAG})
    env.learn(lid)
    v = lstore.version_row(env.conn, lid, 2)
    assert v["examples"] == 31 and json.loads(v["curve"])["answers"] == {"yes": 0, "no": 1}


@pytest.mark.parametrize("said", ["yes", "no"])
def test_an_answer_about_an_item_that_became_an_example_is_not_new_after_learning(env, said):
    lid = env.ready()
    a, _ = env.give(env.start(lid), lambda a: said, most=2)
    env.immich._by_id[a]["tags"].append({"id": KITES_TAG})
    env.learn(lid)
    t = env.teach(lid)
    assert (t["new_yes"], t["new_no"], t["answers"]) == (0, 0, 2)
    curve = json.loads(lstore.version_row(env.conn, lid, 2)["curve"])
    assert curve["answers"] == {"yes": int(said == "yes"), "no": int(said == "no")}


def test_an_answer_left_out_counts_again_when_that_changes(env):
    lid = env.ready()
    a, b, _ = env.give(env.start(lid), lambda a: "yes", most=3)
    with tx(env.conn):
        env.conn.execute("INSERT INTO under_18(instance, asset_id) VALUES ('main', ?)", (a,))
        env.conn.execute("UPDATE assets SET status = 'parked' WHERE asset_id = ?", (b,))
    assert env.teach(lid)["new_yes"] == 1
    env.learn(lid)
    assert env.teach(lid)["new_yes"] == 0
    with tx(env.conn):
        env.conn.execute("DELETE FROM under_18")
        env.conn.execute("UPDATE assets SET status = 'ok' WHERE asset_id = ?", (b,))
    assert env.teach(lid)["new_yes"] == 2


def test_answers_about_items_stopped_or_listed_since_are_not_learned_from(env):
    lid = env.ready()
    a, b, *rest = env.give(env.start(lid), lambda a: "yes", most=5)
    with tx(env.conn):
        scores.put(env.conn, "main", a, SEES, "1.0.0", {"child": 0.5})
    _add_list(env, [env.ids.index(b)])  # not read yet: the job reads it first
    assert leave.unread(env.conn, "main")
    env.learn(lid)
    v = lstore.version_row(env.conn, lid, 2)
    assert json.loads(v["curve"])["answers"] == {"yes": len(rest), "no": 0}


def test_learning_waits_when_the_list_cannot_be_read(env):
    lid = env.ready()
    env.give(env.start(lid), most=2)
    _add_list(env, [50])
    del env.immich.albums[ALBUM]
    jid, res = env.learn(lid)
    assert res.state is JobState.PAUSED
    assert job_row(env.conn, jid)["pause_reason"] == PauseReason.LEAVE_ALONE.value
    assert lstore._latest(env.conn, lid) == 1


def test_nothing_changes_until_switched_on_then_a_dry_run_is_needed(env):
    lid = env.ready()
    env.tag(live=False)
    env.tag(live=True)
    had = env.custom()
    assert had
    rules = tag_rules_version(env.conn, env.mapping_path, "main")
    auto = autotag.fingerprint(env.conn, env.cfg, "main")
    env.give(env.start(lid), lambda a: "yes" if env.ids.index(a) < 60 else "no")
    env.learn(lid)
    assert tag_rules_version(env.conn, env.mapping_path, "main") == rules
    assert autotag.fingerprint(env.conn, env.cfg, "main") == auto
    env.tag(live=True)  # the dry run still counts
    assert env.custom() == had

    jid = lstore.switch(env.conn, lid, 2, actor="test")
    assert autotag.fingerprint(env.conn, env.cfg, "main") != auto
    with pytest.raises(DryRunRequired):
        env.tag(live=True)
    # Switching back puts everything as it was.
    lstore.undo_switch(env.conn, jid, live=True, actor="test")
    assert tag_rules_version(env.conn, env.mapping_path, "main") == rules
    env.tag(live=True)
    assert env.custom() == had


# -- keeping and forgetting ------------------------------------------------------------------


def test_forget_and_remove_delete_the_answers(env):
    lid = env.ready()
    env.give(env.start(lid), most=4)
    r = env.web.post(f"/api/learned/{lid}/forget", json={})
    assert r.status_code == 200
    assert env.teach(lid)["answers"] == 0 and env.files() == []
    env.give(env.start(lid), most=4)
    lstore.switch(env.conn, lid, None, actor="test")
    assert env.web.post(f"/api/learned/{lid}/remove", json={}).status_code == 200
    assert env.files() == []
    for t in ("teach_rounds", "teach_items", "teach_answers"):
        assert env.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


def test_answers_go_when_the_item_left_immich(env):
    lid = env.ready()
    gone, *_ = env.give(env.start(lid), most=4)
    later = (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=5)).isoformat(timespec="seconds")
    jid = create_job(env.conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance="main")
    with tx(env.conn):
        env.conn.execute(
            "UPDATE jobs SET state = 'done', created_at = ? WHERE id = ?", (later, jid)
        )
        env.conn.execute("UPDATE assets SET seen_at = ? WHERE asset_id != ?", (later, gone))
    tend_check(env.conn, env.cfg)
    assert env.teach(lid)["answers"] == 3


def test_nothing_private_in_logs_reports_or_audit(env, logbuf):
    lid = env.ready()
    rid = env.start(lid)
    q = env.web.get(f"/api/teach/rounds/{rid}/next").json()
    assert q["ask"] == f"Custom/{NAME}"  # for the signed-in page only
    env.web.get(f"/api/teach/items/{q['item']}/picture")
    tokens = {f.stem for f in env.files()}
    env.web.post(f"/api/teach/items/{q['item']}/answer", json={"answer": "yes"})
    env.give(rid)
    env.web.post(f"/api/learned/{lid}/learn", json={})
    kept = [
        logbuf.getvalue(),
        *(
            json.dumps([dict(r) for r in env.conn.execute(f"SELECT * FROM {t}")])
            for t in ("jobs", "audit", "ledger")
        ),
    ]
    for text in kept:
        assert not any(w in text for w in (CANARY, NAME, SOURCE))
        assert not any(t in text for t in tokens)
    # The rounds' jobs carry numbers only.
    params = [
        json.loads(r["params"])
        for r in env.conn.execute(
            "SELECT params FROM jobs WHERE kind = 'learn' AND mode = 'dry_run'"
        )
    ]
    assert {"learned": lid, "step": "ask", "round": rid} in params


def test_every_reason_a_round_ends_has_plain_words():
    import re

    web = Path(ask.__file__).parent.parent / "web"
    js = (web / "app.js").read_text()
    ended = js[js.index("const ASK_ENDED = {") :]
    src = Path(ask.__file__).read_text()
    codes = set(re.findall(r'self\.code = "([a-z_]+)"', src)) | {"failed"}
    assert "nothing_to_ask" in codes
    for code in codes | {"pictures_no_folder", "pictures_not_ram"}:
        assert f"\n    {code}: " in ended, code
    errors = js[js.index("const ERRORS = {") :]
    for code in set(
        re.findall(r'AnswersRefused\("([a-z_]+)"\)', Path(answers.__file__).read_text())
    ):
        if code != "invalid":
            assert f"\n    {code}: " in errors, code
