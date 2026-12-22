"""Rules on new uploads: the switch, what it needs, batches, its own check, undo.

Immich is the in-memory mock and the model the tiny colour graph, as in
test_autotag. Every generated picture gets the canary tag, so a rule on that
tag matches them all.
"""

from __future__ import annotations

import datetime as dt
import json
import tomllib

import httpx
import pytest
from starlette.testclient import TestClient
from test_autotag import AUTH, KEY, Env, _activate, _cfg, _later
from test_scoring import install_model

from siftar import autorules, autotag
from siftar.api import views
from siftar.api.app import create_app
from siftar.db import connect, kv_set, tx
from siftar.jobs import JobKind, JobMode, JobState, create_job, job_row
from siftar.leave import store as leave
from siftar.ledger import Action
from siftar.rails import PAUSE_KV, PauseReason
from siftar.rules.job import run_rules_job
from siftar.rules.model import Rules
from siftar.tagging import safety
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.undo import run_undo

ALL = f"""
[[rules]]
title = "All of them"
when = {{ any = ["Scene/{CANARY}"] }}
then = {{ album = "New", rating = 3 }}
"""
EXTRA = f"""
[[rules]]
title = "Nothing has this"
when = {{ all = ["Scene/{CANARY}"], none = ["Scene/{CANARY}"] }}
then = {{ album = "Other" }}
"""
STACK = f"""
[[rules]]
title = "Bursts"
when = {{ any = ["Scene/{CANARY}"] }}
then = {{ stack = true }}
"""


class REnv(Env):
    def write(self, text: str) -> None:
        self.cfg.rules.file.write_text(text)

    def rules(self, live: bool, **kw):
        return run_rules_job(self.conn, self.cfg, "main", self.client, live=live, **self.kw(), **kw)

    def full(self) -> int:
        """A full dry run and a full real run of the rules."""
        assert self.rules(False)[1].state is JobState.DONE
        jid, res = self.rules(True, confirm_large=True)
        assert res.state is JobState.DONE
        return jid

    def refused(self) -> str | None:
        try:
            autorules.switch_on(self.conn, self.cfg, "main")
        except autorules.CannotSwitchOn as exc:
            assert self.sorting()["refused"] == exc.reason.value
            return exc.reason.value
        return None

    def sorting(self) -> dict:
        return autorules.view(self.conn, self.cfg, "main")

    def album(self, title: str) -> dict | None:
        found = [a for a in self.immich.albums.values() if a["albumName"] == f"Siftar: {title}"]
        assert len(found) <= 1  # never two of the same name
        return found[0] if found else None

    def upload(self, n: int, minutes: float = 1) -> list[str]:
        return self.immich.add_uploads(n, updated_at=_later(minutes))

    def go(self, rounds: int = 6) -> list[int]:
        """The worker, until it has nothing left to do."""
        ran = []
        for _ in range(rounds):
            self.tend()
            ran += self.work()
        return ran

    def sorters(self) -> list:
        rows = self.conn.execute("SELECT * FROM jobs WHERE kind = 'reorganize' ORDER BY id")
        return [r for r in rows if json.loads(r["params"] or "{}").get("auto")]


def _env(cfg, conn, breaker, clock, tmp_path, **over) -> REnv:
    c = _cfg(cfg, tmp_path, rules={"file": str(tmp_path / "rules.toml")}, **over)
    install_model(tmp_path / "models")
    _activate(conn, "1.0.0")
    e = REnv(c, conn, breaker, clock, MockImmich(n_images=6))
    e.write(ALL)
    return e


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    e = _env(cfg, conn, breaker, clock, tmp_path)
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    yield e
    e.client.close()


@pytest.fixture
def on(env):
    env.full()
    assert env.refused() is None
    return env


# -- the switch ------------------------------------------------------------------


def test_off_by_default(env):
    env.full()
    new = env.upload(2)
    env.go()
    assert env.tags(new[0])
    assert env.sorting()["state"] == "off" and env.sorters() == []
    assert not set(new) & env.album("New")["assets"]


def test_each_thing_it_needs(env):
    autotag.switch_off(env.conn, "main")
    assert env.refused() == "tagging_off"
    autotag.switch_on(env.conn, env.cfg, "main")
    env.cfg.rules.file.unlink()
    assert env.refused() == "rules_missing"
    env.write(STACK)
    assert env.refused() == "no_rules"
    env.write(ALL)
    assert env.refused() == "dry_run_required"
    dry, _ = env.rules(False)
    assert env.refused() == "needs_real_run"
    assert env.sorting()["dry_run"] == dry  # the one to write
    env.rules(True, confirm_large=True)
    assert env.refused() is None
    assert env.sorting()["state"] == "watching"


def test_a_dry_run_with_nothing_to_change_is_enough(env):
    env.write(EXTRA)
    env.rules(False)
    assert env.refused() is None


def test_old_dry_runs_and_a_shorter_leave_alone_list_do_not_count(env):
    env.full()
    who = env.immich.person(env.immich.asset_ids()[:1], born="1980-06-01")
    leave.add(env.conn, "main", leave.Kind.PERSON, who, "Siftar")
    entry = env.conn.execute("SELECT id FROM leave_alone").fetchone()["id"]
    leave.remove(env.conn, entry)
    assert env.refused() == "dry_run_required"
    env.conn.execute("DELETE FROM kv WHERE key LIKE '%loosened%'")
    assert env.refused() is None
    with tx(env.conn):
        env.conn.execute("UPDATE jobs SET updated_at = '2020-01-01T00:00:00+00:00'")
    assert env.refused() == "dry_run_required"


def test_an_automatic_run_is_no_full_run(on):
    """Only a run over the whole library counts as the real run of new rules."""
    on.upload(2)
    on.go()
    assert len(on.sorters()) == 1
    autorules.switch_off(on.conn, "main")
    full = on.conn.execute(
        "SELECT id FROM jobs WHERE kind = 'reorganize' AND mode = 'live' ORDER BY id LIMIT 1"
    ).fetchone()["id"]
    with tx(on.conn):  # as if the full run hadn't finished, with something left to do
        on.conn.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (full,))
    on.conn.execute("DELETE FROM ledger WHERE job_id = ? AND action = 'album.add'", (full,))
    on.rules(False)
    assert on.refused() == "needs_real_run"


# -- batches ---------------------------------------------------------------------


def test_new_uploads_are_tagged_then_sorted(on):
    old = set(on.album("New")["assets"])
    new = on.upload(3)
    on.tend()
    assert on.sorting()["waiting"] == 0  # not tagged yet
    on.work()
    on.tend()
    assert on.sorting()["state"] == "working" and on.sorting()["waiting"] == 3
    on.work()
    (job,) = on.sorters()
    assert job["mode"] == "live" and job["state"] == "done"
    assert on.album("New")["assets"] == old | set(new)
    assert all(on.immich._by_id[a]["exifInfo"]["rating"] == 3 for a in new)
    assert json.loads(job["counters"])["assets_changed"] == 3
    on.go()
    assert len(on.sorters()) == 1  # done with them
    v = on.sorting()
    assert v["waiting"] == 0 and v["items_today"] == 3 and v["state"] == "watching"


def test_only_the_new_items_are_looked_at(on):
    """The rest of the library stays as it is, also where the rules would act."""
    lost = on.immich.asset_ids()[0]
    on.album("New")["assets"].discard(lost)
    on.upload(1)
    calls = []
    on.immich.hook = lambda req: calls.append(req.url.path) and None
    on.go()
    assert on.sorters() and lost not in on.album("New")["assets"]
    assert not any(lost in c for c in calls)


def test_an_item_the_rules_touched_before_is_passed_over(on):
    """A new file for an old photo: tagged again, but nothing is taken back."""
    a = on.immich.asset_ids()[0]
    on.immich.touch(a, _later(1))
    on.go()  # the watcher now knows its file
    on.immich.touch(a, _later(3), new_file=True)
    w = {k: set(v["assets"]) for k, v in on.immich.albums.items()}
    on.go()
    (job,) = on.sorters()
    assert json.loads(job["counters"])["assets_sorted_before"] == 1
    assert {k: set(v["assets"]) for k, v in on.immich.albums.items()} == w


def test_what_you_undid_stays_undone(on):
    new = on.upload(1)
    on.go()
    (job,) = on.sorters()
    run_undo(on.conn, on.cfg, "main", on.client, job["id"], live=True, **on.kw())
    on.immich.touch(new[0], _later(4), new_file=True)
    on.go()
    assert len(on.sorters()) == 2 and new[0] not in on.album("New")["assets"]


def test_leave_alone_and_under_18_are_not_sorted(on):
    who = on.immich.person(on.immich.asset_ids()[:1], born="1980-06-01")
    leave.add(on.conn, "main", leave.Kind.PERSON, who, "Siftar")
    new = on.upload(3)
    on.tend()
    on.work()  # tagged
    on.immich._by_id[new[0]]["_people"] = [{"id": who, "birthDate": "1980-06-01"}]
    on.immich.person([new[1]], born="2015-06-01")
    on.go()
    assert set(new) & on.album("New")["assets"] == {new[2]}


def test_a_child_safety_hold_after_tagging_takes_back_and_adds_nothing(on):
    new = on.upload(2)
    on.go()
    assert set(new) <= on.album("New")["assets"]
    late = on.upload(1, 2)
    on.tend()
    on.work()  # tagged; then a text job finds something
    with tx(on.conn):
        safety.hold(on.conn, "main", late[0], "text")
        safety.hold(on.conn, "main", new[0], "text")
    on.immich.touch(new[0], _later(5), new_file=True)
    on.go()
    assert set(new + late) & on.album("New")["assets"] == {new[1]}
    assert on.immich._by_id[new[0]]["exifInfo"].get("rating") != 3


def test_a_flagged_item_is_stopped_in_every_rules_run(env, monkeypatch):
    from siftar.rules import job

    a = env.immich.asset_ids()[0]
    monkeypatch.setattr(job, "safety_flagged", lambda _c, _i, x: x == a)
    env.full()
    assert env.album("New")["assets"] == set(env.immich.asset_ids()) - {a}


def test_trash_stacks_and_clean_ups_never_run_by_themselves(env):
    env.write(
        "stack_within_s = 3600\nduplicates = { stack = true }\n"
        '[[albums]]\nrename = "New"\nto = "Newer"\n'
        + ALL.replace("rating = 3", "stack = true")
        + STACK
    )
    env.full()
    assert env.refused() is None
    assert env.sorting()["runs"] == {
        "rules": 1,
        "trash": 0,
        "stack": 2,
        "albums": 1,
        "duplicates": 1,
    }
    stacks = len(env.immich.stacks)
    new = env.upload(3)
    env.go()
    assert len(env.immich.stacks) == stacks
    # No second album under the old name: rules follow the rename.
    assert env.album("New") is None and set(new) <= env.album("Newer")["assets"]
    # Renaming again takes a real run first, so the album is never made twice.
    env.write(ALL + '\n[[albums]]\nrename = "New"\nto = "Newest"\n')
    env.rules(False)
    more = env.upload(1, 2)
    env.go()
    assert env.sorting()["waiting_reason"] == "rules_changed"
    assert env.refused() == "needs_real_run"
    assert env.tags(more[0]) and env.album("Newest") is None


def test_an_item_for_the_trash_is_left_for_your_own_run(
    cfg, conn, breaker, clock, tmp_path, monkeypatch
):
    e = _env(cfg, conn, breaker, clock, tmp_path)
    e.cfg = e.cfg.model_copy(update={"rules": e.cfg.rules.model_copy(update={"allow_trash": True})})
    sky = '\n[[rules]]\ntitle = "Out"\nwhen = { any = ["Scene/Nope"] }\nthen = { trash = true }\n'
    e.write(ALL + sky)
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.rules(False)
    e.rules(True, confirm_large=True, confirm_trash=True)
    assert e.refused() is None and e.sorting()["runs"]["trash"] == 1
    new = e.upload(1)
    # The same rules, but now the trash rule matches the new item.
    out = Rules.model_validate(tomllib.loads((ALL + sky).replace("Scene/Nope", f"Scene/{CANARY}")))
    monkeypatch.setattr("siftar.rules.job.load_rules", lambda _p: out)
    e.go()
    (job,) = e.sorters()
    assert json.loads(job["counters"])["assets_left_for_trash_rule"] == 1
    assert new[0] not in e.album("New")["assets"]
    assert not e.immich._by_id[new[0]]["isTrashed"]
    e.client.close()


def test_a_new_album_in_an_automatic_run_is_recorded_and_undone(env):
    """The full run matched nothing, so the album comes with the first new item."""
    env.write(ALL.replace(CANARY, "Grass"))
    env.full()
    assert env.refused() is None
    # However many the full run found: Immich no longer has the album.
    if (had := env.album("New")) is not None:
        env.immich.albums = {k: a for k, a in env.immich.albums.items() if a is not had}
    new = env.upload(6)
    env.go()
    grass = {a for a in new if any(t.endswith("/Grass") for t in env.tags(a))}
    assert grass and env.album("New")["assets"] == grass
    (job,) = env.sorters()
    acts = [
        r["action"]
        for r in env.conn.execute("SELECT action FROM ledger WHERE job_id = ?", (job["id"],))
    ]
    assert acts.count(Action.ALBUM_CREATE.value) == 1
    _, res = run_undo(env.conn, env.cfg, "main", env.client, job["id"], live=True, **env.kw())
    assert res.state is JobState.DONE and env.album("New")["assets"] == set()


# -- what stops it -----------------------------------------------------------------


def _waits_and_goes_on(e: REnv, minutes: float) -> None:
    done = len(e.sorters())
    new = e.upload(2, minutes)
    e.go()
    v = e.sorting()
    assert v["state"] == "waiting_for_you" and v["waiting_reason"] == "rules_changed"
    assert v["waiting"] == 2 and len(e.sorters()) == done
    assert e.tags(new[0])  # tagging isn't held up
    assert e.refused() is not None
    e.full()
    assert e.refused() is None
    e.go()
    assert e.sorting()["waiting"] == 0


def test_changed_rules_wait_for_a_new_approval(on):
    on.write(ALL + EXTRA)
    _waits_and_goes_on(on, 1)


def test_merged_tags_wait_for_a_new_approval(on):
    from siftar.tagging import layer

    before = autorules.fingerprint(on.conn, on.cfg, "main")
    lay = layer.load(on.conn)
    merged = layer.Layer(merges={"Scene/Grass": "Scene/Sky"})
    assert layer.version(merged) != layer.version(lay)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(layer, "load", lambda _c: merged)
        assert autorules.fingerprint(on.conn, on.cfg, "main") != before
        with tx(on.conn):
            autorules._add(on.conn, "main", on.immich.asset_ids()[:1])
        assert autorules.schedule(on.conn, on.cfg, "main") is None
    assert on.sorting()["waiting_reason"] == "rules_changed"


def test_a_changed_mapping_waits_for_a_new_approval(on, tmp_path):
    path = tmp_path / "mapping.toml"
    path.write_text(path.read_text().replace("threshold = 0.3", "threshold = 0.31"))
    on.dry_run()
    autotag.switch_on(on.conn, on.cfg, "main")
    _waits_and_goes_on(on, 1)


def test_a_real_run_from_before_the_tags_changed_does_not_count(on, tmp_path):
    autorules.switch_off(on.conn, "main")
    path = tmp_path / "mapping.toml"
    path.write_text(path.read_text() + "# changed\n")
    on.upload(4)
    on.backfill()
    autotag.switch_on(on.conn, on.cfg, "main")
    _, dry = on.rules(False)
    assert dry.report["assets_changed"] == 4
    assert on.refused() == "needs_real_run"
    run, _ = on.rules(True, confirm_large=True)
    assert on.refused() is None
    assert autorules.load(on.conn, "main")["approved"]["run"] == run


def test_new_items_since_the_real_run_do_not_ask_for_another(on):
    full = autorules.load(on.conn, "main")["approved"]["run"]
    autorules.switch_off(on.conn, "main")
    on.upload(3)
    on.go()  # tagged, not sorted
    _, dry = on.rules(False)
    assert dry.report["assets_changed"] == 3
    assert on.refused() is None
    assert autorules.load(on.conn, "main")["approved"]["run"] == full


def test_a_real_run_written_from_the_page_notes_the_tags_it_started_with(env, tmp_path):
    """The page copies the dry run's settings. The tags may have changed since."""
    dry, _ = env.rules(False)
    path = tmp_path / "mapping.toml"
    path.write_text(path.read_text() + "# changed\n")
    with TestClient(create_app(env.cfg, admin_key=KEY)) as c:
        r = c.post(f"/api/jobs/{dry}/write", json={}, headers=AUTH)
        assert r.status_code == 201
    env.work()
    tags = [json.loads(job_row(env.conn, j)["params"])["tags"] for j in (dry, r.json()["job"])]
    assert tags[0] != tags[1] == autorules.fingerprint(env.conn, env.cfg, "main")[1]


def test_undoing_the_real_run_stops_it(on):
    full = autorules.load(on.conn, "main")["approved"]["run"]
    run_undo(on.conn, on.cfg, "main", on.client, full, live=True, **on.kw())
    on.upload(1)
    on.go()
    assert on.sorting()["waiting_reason"] == "rules_changed" and on.sorters() == []
    assert on.refused() == "needs_real_run"


def test_a_queued_batch_does_not_run_after_a_change(on):
    on.upload(1)
    on.tend()
    on.work()
    on.tend()  # the sorting batch is queued
    on.write(ALL + EXTRA)
    on.work()
    (job,) = on.sorters()
    assert (job["state"], job["pause_reason"]) == ("paused", PauseReason.RULES_CHANGED.value)
    on.full()
    assert on.refused() is None
    on.go()
    assert [r["state"] for r in on.sorters()] == ["failed", "done"]


def test_kill_switch(on):
    on.upload(1)
    on.tend()
    on.work()
    on.tend()
    with tx(on.conn):
        kv_set(on.conn, PAUSE_KV, "1")
    on.work()
    assert on.sorters()[0]["pause_reason"] == PauseReason.KILL_SWITCH.value
    assert on.sorting()["state"] == "paused"
    with tx(on.conn):
        kv_set(on.conn, PAUSE_KV, None)
    on.go()
    assert on.sorters()[0]["state"] == "done"


def test_a_stuck_batch_does_not_hold_up_tagging(on):
    on.upload(1)
    on.tend()
    on.work()
    on.tend()
    (job,) = on.sorters()
    with tx(on.conn):
        on.conn.execute(
            "UPDATE jobs SET state = 'paused', pause_reason = 'run_cap' WHERE id = ?", (job["id"],)
        )
    more = on.upload(2, 2)
    on.go()
    assert all(on.tags(a) for a in more)
    v = on.sorting()
    assert v["waiting_reason"] == "batch_paused" and v["batch"] == job["id"] and v["waiting"] == 3
    # Stopped by you: its item is let go, the others are sorted.
    with tx(on.conn):
        on.conn.execute(
            "UPDATE jobs SET state = 'failed', pause_reason = 'operator' WHERE id = ?",
            (job["id"],),
        )
    on.go()
    assert set(more) <= on.album("New")["assets"] and on.sorting()["waiting"] == 0


def test_a_failed_batch_is_tried_again(on):
    new = on.upload(1)
    on.tend()
    on.work()
    on.tend()
    (job,) = on.sorters()
    with tx(on.conn):
        on.conn.execute(
            "UPDATE jobs SET state = 'failed', pause_reason = 'siftar_fault' WHERE id = ?",
            (job["id"],),
        )
    on.go()
    assert on.sorting()["waiting_reason"] == "batch_failed"
    assert on.refused() is None  # Try again
    on.go()
    assert new[0] in on.album("New")["assets"]


def test_a_restart_in_the_middle_of_a_batch(cfg, conn, breaker, clock, tmp_path):
    """Half written, cut off, then finished: once each, and no second album."""
    from siftar.worker import _note_claimed, recover

    e = _env(cfg, conn, breaker, clock, tmp_path)
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.full()
    assert e.refused() is None
    new = e.upload(6)
    e.tend()
    e.work()
    e.tend()
    (job,) = e.sorters()
    writes = {"n": 0}

    class Cut(BaseException):
        pass

    def cut(req: httpx.Request):
        if req.method == "PUT":
            writes["n"] += 1
            if writes["n"] == 8:  # in the fourth item, between its album and its rating
                raise Cut()
        return None

    e.immich.hook = cut
    with pytest.raises(Cut):
        e.work()
    e.immich.hook = None
    assert job_row(e.conn, job["id"])["state"] == "running"
    with tx(e.conn):
        _note_claimed(e.conn, [job["id"]])
    e.conn.close()
    e.conn = connect(e.cfg.db_path)
    assert recover(e.conn) == [job["id"]]
    assert e.work() == [job["id"]]
    assert set(new) <= e.album("New")["assets"]
    assert all(e.immich._by_id[a]["exifInfo"]["rating"] == 3 for a in new)
    twice = e.conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM ledger WHERE job_id = ?"
        " GROUP BY asset_id, action, target HAVING COUNT(*) > 1)",
        (job["id"],),
    ).fetchone()[0]
    assert twice == 0
    e.client.close()
    e.conn.close()


def test_an_item_that_failed_halfway_is_finished_later(on):
    """Its first try put it in the album; that doesn't make it "sorted before"."""
    new = on.upload(1)
    on.tend()
    on.work()
    on.tend()

    def fail(req: httpx.Request):
        if req.method == "PUT" and "/assets" in req.url.path and "albums" not in req.url.path:
            return httpx.Response(400)
        return None

    on.immich.hook = fail
    on.work()
    on.immich.hook = None
    assert new[0] in on.album("New")["assets"]
    assert on.immich._by_id[new[0]]["exifInfo"].get("rating") != 3
    on.go()
    assert len(on.sorters()) == 1  # not before its retry time
    with tx(on.conn):
        on.conn.execute(
            "UPDATE assets SET next_retry = '2020-01-01T00:00:00+00:00' WHERE status = 'failed'"
        )
    on.go()
    assert on.immich._by_id[new[0]]["exifInfo"]["rating"] == 3


def test_switched_off_and_on_again_misses_nothing(on):
    autorules.switch_off(on.conn, "main")
    new = on.upload(2)
    on.go()
    assert on.sorters() == [] and on.sorting()["waiting"] == 0
    assert on.refused() is None
    assert on.sorting()["waiting"] == 2
    on.go()
    assert set(new) <= on.album("New")["assets"]


def test_tag_new_uploads_off_stops_sorting_too(on):
    on.upload(1)
    on.tend()
    on.work()
    autotag.switch_off(on.conn, "main")
    on.go()
    assert on.sorters() == [] and on.sorting()["state"] == "tagging_off"


def test_daily_cap(cfg, conn, breaker, clock, tmp_path):
    e = _env(cfg, conn, breaker, clock, tmp_path, autotag={"max_items_per_day": 3})
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.full()
    assert e.refused() is None
    ids = e.immich.asset_ids()
    create_job(
        e.conn,
        JobKind.REORGANIZE,
        JobMode.LIVE,
        instance="main",
        caps={"items": 2},
        params={"auto": 1},
    )
    with tx(e.conn):
        e.conn.execute("UPDATE jobs SET state = 'done' WHERE state = 'pending'")
        autorules._add(e.conn, "main", ids[:3])
    e.go()
    v = e.sorting()
    assert v["items_today"] == 3 and v["waiting"] == 2 and v["state"] == "daily_cap"
    assert v["limit_frees_at"]
    e.client.close()


# -- its own large-change check ------------------------------------------------------


@pytest.fixture
def small(cfg, conn, breaker, clock, tmp_path):
    """A window of 4 items; no picture in the library matches the rule."""
    e = _env(
        cfg,
        conn,
        breaker,
        clock,
        tmp_path,
        rails={"same_tag_min_assets": 4, "same_tag_ratio": 1.0},
        autotag={"batch_size": 4},
    )
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.full()
    assert e.refused() is None
    st = autorules.load(e.conn, "main")
    assert st["approved"]["shares"] == {"0": 1.0}  # every picture has the tag
    yield e
    e.client.close()


def _usual(e: REnv, shares: dict[str, float]) -> None:
    st = autorules.load(e.conn, "main")
    st["approved"]["shares"] = shares
    with tx(e.conn):
        autorules._save(e.conn, "main", st)


def test_a_rule_most_of_the_library_matches_never_trips_it(small):
    small.upload(8)
    small.go()
    assert [r["state"] for r in small.sorters()] == ["done", "done"]


def test_a_rule_that_matches_far_more_than_usual_pauses_before_writing(small):
    _usual(small, {"0": 0.1})
    few = small.upload(3)
    small.go()
    assert set(few) <= small.album("New")["assets"]  # too few to tell
    new = small.upload(4, 2)
    small.go()
    job = small.sorters()[-1]
    assert (job["state"], job["pause_reason"]) == ("paused", PauseReason.RULE_JUMP.value)
    assert not set(new) & small.album("New")["assets"]  # nothing written
    assert small.sorting()["waiting_reason"] == "batch_paused"
    # Continue without looking: it stops again. With an OK it goes on, and one
    # import asks once.
    for confirm, state in ((None, "paused"), (1, "done")):
        with tx(small.conn):
            small.conn.execute(
                "UPDATE jobs SET state = 'pending', params = ? WHERE id = ?",
                (
                    json.dumps(
                        {**json.loads(job["params"]), **({"confirm": 1} if confirm else {})}
                    ),
                    job["id"],
                ),
            )
        small.work()
        assert small.sorters()[-1]["state"] == state
    assert set(new) <= small.album("New")["assets"]
    small.upload(4, 3)
    small.go()
    assert small.sorters()[-1]["state"] == "done"
    assert autorules.load(small.conn, "main")["ok_rules"] == ["0"]


def test_the_go_ahead_ends_when_the_share_is_back_to_normal(small):
    _usual(small, {"0": 0.1})
    w = autorules.Window(small.conn, small.cfg, "main")
    w.confirmed = True
    w.observe({f"a{i}": [0] for i in range(4)})
    w.confirmed = False
    w.observe({f"b{i}": [0] for i in range(4)})
    w.observe({f"c{i}": [] for i in range(4)})
    assert autorules.load(small.conn, "main")["ok_rules"] == []
    from siftar.rails import RailTripped

    with pytest.raises(RailTripped):
        w.observe({f"d{i}": [0] for i in range(4)})
    n = small.conn.execute("SELECT COUNT(*) FROM autorules_window").fetchone()[0]
    assert n == 4


def test_new_rules_start_the_window_over(small):
    small.upload(3)
    small.go()
    assert small.conn.execute("SELECT COUNT(*) FROM autorules_window").fetchone()[0] == 3
    small.write(EXTRA + ALL)  # the same rule, now in second place
    small.full()
    assert small.refused() is None
    assert small.conn.execute("SELECT COUNT(*) FROM autorules_window").fetchone()[0] == 0
    assert autorules.load(small.conn, "main")["approved"]["shares"] == {"1": 1.0}


# -- undo and the page ----------------------------------------------------------------


def test_undo_a_day_and_say_what_stays(on):
    old = set(on.album("New")["assets"])
    new = on.upload(3)
    on.go()
    day = dt.datetime.now(dt.UTC).date().isoformat()
    with TestClient(create_app(on.cfg, admin_key=KEY)) as c:
        path = "/api/autotag/main/undo-day"
        r = c.post(path, json={"day": day}, headers=AUTH)
        assert r.status_code == 201 and r.json()["items_sorted_by_rules"] == 3
        path = "/api/autorules/main/undo-day"
        early = c.post(path, json={"day": day, "live": True}, headers=AUTH)
        assert (early.status_code, early.json()["error"]) == (409, "dry_run_required")
        dry = c.post(path, json={"day": day}, headers=AUTH)
        assert dry.status_code == 201 and dry.json()["items_sorted_by_rules"] == 0
        on.work()
        assert c.post(path, json={"day": day, "live": True}, headers=AUTH).status_code == 201
        on.work()
        assert on.album("New")["assets"] == old
        assert all(on.immich._by_id[a]["exifInfo"].get("rating") != 3 for a in new)
        assert on.tags(new[0])  # the tags stay
        assert c.post(path, json={"day": day}, headers=AUTH).status_code == 409
    rows = [b for b in views.history(on.conn)["batches"] if b.get("auto")]
    assert {(b["kind"], b["of"]) for b in rows} == {
        ("tag", "tag"),
        ("reorganize", "reorganize"),
        ("undo", "reorganize"),
    }


def test_api_switch_status_and_notice(on):
    from siftar.notify.conditions import collect
    from siftar.notify.words import Code

    with TestClient(create_app(on.cfg, admin_key=KEY)) as c:
        r = c.post("/api/autorules/main", json={"on": False}, headers=AUTH)
        assert r.status_code == 200 and r.json()["on"] is False
        assert c.post("/api/autorules/nope", json={"on": True}, headers=AUTH).status_code == 404
        assert c.post("/api/autorules/main", json={"on": True}, headers=AUTH).status_code == 200
        on.write(ALL + EXTRA)
        on.upload(1)
        on.go()
        no = c.post("/api/autorules/main", json={"on": True}, headers=AUTH)
        assert (no.status_code, no.json()["error"]) == (409, "dry_run_required")
        st = c.get("/api/status", headers=AUTH).json()
        assert st["instances"][0]["autorules"]["waiting_reason"] == "rules_changed"
        assert {"reason": "autorules_rules_changed", "instance": "main", "servers": 1} in st[
            "waiting"
        ]
        assert CANARY not in json.dumps(st)
    told = collect(on.conn, on.cfg, dt.datetime.now(dt.UTC))
    assert Code.AUTORULES_WAITING in told.values()


def test_counts_by_rule_stay_off_the_page(on):
    dry = on.conn.execute(
        "SELECT * FROM jobs WHERE kind = 'reorganize' AND mode = 'dry_run'"
    ).fetchone()
    assert json.loads(dry["counters"])["rule_hits.r0"] == 6
    assert not any(k.startswith("rule_hits") for k in views.job(on.conn, dry["id"])["counts"])


def test_cli(on, capsys):
    from siftar.cli import build_parser, cmd_autotag

    p = build_parser()
    for verb, state in (("off", False), ("on", True), ("status", True)):
        assert cmd_autotag(on.cfg, p.parse_args(["autorules", verb, "main"])) == 0
        assert json.loads(capsys.readouterr().out)["on"] is state


def test_a_stopped_batch_lets_its_items_go_and_cannot_be_continued(on):
    """As with tag new uploads: a rules run you start yourself still sorts them."""
    from siftar import carry_on
    from siftar.jobs import job_row, stop_now

    first = on.upload(2)
    on.tend()
    on.work()
    on.tend()
    (job,) = on.sorters()
    assert job["state"] == "pending"
    with tx(on.conn):
        stop_now(on.conn, job, keep=carry_on.keeps_place(job))
    assert carry_on.refusal(on.conn, on.cfg, job_row(on.conn, job["id"])) == "stopped_no_place"
    later = on.upload(1, 3)
    on.go()
    assert len(on.sorters()) == 2 and on.sorting()["waiting"] == 0
    assert set(later) <= on.album("New")["assets"]
    assert not set(first) & on.album("New")["assets"]
    on.full()
    assert set(first) <= on.album("New")["assets"]


def test_a_batch_whose_tags_changed_still_waits(on):
    on.upload(1)
    on.tend()
    on.work()
    on.tend()
    (job,) = on.sorters()
    with tx(on.conn):
        params = {**json.loads(job["params"]), "tags": "map-other"}
        on.conn.execute("UPDATE jobs SET params = ? WHERE id = ?", (json.dumps(params), job["id"]))
    on.work()
    (job,) = on.sorters()
    assert (job["state"], job["pause_reason"]) == ("paused", "rules_changed")
