"""Settings > Danger zone: what a clear removes, and what it never does."""

from __future__ import annotations

import json

import pytest
from test_ai import env as ai_env  # noqa: F401 - a fixture
from test_api import AUTH, _seed, api  # noqa: F401 - api is a fixture
from test_autorules import env  # noqa: F401 - a fixture
from test_tagging import MODEL

from siftar import autorules, autotag, clear, steps
from siftar.auth.passwords import hash_password
from siftar.db import kv_get, kv_set, tx, utcnow
from siftar.jobs import (
    JobKind,
    JobMode,
    JobState,
    create_job,
    dismiss,
    job_row,
    recent_dry_run,
    set_state,
)
from siftar.ledger import Action, current_targets
from siftar.tagging import runaway, safety, scores
from siftar.tagging.scores import safety_flagged
from siftar.worker import note_alive

PW = "correct horse battery"
NOW = "2026-01-01T00:00:00+00:00"


def dump(conn):  # noqa: ANN001
    names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in names}  # noqa: S608


def ask(http, what, **more):  # noqa: ANN001, ANN003
    return http.post("/api/clear", headers=AUTH, json={"what": what, **more})


def new_job(http, kind="tag"):  # noqa: ANN001
    return http.post("/api/jobs", headers=AUTH, json={"kind": kind, "instance": "main"}).json()[
        "job"
    ]


@pytest.fixture
def tagged(api, conn):  # noqa: F811
    """A library that was checked, scored, and tagged for real."""
    http, work, immich, cfg, _ = api
    new_job(http, "inventory")
    work()
    _seed(conn, immich)
    dry = new_job(http)
    work()
    live = http.post(f"/api/jobs/{dry}/write", headers=AUTH, json={}).json()["job"]
    work()
    note_alive(conn)
    with tx(conn):
        conn.execute(
            "INSERT INTO auth_account(id, username, password, user_handle, created_at, changed_at)"
            " VALUES (1, 'me', ?, x'01', ?, ?)",
            (hash_password(PW), NOW, NOW),
        )
    return http, work, immich, cfg, dry, live


def ids(conn):  # noqa: ANN001
    return {r[0] for r in conn.execute("SELECT id FROM jobs")}


def test_every_table_has_an_answer(conn):
    groups = [clear.RESULTS, clear.PARTLY, clear.KEPT]
    assert set(dump(conn)) == set().union(*groups)
    assert sum(len(g) for g in groups) == len(set().union(*groups))


def test_previews_go_and_the_written_one_stays(tagged, conn):
    http, work, immich, _, dry, live = tagged
    done, paused = new_job(http), None
    work()
    paused = new_job(http)
    set_state(conn, paused, JobState.PAUSED)
    before = dump(conn)
    assert http.get("/api/clear", headers=AUTH).json()["previews"] == 2
    assert ask(http, "previews").status_code == 202
    writes = len(immich.asset_ids()), json.dumps(immich.tags, sort_keys=True, default=str)
    assert clear.tend(conn)
    after = dump(conn)
    assert ids(conn) == {r[0] for r in before["jobs"]} - {done, paused}
    assert {dry, live} <= ids(conn)
    for t in ("assets", "scores", "ledger", "owned", "tag_ids"):
        assert after[t] == before[t], t
    last = http.get("/api/clear", headers=AUTH).json()["last"]
    assert (last["state"], last["counts"]) == ("done", {"previews": 2})
    assert writes == (len(immich.asset_ids()), json.dumps(immich.tags, sort_keys=True, default=str))
    assert not clear.tend(conn)  # once


def test_a_nightly_run_keeps_the_dry_run_it_goes_by(conn):
    with tx(conn):
        conn.execute("INSERT INTO instances(id) VALUES ('main')")
    jobs = [
        create_job(conn, JobKind.CAPTION, JobMode.DRY_RUN, instance="main", params={"model": "m"})
        for _ in range(2)
    ]
    for j in jobs:
        set_state(conn, j, JobState.DONE)
    assert clear._preview_jobs(conn) == jobs[::-1]
    from siftar.captions.job import set_nightly

    set_nightly(conn, True)
    assert clear._preview_jobs(conn) == jobs[:1]
    with tx(conn):  # a dismissed one doesn't count, so it goes by the one before
        dismiss(conn, jobs[1], True)
    assert clear._preview_jobs(conn) == jobs[1:]


@pytest.mark.parametrize("dismissed", [False, True])
def test_a_dry_run_that_asks_keeps_asking(tagged, conn, dismissed):
    http, work, _, _, written, _ = tagged
    asks, newer = [], []
    for out in (asks, asks, newer):
        out.append(new_job(http))
        work()
    old, new = asks
    rules = job_row(conn, new)["rules_version"]
    assert rules == job_row(conn, written)["rules_version"]
    with tx(conn):
        for j in asks:
            params = json.loads(job_row(conn, j)["params"])
            params["runaway"] = {"items": 9, "tags": [["Scene/Sky", 9, []]]}
            conn.execute("UPDATE jobs SET params = ? WHERE id = ?", (json.dumps(params), j))
        # The newest one is of other models, so it doesn't stand for these.
        conn.execute(
            "UPDATE jobs SET params = json_set(params, '$.models', 'x') WHERE id = ?", newer
        )
        if dismissed:
            dismiss(conn, new, True)
    assert clear._preview_jobs(conn) == [*newer, old]
    ask(http, "previews")
    assert clear.tend(conn)
    assert new in ids(conn) and runaway.asks(conn, "main", rules)
    assert not recent_dry_run(conn, JobKind.TAG, "main", rules, 24)
    with tx(conn):  # answered: it goes with the next clear
        runaway.answer(conn, job_row(conn, new), "Scene/Sky", runaway.Answer.RIGHT)
    assert clear._preview_jobs(conn) == [new]


def _clear_while_it_waits(monkeypatch, module):  # noqa: ANN001
    """The web service waits for the lock while the worker clears everything."""
    real, cleared = module.tx, []

    def waits(conn):  # noqa: ANN001, ANN202
        if not cleared:
            cleared.append(clear._everything(conn))
        return real(conn)

    monkeypatch.setattr(module, "tx", waits)
    return cleared


@pytest.mark.parametrize("was_on", [False, True])
def test_tag_new_uploads_is_not_switched_on_over_a_clear(env, conn, monkeypatch, was_on):  # noqa: F811
    if not was_on:
        autotag.switch_off(conn, "main")
    cleared = _clear_while_it_waits(monkeypatch, autotag)
    with pytest.raises(autotag.CannotSwitchOn) as exc:
        autotag.switch_on(conn, env.cfg, "main")
    assert cleared and exc.value.reason is autotag.Refused.DRY_RUN_REQUIRED
    st = autotag.load(conn, "main")
    assert not st["on"] and "approved" not in st


@pytest.mark.parametrize("tagging_on", [False, True])
def test_sorting_is_not_switched_on_over_a_clear(env, conn, monkeypatch, tagging_on):  # noqa: F811
    env.full()
    cleared = _clear_while_it_waits(monkeypatch, autorules)
    if tagging_on:  # so that it gets as far as looking for the dry run
        monkeypatch.setattr(autotag, "load", lambda *_: {"on": True})
    with pytest.raises(autorules.CannotSwitchOn) as exc:
        autorules.switch_on(conn, env.cfg, "main")
    want = autorules.Refused.DRY_RUN_REQUIRED if tagging_on else autorules.Refused.TAGGING_OFF
    assert cleared and exc.value.reason is want
    st = autorules.load(conn, "main")
    assert not st["on"] and "approved" not in st


def test_everything_goes_but_settings_and_what_is_in_immich(tagged, conn):
    http, work, immich, cfg, dry, live = tagged
    with tx(conn):
        kv_set(conn, "server.setting", "x")
        conn.execute("INSERT INTO mapping_merges VALUES ('Scene/A', 'Scene/B')")
        conn.execute(
            "INSERT INTO leave_alone(instance, kind, target, state, added_at)"
            " VALUES ('main', 'tag', 'Mine', 'ok', ?)",
            (NOW,),
        )
        safety.hold(conn, "main", "held-item", "ocr")
    before = dump(conn)
    calls = json.dumps(immich.tags, sort_keys=True, default=str)
    assert ask(http, "everything").json()["error"] == "password_needed"
    assert ask(http, "everything", password="nope").json()["error"] == "wrong_password"
    assert ask(http, "everything", password=PW).status_code == 202
    assert clear.tend(conn)
    after = dump(conn)
    assert calls == json.dumps(immich.tags, sort_keys=True, default=str)
    assert ids(conn) == {live}
    for t in clear.KEPT - {"kv", "audit", "auth_failures"}:
        assert after[t] == before[t], t
    for t in (*clear.RESULTS, "assets", "scores"):
        assert after[t] == [], t
    assert after["ledger"] == before["ledger"]
    assert conn.execute("SELECT from_job FROM jobs WHERE id = ?", (live,)).fetchone()[0] is None
    assert kv_get(conn, "server.setting") == "x"
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    # Siftar still knows its tags, and the run can still be undone.
    a = immich.asset_ids()[0]
    assert current_targets(conn, "main", a, Action.TAG_ADD, Action.TAG_REMOVE)
    assert steps.view(conn, cfg, "main")["next"] == "start"
    for page in ("status", "jobs", "history", "steps?instance=main"):
        assert http.get(f"/api/{page}", headers=AUTH).status_code == 200, page
    http.post(f"/api/jobs/{live}/undo", headers=AUTH, json={"live": True})
    work()
    assert not current_targets(conn, "main", a, Action.TAG_ADD, Action.TAG_REMOVE)
    # Undone as a whole: now the next clear takes that run and its undo too.
    ask(http, "everything", password=PW)
    assert clear.tend(conn)
    assert ids(conn) == set() and dump(conn)["ledger"] == []


def test_a_new_run_after_clearing_adds_nothing_twice(tagged, conn):
    http, work, immich, *_ = tagged
    ask(http, "everything", password=PW)
    clear.tend(conn)
    new_job(http, "inventory")
    work()
    with tx(conn):
        for aid in immich.asset_ids():
            scores.put(conn, "main", aid, MODEL, "1.0.0", {"sky": 0.9})
    dry = new_job(http)
    work()
    counts = http.get(f"/api/jobs/{dry}", headers=AUTH).json()["counts"]
    assert not counts.get("tags_added") and not counts.get("tags_removed")


def test_what_child_safety_stopped_stays_stopped(tagged, conn):
    http, work, immich, *_ = tagged
    a, b = immich.asset_ids()[:2]
    with tx(conn):
        scores.put(conn, "main", a, MODEL, "1.0.0", {"sky": 0.9, "child": 0.9})
    ask(http, "everything", password=PW)
    assert clear.tend(conn)
    assert safety_flagged(conn, "main", a)
    assert not safety_flagged(conn, "main", b)
    assert [r[0] for r in conn.execute("SELECT asset_id FROM assets")] == [a]


def test_it_never_clears_under_a_job(tagged, conn):
    http, work, *_ = tagged
    jid = new_job(http)
    assert ask(http, "previews").json()["error"] == "clear_busy"
    work()
    assert ask(http, "previews").status_code == 202
    assert ask(http, "previews").json()["error"] == "clear_under_way"
    late = new_job(http)  # came in before the worker got to it
    assert not clear.tend(conn)
    last = http.get("/api/clear", headers=AUTH).json()["last"]
    assert (last["state"], last["code"]) == ("failed", "clear_busy")
    assert {jid, late} <= ids(conn)


def test_it_needs_the_worker_and_a_sign_in(api, conn):  # noqa: F811
    http, *_ = api
    assert ask(http, "previews").json()["error"] == "clear_no_worker"
    assert http.get("/api/clear").status_code == 401
    assert http.post("/api/clear", json={"what": "previews"}).status_code == 401


def test_a_failure_clears_nothing(tagged, conn, monkeypatch):
    http, *_ = tagged
    before = dump(conn)
    ask(http, "everything", password=PW)

    def broken(conn, table):  # noqa: ANN001, ANN202
        conn.execute("DELETE FROM jobs")  # leaves the ledger without its jobs

    monkeypatch.setattr(clear, "_forget_jobs", broken)
    assert not clear.tend(conn)
    after = dump(conn)
    assert {t: v for t, v in after.items() if t not in ("kv", "audit")} == {
        t: v for t, v in before.items() if t not in ("kv", "audit")
    }
    assert http.get("/api/clear", headers=AUTH).json()["last"]["code"] == "clear_fault"


def test_taught_tags_look_at_the_library_again(tagged, conn):
    http, work, _, cfg, *_ = tagged
    with tx(conn):
        conn.execute(
            "INSERT INTO learned_tags(id, instance, name, source_kind, source_name, source_id,"
            " check_state, active_version, created_at, updated_at)"
            " VALUES (1, 'main', 'Mine', 'tag', 'Mine', 'x', 'passed', 1, ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO learned_versions(learned_id, version, weights, clip, probe, threshold,"
            " curve, examples, others, created_at)"
            " VALUES (1, 1, 1, 'c', x'00', 0.5, '[]', 1, 1, ?)",
            (NOW,),
        )
        conn.execute("INSERT INTO teach_answers VALUES (1, 'main', 'a', 'yes', ?, NULL)", (NOW,))
    ask(http, "everything", password=PW)
    assert clear.tend(conn)
    assert conn.execute("SELECT COUNT(*) FROM teach_answers").fetchone()[0] == 1
    assert clear.go_on(conn, cfg, 1) == []
    new_job(http, "inventory")
    work()
    queued = conn.execute("SELECT kind, params FROM jobs WHERE state = 'pending'").fetchall()
    assert [(r["kind"], json.loads(r["params"])) for r in queued] == [
        ("learn", {"learned": 1, "step": "score"})
    ]
    assert kv_get(conn, clear.RESCORE_KV) is None


def _entry(conn, job, action="album.add", undone=None, asset="a"):  # noqa: ANN001
    conn.execute(
        "INSERT INTO ledger(job_id, batch, instance, asset_id, action, target, at, undone_by)"
        " VALUES (?, 1, 'main', ?, ?, 'x', ?, ?)",
        (job, asset, action, utcnow(), undone),
    )


def _runs(conn, *kinds):  # noqa: ANN001
    with tx(conn):
        conn.execute("INSERT INTO instances(id) VALUES ('main') ON CONFLICT DO NOTHING")
    out = [create_job(conn, k, JobMode.LIVE, instance="main") for k in kinds]
    for j in out:
        set_state(conn, j, JobState.DONE)
    return out


def test_new_uploads_are_switched_off_and_forget_what_waits(tagged, conn):
    http, _, _, cfg, _, live = tagged
    st = {"on": True, "approved": {"fp": ["a", "b"], "run": live}, "waiting": "x", "cursor": NOW}
    with tx(conn):
        for key in ("autotag:main", "autorules:main"):
            kv_set(conn, key, json.dumps(st))
        conn.execute("INSERT INTO autotag_queue VALUES ('main', 'a', ?, NULL)", (NOW,))
        conn.execute("INSERT INTO autotag_window VALUES ('main', 1, 'h')")
        conn.execute("INSERT INTO autorules_window VALUES ('main', 'a', 1, '1')")
    ask(http, "everything", password=PW)
    assert clear.tend(conn)
    for m in (autotag, autorules):
        got = m.load(conn, "main")
        assert not got["on"] and "approved" not in got and "waiting" not in got
    after = dump(conn)
    assert not (after["autotag_queue"] + after["autotag_window"] + after["autorules_window"])
    with pytest.raises(autotag.CannotSwitchOn):  # not without a new dry run
        autotag.switch_on(conn, cfg, "main")


def test_what_you_said_no_to_is_remembered(conn):
    rules, undo, tag, undo2 = _runs(
        conn, JobKind.REORGANIZE, JobKind.UNDO, JobKind.TAG, JobKind.UNDO
    )
    with tx(conn):
        _entry(conn, rules, undone=undo)
        _entry(conn, undo, "album.remove")
        _entry(conn, tag, "tag.add", undone=undo2)
        _entry(conn, undo2, "tag.remove")
        conn.execute("INSERT INTO tag_answers VALUES ('main', 'Scene/A', 'out', 'b', ?)", (NOW,))
        conn.execute("INSERT INTO dup_apart VALUES ('main', 'a', 'b', ?)", (NOW,))
        for pile, hidden in ((1, 1), (2, 0)):
            conn.execute("INSERT INTO piles VALUES (?, 'main', 1, 9, ?)", (pile, hidden))
            conn.execute("INSERT INTO pile_items VALUES (?, 'a', 0, 0, 'no')", (pile,))
    clear._everything(conn)
    after = dump(conn)
    assert ids(conn) == {rules, undo}
    assert after["tag_answers"] and after["dup_apart"]
    assert [p[0] for p in after["piles"]] == [p[0] for p in after["pile_items"]] == [1]


def test_a_run_undone_in_part_stays_whole(conn):
    run, undo = _runs(conn, JobKind.TAG, JobKind.UNDO)
    with tx(conn):
        _entry(conn, run, "tag.add", undone=undo)
        _entry(conn, run, "tag.add", asset="skipped")  # changed since, or it failed
        _entry(conn, undo, "tag.remove")
    before = dump(conn)["ledger"]
    clear._everything(conn)
    assert ids(conn) == {run, undo} and dump(conn)["ledger"] == before


@pytest.mark.parametrize("stopped", [False, True])
def test_an_unfinished_real_run(tagged, conn, stopped):
    http, _, _, _, dry, live = tagged
    set_state(conn, live, JobState.PAUSED)
    if stopped:
        http.post(f"/api/jobs/{live}/stop", headers=AUTH, json={})
    ask(http, "previews")
    assert clear.tend(conn)
    assert dry in ids(conn)  # it goes on by this one
    ask(http, "everything", password=PW)
    assert clear.tend(conn)
    # With the library gone it can't go on; what it did can still be undone.
    r = http.post(f"/api/jobs/{live}/continue", headers=AUTH, json={})
    assert r.json()["error"] == "stopped_no_place"


def test_child_safety_after_a_new_library_check(tagged, conn):
    http, work, immich, *_ = tagged
    a, b, c = immich.asset_ids()[:3]
    with tx(conn):
        scores.put(conn, "main", a, MODEL, "1.0.0", {"sky": 0.9, "child": 0.9})
        safety.hold(conn, "main", b, "judge")
        conn.execute("INSERT INTO under_18 VALUES ('main', ?)", (c,))
    ask(http, "everything", password=PW)
    assert clear.tend(conn)
    new_job(http, "inventory")
    work()
    assert safety_flagged(conn, "main", a)
    assert safety.held(conn, "main", b)
    assert conn.execute("SELECT COUNT(*) FROM under_18").fetchone()[0] == 1
    # Nothing else has scores, so a tag run looks at that one only.
    assert scores.page(conn, "main", {MODEL: "1.0.0"}, None, 99) == [a]


def test_ai_apps_have_no_way_in(ai_env):  # noqa: F811
    from siftar.api.mcp import TOOLS

    assert not [t for t in TOOLS if "clear" in t]
    _, key = ai_env.connect()
    ai_env.http.cookies.clear()
    r = ai_env.http.post(
        "/api/clear", headers={"authorization": f"Bearer {key}"}, json={"what": "previews"}
    )
    assert r.status_code == 401


def test_nothing_cleared_can_be_read_from_the_file(tagged, conn, logbuf):
    http, _, _, cfg, *_ = tagged
    with tx(conn):
        conn.execute("INSERT INTO ai_own VALUES ('main', 'tag', 'x', 'Needle-in-file', ?)", (NOW,))
    ask(http, "previews")
    assert clear.tend(conn)
    for f in cfg.db_path.parent.glob("siftar.db*"):
        assert b"Needle-in-file" not in f.read_bytes(), f.name
    audit = [r[0] for r in conn.execute("SELECT action FROM audit WHERE action LIKE 'clear%'")]
    assert audit == ["clear.previews"]
    line = next(x for x in logbuf.getvalue().splitlines() if "clear.done" in x)
    assert set(json.loads(line)) == {"ts", "level", "event", "previews"}
