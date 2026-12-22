"""Rules on people, places, days, cameras and "in no album" (rules/facts.py)."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from starlette.testclient import TestClient
from test_autorules import AUTH, _env
from test_autotag import KEY
from test_rules import REnv as TagEnv
from test_tagging import _cfg

from siftar import autorules, autotag, cli
from siftar.ai import names
from siftar.api import views
from siftar.api.app import create_app
from siftar.db import tx
from siftar.jobs import JobState, ask_stop, job_row
from siftar.leave import store as leave
from siftar.rails import PauseReason
from siftar.rules import edit, merged
from siftar.rules.job import check_rules, rules_version, run_version
from siftar.rules.model import Rules, When, load_rules, matching
from siftar.tagging import layer as tag_layer
from siftar.tagging import safety
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.undo import run_undo

NOBODY = "00000000-0000-4000-8000-000000000000"
SKY = 'any = ["Scene/Sky"]'


def rule(cond: str, then: str = 'album = "Picked"', title: str = "One") -> str:
    return f'[[rules]]\ntitle = "{title}"\nwhen = {{ {SKY}, {cond} }}\nthen = {{ {then} }}\n'


class Env(TagEnv):
    def write(self, *rules: str) -> None:
        self.rules_path.write_text("\n".join(rules))

    def album(self, title: str = "Picked") -> set[int]:
        for a in self.immich.albums.values():
            if a["albumName"] == f"Siftar: {title}":
                return {self.ids.index(x) for x in a["assets"]}
        return set()

    def params(self, job: int) -> dict:
        return json.loads(job_row(self.conn, job)["params"] or "{}")


def make(cfg, conn, breaker, clock, tmp_path, n: int = 10) -> Env:
    e = Env(_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=n))
    for i in range(n):
        e.score(i, {"sky": 0.9})
    e.dry_then_live()
    return e


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    e = make(cfg, conn, breaker, clock, tmp_path)
    yield e
    e.client.close()


@pytest.fixture
def many(cfg, conn, breaker, clock, tmp_path):
    e = make(cfg, conn, breaker, clock, tmp_path, 60)
    yield e
    e.client.close()


# -- the file --------------------------------------------------------------------


@pytest.mark.parametrize(
    "when",
    [
        {"people": [NOBODY], "server": "main"},  # no tag
        {"any": ["A/B"], "people": [NOBODY]},  # whose people?
        {"any": ["A/B"], "server": "main"},
        {"any": ["A/B"], "people": ["Someone"], "server": "main"},
        {"any": ["A/B"], "places": [" "]},
        {"any": ["A/B"], "cameras": ["x" * 101]},
        {"any": ["A/B"], "taken_from": "2024-13-01"},
        {"any": ["A/B"], "taken_from": "20240101"},
        {"any": ["A/B"], "taken_from": "2024-02-01", "taken_to": "2024-01-01"},
        {"any": ["A/B"], "in_no_album": False},
    ],
)
def test_conditions_that_make_no_sense_are_refused(when):
    with pytest.raises(ValueError):
        When.model_validate(when)


@pytest.mark.parametrize(
    ("more", "ok"),
    [
        ({"people": [NOBODY], "server": "main"}, False),
        ({"places": ["Lisbon"]}, False),
        ({"in_no_album": True}, False),
        ({"taken_to": "2020-01-01"}, True),
        ({"cameras": ["Old"]}, True),
    ],
)
def test_what_a_trash_rule_may_ask(more, ok):
    r = {"rules": [{"title": "x", "when": {"any": ["A/B"], **more}, "then": {"trash": True}}]}
    if ok:
        Rules.model_validate(r)
    else:
        with pytest.raises(ValueError):
            Rules.model_validate(r)


def test_a_person_is_kept_as_an_id_and_a_day_as_text(tmp_path):
    p = tmp_path / "r.toml"
    link = f"https://photos.example.org/people/{NOBODY}?previousRoute=x"
    p.write_text(rule(f'people = ["{link}"], server = "main", taken_from = 2024-01-02'))
    w = load_rules(p).rules[0].when
    assert (w.people, w.taken_from) == ([NOBODY], "2024-01-02")
    text = edit.dump(load_rules(p))
    p.write_text(text)
    assert load_rules(p).rules[0].when == w and "photos.example" not in text


def test_an_update_asks_nobody_for_a_new_dry_run(tmp_path, conn):
    """The versions of a rules file from before, and of a trash rule that was
    confirmed for merged tags, stay the same."""
    p = tmp_path / "r.toml"
    p.write_text('[[rules]]\ntitle = "A"\nwhen = { any = ["A/B"] }\nthen = { trash = true }\n')
    assert rules_version(p) == run_version(conn, p) == "rules-6d0b54842b20e308"
    layer = tag_layer.Layer(merges={"A/C": "A/B"})
    fp = merged.fingerprint(load_rules(p).rules[0], layer)
    assert fp == "c624335dd04bdc88bb3ff9c6bb513e5a3c6e7b38d2154ba785b03da62c84fc06"


def test_without_leaves_every_other_rule_its_place():
    r = Rules.model_validate(
        {
            "rules": [
                {"title": t, "when": {"any": ["A/B"]}, "then": {"rating": n}}
                for n, t in enumerate("abc")
            ]
        }
    )
    assert matching(merged.without(r, {1}), {"A/B"}, "image") == [0, 2]


def test_a_rule_that_asks_more_never_matches_unasked():
    r = Rules.model_validate(
        {
            "rules": [
                {"title": "x", "when": {"any": ["A/B"], "places": ["X"]}, "then": {"rating": 1}}
            ]
        }
    )
    assert matching(r, {"A/B"}, "image") == []
    assert matching(r, {"A/B"}, "image", None, lambda _: None) == []


# -- each condition ----------------------------------------------------------------


def _people(e: Env) -> str:
    who = e.immich.person([e.ids[1], e.ids[2]])
    e.immich.person([e.ids[2], e.ids[3]])
    return f'people = ["{who}"], server = "main"'


def _places(e: Env) -> str:
    e.immich.shot(e.ids[1], city="Porto", state="Porto", country="Portugal")
    e.immich.shot(e.ids[2], city="Lisbon", state=None, country="Portugal")
    e.immich.shot(e.ids[3], city="Lisbon", state="Maine", country="United States")
    return 'places = ["porto", "LISBON,  Portugal"]'


def _days(e: Env) -> str:
    for i, day in ((1, "2024-06-01"), (2, "2024-06-30"), (3, "2024-07-01"), (4, "2024-05-31")):
        e.immich.shot(e.ids[i], day=day)
    return 'taken_from = "2024-06-01", taken_to = "2024-06-30"'


def _cameras(e: Env) -> str:
    e.immich.shot(e.ids[1], make="Acme", model="One")
    e.immich.shot(e.ids[2], make="Other", model="Two")
    e.immich.shot(e.ids[3], make="Other", model="One")
    return 'cameras = ["acme one", "two"]'


def _no_album(e: Env) -> str:
    next(iter(e.immich.albums.values()))["assets"] -= {e.ids[1], e.ids[2]}
    return "in_no_album = true"


@pytest.mark.parametrize("cond", [_people, _places, _days, _cameras, _no_album])
def test_a_condition_from_dry_run_to_undo(env, cond):
    env.write(rule(cond(env)))
    writes = env.immich.writes
    dry, res = env.rules(False)
    assert res.state is JobState.DONE and env.immich.writes == writes
    assert res.report.counts()["album_adds"] == 2
    plan = views.plan(env.conn, env.cfg, dry)
    assert plan["rules"] == [{"rule": 1, "items": 2}]
    assert not any(k.startswith(("rule_hits.", "rule_says.")) for k in plan["job"]["counts"])
    live, res = env.rules(True)
    assert res.state is JobState.DONE and env.album() == {1, 2}
    # Again: nothing to do. "In no album" doesn't trip over its own album.
    for real in (False, True):
        _, res = env.rules(real)
        c = res.report.counts()
        assert (c.get("assets_changed", 0), c["assets_unchanged"]) == (0, 10)
    run_undo(env.conn, env.cfg, "main", env.client, live, live=True)
    assert env.album() == set()


def test_all_kinds_must_hold(env):
    who = env.immich.person([env.ids[1], env.ids[2]])
    env.immich.shot(env.ids[2], city="Porto")
    env.immich.shot(env.ids[3], city="Porto")
    env.write(rule(f'people = ["{who}"], server = "main", places = ["Porto"]'))
    env.rules_dry_then_live()
    assert env.album() == {2}


def test_people_of_another_server_match_nothing_and_ask_nothing(env):
    env.write(rule(f'people = ["{NOBODY}"], server = "backup"'))
    env.client.iter_details = None  # a call would fail
    _, res = env.rules(False)
    assert res.state is JobState.DONE and "assets_changed" not in res.report.counts()


def test_albums_others_share_count_and_what_siftar_adds_does_not(env):
    user = next(iter(env.immich.albums.values()))
    user["assets"].clear()
    env.immich.user_album([env.ids[4]], owner="0b0b0b0b-0000-4000-8000-000000000009")
    handed = env.immich.user_album([env.ids[5]])
    env.write(
        rule("in_no_album = true", 'album = "Mine"'),
        f'[[albums]]\nadopt = "{handed}"\nname = "Mine"\nallow = true\n',
    )
    env.rules_dry_then_live()
    inside = {env.ids.index(a) for a in env.immich.albums[handed]["assets"]}
    assert inside == set(range(10)) - {4}
    for real in (False, True):
        _, res = env.rules(real, confirm_large=True)
        assert res.report.counts().get("assets_changed", 0) == 0
    # The user files one by hand: the rule takes its own copy back.
    user["assets"].add(env.ids[7])
    env.rules_dry_then_live()
    inside = {env.ids.index(a) for a in env.immich.albums[handed]["assets"]}
    assert inside == set(range(10)) - {4, 7}


def test_archived_items_are_still_told_about(env):
    env.immich.shot(env.ids[1], city="Porto")
    env.write(rule('places = ["Porto"]', "archive = true"))
    env.rules_dry_then_live()
    assert env.asset(1)["visibility"] == "archive"
    _, res = env.rules_dry_then_live()
    assert "assets_changed" not in res.report.counts()
    env.write(rule('places = ["Porto"]', "archive = true").replace("when", "enabled = false\nwhen"))
    env.rules_dry_then_live()
    assert env.asset(1)["visibility"] == "timeline"


def test_trash_by_day_and_stacks_by_place(env):
    env.cfg = env.cfg.model_copy(
        update={"rules": env.cfg.rules.model_copy(update={"allow_trash": True})}
    )
    env.immich.shot(env.ids[1], day="2001-01-01")
    for i in (2, 3):
        env.immich.shot(env.ids[i], city="Porto")
    env.write(
        rule('taken_to = "2001-12-31"', "trash = true"),
        rule('places = ["Porto"]', "stack = true", "Two"),
    )
    env.immich.unread(env.ids[4])
    env.rules(False)
    _, res = env.rules(True, confirm_trash=True)
    assert res.state is JobState.DONE
    assert [a["isTrashed"] for a in env.immich.assets] == [i == 1 for i in range(10)]
    assert {env.ids.index(a) for s in env.immich.stacks.values() for a in s} == {2, 3}


# -- when Immich can't tell ----------------------------------------------------------


def test_a_person_that_is_gone_pauses_and_names_the_rule(env):
    who = env.immich.person([env.ids[1]])
    env.write(rule("in_no_album = true"), rule(f'people = ["{who}"], server = "main"', title="B"))
    env.rules_dry_then_live()
    env.write(
        rule("in_no_album = true"), rule(f'people = ["{NOBODY}"], server = "main"', title="B")
    )
    job, res = env.rules(False)
    assert (res.state, res.reason) == (JobState.PAUSED, PauseReason.RULE_FACTS)
    assert views.job(env.conn, job)["rules"] == [2]
    # In a real run too, and nothing is taken back.
    env.write(rule(f'people = ["{who}"], server = "main"'))
    env.rules_dry_then_live()
    env.asset(1)["_people"].clear()
    writes = env.immich.writes
    job, res = env.rules(True)
    assert res.reason is PauseReason.RULE_FACTS and env.immich.writes == writes
    assert env.album() == {1}


@pytest.mark.parametrize("what", ["people", "details", "items"])
def test_a_server_that_tells_nothing_pauses(env, what):
    who = env.immich.person([env.ids[1]])
    env.write(rule(f'people = ["{who}"], server = "main"'), rule('places = ["X"]', title="B"))
    search = env.immich._search

    def poorer(body):
        r = search(body)
        if body.get("withExif"):
            doc = r.json()
            for a in doc["assets"]["items"]:
                a.pop({"people": "people", "details": "exifInfo", "items": ""}[what], None)
            if what == "items":
                doc["assets"]["items"] = []
            return type(r)(200, json=doc)
        return r

    env.immich._search = poorer
    job, res = env.rules(False)
    assert res.reason is PauseReason.RULE_FACTS
    assert views.job(env.conn, job)["rules"] == ([1] if what == "people" else [1, 2])


def test_an_item_immich_has_not_read_stays_as_it_is(env):
    for i in (1, 2):
        env.immich.shot(env.ids[i], city="Porto")
    env.write(rule('places = ["Porto"]'))
    env.rules_dry_then_live()
    env.immich.unread(env.ids[1])  # being read again
    env.immich.unread(env.ids[2], yes=False)  # read again: somewhere else
    _, res = env.rules_dry_then_live()
    assert env.album() == {1} and res.report.counts()["assets_not_told"] == 1


def test_a_short_outage_is_waited_out(env):
    env.immich.shot(env.ids[1], city="Porto")
    env.write(rule('places = ["Porto"]'))
    details, tries = env.client.iter_details, []

    def shaky(**kw):
        tries.append(1)
        if len(tries) < 3:
            env.immich.next_statuses += [500]
        yield from details(**kw)

    env.client.iter_details = shaky
    _, res = env.rules(False)
    assert res.state is JobState.DONE and len(tries) == 3
    assert res.report.counts()["album_adds"] == 1


def test_stop_and_the_kill_switch_are_heard_between_pages(env):
    env.write(rule('places = ["X"]'))
    details = env.client.iter_details

    def pages(**kw):
        for page in details(**kw):
            ask_stop(env.conn, job_now())
            yield page

    def job_now() -> int:
        return env.conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0]

    env.client.iter_details = pages
    job, res = env.rules(False)
    assert (res.state, res.reason) == (JobState.FAILED, PauseReason.OPERATOR)
    env.client.iter_details = details
    assert env.rules(False)[1].state is JobState.DONE  # the ask doesn't linger

    def broken(**kw):
        (env.cfg.siftar.data_dir / "PAUSE").touch()
        yield from details(**kw)

    env.client.iter_details = broken
    _, res = env.rules(False)
    assert res.reason is PauseReason.KILL_SWITCH


def test_a_rule_that_loses_most_of_its_items_asks_first(many):
    e = many
    who = e.immich.person(e.ids[:24])
    e.write(rule("cameras = ['none']", title="A"), rule(f'people = ["{who}"], server = "main"'))
    e.rules(False)
    e.rules(True, confirm_large=True)
    assert e.album() == set(range(24))
    row = e.conn.execute("SELECT * FROM rule_matches ORDER BY items").fetchall()
    assert [r["items"] for r in row] == [0, 24]
    for i in range(12, 24):  # half is still fine
        e.asset(i)["_people"].clear()
    dry, _ = e.rules(False)
    assert "rule_drop" not in [c["name"] for c in views.plan(e.conn, e.cfg, dry)["checks"]]
    e.asset(11)["_people"].clear()
    dry, _ = e.rules(False)
    warned = views.plan(e.conn, e.cfg, dry)["checks"][0]
    assert warned == {"name": "rule_drop", "state": "warn", "rules": [2]}
    # The warning belongs to the dry run, not to the real run written from it.
    with TestClient(create_app(e.cfg, admin_key=KEY)) as c:
        live = c.post(f"/api/jobs/{dry}/write", json={}, headers=AUTH).json()["job"]
        plan = c.get(f"/api/jobs/{live}/plan", headers=AUTH).json()
    assert "rule_drop" not in [x["name"] for x in plan["checks"]]
    assert not {"rules_at", "rules_losing", "losing_shown"} & set(e.params(live))
    with tx(e.conn):
        e.conn.execute("DELETE FROM jobs WHERE id = ?", (live,))
    writes = e.immich.writes
    # An OK given before the question doesn't answer it.
    job, res = e.rules(True, confirm_large=True)
    assert (res.reason, e.immich.writes) == (PauseReason.RULE_DROP, writes)
    assert views.job(e.conn, job)["rules"] == [2]
    _, res = e.rules(True, job_id=job, confirm_large=True)
    assert res.state is JobState.DONE and e.album() == set(range(11))
    assert e.rules(True)[1].state is JobState.DONE  # that is the new normal


# -- safety ------------------------------------------------------------------------


def test_stopped_items_only_lose_what_rules_did(env):
    for i in range(1, 5):
        env.immich.shot(env.ids[i], city="Porto")
    env.write(rule('places = ["Porto"]'))
    env.rules_dry_then_live()
    with tx(env.conn):
        safety.hold(env.conn, "main", env.ids[1], "ocr")
    env.score(2, {"child": 0.9})  # flagged by a model
    env.immich.person([env.ids[3]], born="2015-01-01")
    env.immich.unread(env.ids[3])  # needs no answer to come off
    with tx(env.conn):
        env.conn.execute("DELETE FROM kv WHERE key LIKE 'leave.birthdays%'")
    env.rules_dry_then_live()
    assert env.album() == {4}


def test_items_left_alone_stay(env):
    for i in (1, 2):
        env.immich.shot(env.ids[i], city="Porto")
    who = env.immich.person([env.ids[1]])
    leave.add(env.conn, "main", leave.Kind.PERSON, who, "Siftar")
    env.write(rule('places = ["Porto"]'))
    env.rules_dry_then_live()
    assert env.album() == {2}


def test_nothing_of_it_is_kept_or_said(env, capsys, tmp_path):
    who = env.immich.person([env.ids[1]])
    env.immich.shot(env.ids[1], city="Quinta Secreta", make="Hushcam")
    secret = [who, "Quinta Secreta", "Hushcam", "quinta secreta", "hushcam", "Hidden title"]
    env.write(
        rule(
            f'people = ["{who}"], server = "main", places = ["Quinta Secreta"],'
            ' cameras = ["Hushcam"]',
            title="Hidden title",
        )
    )
    env.rules_dry_then_live()
    assert env.album() == {1}
    out = capsys.readouterr()
    dump = "\n".join(env.conn.iterdump())
    for word in [*secret, CANARY]:
        assert word not in out.out + out.err and word not in dump
    for bad in ('places = [7, "Quinta Secreta"]', '"Quinta Secreta" = 1', "places = Hushcam"):
        env.write(rule(bad, title="Hidden title"))
        try:
            cli.cmd_rules(env.cfg, _args(env.rules_path))
        except ValueError as exc:
            assert type(exc).__name__ == "TOMLDecodeError"
        out = capsys.readouterr()
        assert not any(w in out.out + out.err for w in secret)


def _args(path):
    import argparse

    return argparse.Namespace(rules_command="check", file=path)


def test_check_counts_them(env):
    env.write(rule('places = ["X"], taken_to = "2020-01-01"'), rule("in_no_album = true"))
    c = check_rules(load_rules(env.rules_path))
    assert [c[f"{k}_rules"] for k in ("people", "place", "camera", "date", "no_album")] == [
        0, 1, 0, 1, 1,
    ]  # fmt: skip


def test_ai_apps_never_get_the_name_of_such_an_album(env):
    env.cfg = env.cfg.model_copy(
        update={"rules": env.cfg.rules.model_copy(update={"file": env.rules_path})}
    )
    env.immich.shot(env.ids[1], city="Porto")
    env.write(rule('places = ["Porto"]'), rule('cameras = ["x"]', 'album = "Plain"', "Two"))
    assert not names.album_filter(env.conn, env.cfg)("Picked")  # before it is filled
    env.rules_dry_then_live()
    for text in ("", rule('cameras = ["x"]')):  # the rule is gone, or asks something else
        env.write(text)
        ok = names.album_filter(env.conn, env.cfg)
        assert not ok("picked") and not ok("Siftar: Picked") and ok("Plain")
        assert "Picked" not in names.albums(env.conn, env.cfg, "main")
    env.rules_path.write_text("not = [toml")
    assert not names.album_filter(env.conn, env.cfg)("Plain")


# -- the page ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("when", "then", "code", "field"),
    [
        ({"people": ["Someone"], "server": "main"}, {}, "person_link", "people"),
        ({"people": [NOBODY]}, {}, "person_server", "people"),
        ({"people": [NOBODY], "server": "gone"}, {}, "person_server", "people"),
        ({"places": ["x" * 101]}, {}, "place_name", "places"),
        ({"cameras": [""]}, {}, "camera_name", "cameras"),
        ({"taken_from": "soon"}, {}, "date_format", "taken"),
        ({"taken_from": "2024-02-01", "taken_to": "2024-01-01"}, {}, "date_order", "taken"),
        ({"places": ["X"]}, {"trash": True}, "trash_more", "then"),
    ],
)
def test_problems_have_a_code_and_a_field(env, when, then, code, field):
    raw = {"title": "x", "when": {"any": ["Scene/Sky"], **when}, "then": then or {"rating": 1}}
    res = edit.check(env.cfg, {"rules": [raw]})
    assert {"rule": 0, "code": code, "field": field} in res["problems"]
    assert code in edit.CODES and "Someone" not in json.dumps(res["problems"])


# -- new uploads ---------------------------------------------------------------------

BY_PERSON = """
[[rules]]
title = "With them"
when = {{ any = ["Scene/{tag}"], people = ["{who}"], server = "main" }}
then = {{ album = "Them", rating = 5 }}

[[rules]]
title = "All"
when = {{ any = ["Scene/{tag}"] }}
then = {{ album = "New", rating = 3 }}
"""


@pytest.fixture
def on(cfg, conn, breaker, clock, tmp_path):
    e = _env(cfg, conn, breaker, clock, tmp_path)
    e.who = e.immich.person(e.immich.asset_ids()[:1])
    e.write(BY_PERSON.format(tag=CANARY, who=e.who))
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.full()
    assert e.refused() is None
    yield e
    e.client.close()


def _due(e) -> None:
    """As if the time for the next look had come."""
    with tx(e.conn):
        e.conn.execute("UPDATE autorules_queue SET due_at = '2020-01-01T00:00:00+00:00'")


def _recognise(e, asset: str) -> None:
    e.immich._by_id[asset].setdefault("_people", []).append({"id": e.who, "birthDate": None})


def test_a_face_found_later_still_counts(on):
    a, b = on.upload(2)
    _recognise(on, a)
    on.go()
    assert a in on.album("Them")["assets"] and b not in on.album("Them")["assets"]
    assert {a, b} <= on.album("New")["assets"]
    assert (on.sorting()["later"], on.sorting()["waiting"]) == (1, 0)
    assert on.go() == []  # not before its time
    due = on.conn.execute("SELECT due_at FROM autorules_queue").fetchone()["due_at"]
    wait = dt.datetime.fromisoformat(due) - dt.datetime.now(dt.UTC)
    assert dt.timedelta(minutes=55) < wait <= dt.timedelta(hours=1)

    _recognise(on, b)
    window = on.conn.execute("SELECT COUNT(*) FROM autorules_window").fetchone()[0]
    _due(on)
    on.go()
    assert b in on.album("Them")["assets"] and b in on.album("New")["assets"]
    # What an earlier batch set stays, though the first rule would win.
    assert on.immich._by_id[b]["exifInfo"]["rating"] == 3
    assert on.conn.execute("SELECT COUNT(*) FROM autorules_window").fetchone()[0] == window
    assert on.sorting()["later"] == 0


def test_it_looks_three_more_times_and_then_stops(on):
    on.upload(1)
    on.go()
    for left in (1, 1, 0):
        assert on.sorting()["later"] == 1
        _due(on)
        assert len(on.go()) == 1
        assert on.sorting()["later"] == left
    assert on.go() == []


def test_an_item_not_read_yet_is_sorted_on_a_later_look(on):
    (a,) = on.upload(1)
    on.immich.unread(a)
    on.go()
    assert a not in on.album("New")["assets"] and on.sorting()["later"] == 1
    on.immich.unread(a, yes=False)
    _due(on)
    on.go()
    assert a in on.album("New")["assets"]


def test_a_later_look_keeps_to_an_undo_and_to_the_safety_filter(on):
    a, b, c = on.upload(3)
    on.go()
    job = on.sorters()[-1]["id"]
    with tx(on.conn):
        safety.hold(on.conn, "main", b, "ocr")
    run_undo(on.conn, on.cfg, "main", on.client, job, live=True)
    for x in (a, b, c):
        _recognise(on, x)
    _due(on)
    on.go()
    assert not {a, b, c} & (on.album("Them")["assets"] | on.album("New")["assets"])


def test_a_later_look_takes_back_from_a_stopped_item(on):
    (a,) = on.upload(1)
    on.go()
    assert a in on.album("New")["assets"]
    with tx(on.conn):
        safety.hold(on.conn, "main", a, "ocr")
    _due(on)
    on.go()
    assert a not in on.album("New")["assets"]
    assert on.immich._by_id[a]["exifInfo"]["rating"] is None


def test_later_looks_wait_for_an_approval_and_end_with_the_switch(on):
    on.upload(1)
    on.go()
    _due(on)
    on.write(BY_PERSON.format(tag=CANARY, who=on.who).replace("rating = 3", "rating = 2"))
    assert on.go() == [] and on.sorting()["waiting_reason"] == "rules_changed"
    autorules.switch_off(on.conn, "main")
    assert on.conn.execute("SELECT COUNT(*) FROM autorules_queue").fetchone()[0] == 0


def test_later_looks_count_toward_the_daily_cap(cfg, conn, breaker, clock, tmp_path):
    e = _env(cfg, conn, breaker, clock, tmp_path, autotag={"max_items_per_day": 3})
    e.who = e.immich.person(e.immich.asset_ids()[:1])
    e.write(BY_PERSON.format(tag=CANARY, who=e.who))
    e.backfill()
    autotag.switch_on(e.conn, e.cfg, "main")
    e.full()
    assert e.refused() is None
    e.upload(2)
    e.go()
    _due(e)
    e.go()
    v = e.sorting()
    assert v["items_today"] == 3 and v["state"] == "daily_cap" and v["waiting"] == 1
    e.client.close()


def test_a_batch_that_pauses_names_the_rule_on_the_page(on):
    on.upload(1)
    on.immich._by_id[on.immich.asset_ids()[0]]["_people"].clear()
    on.go()
    s = on.sorting()
    assert (s["waiting_reason"], s["batch_reason"]) == ("batch_paused", "rule_facts")
    assert s["batch_rules"] == [1]
    with TestClient(create_app(on.cfg, admin_key=KEY)) as c:
        job = c.get(f"/api/jobs/{s['batch']}", headers=AUTH)
        assert on.who not in job.text
