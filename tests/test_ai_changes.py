"""Changes AI apps ask for: practice run, the operator's yes, the real run,
undo, and the ways around them that must not work."""

from __future__ import annotations

import datetime as _dt
import json

import pytest
from test_ai import ALL, OWN, PW, SEA, SKY, env  # noqa: F401 - env is a fixture

from siftar import worker
from siftar.ai import changes, marks
from siftar.db import tx, utcnow
from siftar.jobs import job_row
from siftar.leave.guard import UNDO
from siftar.ledger import Action, Change, record
from siftar.rails import PAUSE_KV
from siftar.tagging import layer, safety
from siftar.testing.mock_immich import CANARY

ASK = {
    **ALL,
    "own_names": "denied",
    "tag_items": "ask",
    "merge_tags": "ask",
    "album_items": "ask",
    "edit_albums": "ask",
}
SUN = "Siftar/Scene/Sun"


def work(e, n=5):
    """The worker, until nothing waits."""
    for _ in range(n):
        if worker.run_one(e.conn, e.cfg, client_factory=e.factory) is None:
            return


def tags_on(e, asset_id):
    got = {t["value"] for t in e.immich._by_id[asset_id]["tags"]}
    return {t for t in got if t.startswith("Siftar/")}


def page(e):
    from test_api import AUTH

    r = e.http.get("/api/ai", headers=AUTH)
    assert r.status_code == 200
    return r.json()["changes"]


def last(e):
    return page(e)[0]


def yes(e, status=200):
    return e.post(f"/changes/{last(e)['id']}", {"yes": True}, status)


def album(e, title, *, adopted=0, members=()):
    client = e.factory(e.cfg, "main")
    aid = client.create_album("Siftar: " + title)
    with tx(e.conn):
        e.conn.execute(
            "INSERT INTO album_ids(instance, value, album_id, created_at) VALUES ('main', ?, ?, ?)",
            (title, aid, utcnow()),
        )
        e.conn.execute(
            "INSERT INTO owned(instance, kind, object_id, adopted, job_id, created_at)"
            " VALUES ('main', 'album', ?, ?, ?, ?)",
            (aid, adopted, e.job, utcnow()),
        )
    client.guard = UNDO  # these writes stand for a job that asked
    for a in members:
        client.add_to_album(aid, a)
    return aid, client


@pytest.fixture
def sky(env):  # noqa: F811
    """Three items with Sky, the first with Sea too. An app that must ask."""
    for a in env.ids[:3]:
        env.tag(a, SKY)
    env.tag(env.ids[0], SEA)
    env.on()
    _, env.key = env.connect(ASK)
    return env


def ask_sun(e, **over):
    args = {"with": ["Scene/Sky"], "without": ["Scene/Sea"], "add": ["Scene/Sun"], **over}
    return e.call(e.key, "change_item_tags", **args)


# -- the whole way -----------------------------------------------------------------


def test_practice_run_then_yes_then_written_then_undone(sky):
    assert ask_sun(sky, reason="So\nit sorts")["status"] == "counting"
    work(sky)
    c = last(sky)
    assert (c["state"], c["items"], c["reason"]) == ("waiting", 2, "So it sorts")
    assert c["body"]["add"] == [SUN] and c["body"]["without"] == [SEA]
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)  # nothing written yet
    waits = sky.http.get("/api/status", headers=_auth()).json()["waiting"]
    assert {"reason": "ai_requests", "requests": 1} in waits
    assert ask_sun(sky)["status"] == "waiting"  # the same one, not a second
    assert len(page(sky)) == 1

    yes(sky)
    work(sky)
    assert last(sky)["state"] == "done"
    assert [SUN in tags_on(sky, a) for a in sky.ids[:4]] == [False, True, True, False]

    job = last(sky)["job"]
    r = sky.http.post(f"/api/jobs/{job}/undo", headers=_auth(), json={"live": True})
    assert r.status_code == 201
    work(sky)
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)
    # Undone means as before, not "keep it off".
    assert marks.of(sky.conn, "main", sky.ids[1]) == (set(), set())


def _auth():
    from test_api import AUTH

    return AUTH


def test_a_no_changes_nothing_and_holds(sky):
    ask_sun(sky)
    work(sky)
    sky.post(f"/changes/{last(sky)['id']}", {"yes": False}, 200)
    assert ask_sun(sky)["status"] == "denied"
    sky.post(f"/changes/{last(sky)['id']}", {"yes": True}, 404)
    work(sky)
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)


def test_allowed_goes_on_alone_but_a_large_change_waits(sky, monkeypatch):
    _, sky.key = sky.connect(ALL_CHANGES)
    ask_sun(sky)
    work(sky)
    assert last(sky)["state"] == "done" and SUN in tags_on(sky, sky.ids[1])
    monkeypatch.setattr(changes, "LARGE_MIN_ASSETS", 1)
    ask_sun(sky, without=[], add=["Scene/Moon"])
    work(sky)
    assert last(sky)["state"] == "waiting" and last(sky)["items"] == 3
    assert last(sky)["large"] is True  # and the page says so


ALL_CHANGES = dict.fromkeys(ASK, "allowed")


def test_denied_is_refused_before_anything_is_looked_at(sky):
    _, sky.key = sky.connect({**ALL, "tag_items": "denied"})
    assert ask_sun(sky)["status"] == "denied"
    assert ask_sun(sky, **{"with": ["No/Such"]})["status"] == "denied"
    assert page(sky) == []


def test_names_cannot_be_found_out_by_trying(sky):
    """An app that may change tags but not see them learns nothing."""
    _, sky.key = sky.connect({"tag_items": "allowed", "edit_albums": "allowed"})
    got = [ask_sun(sky), ask_sun(sky, **{"with": ["No/Such"]})]
    got.append(sky.call(sky.key, "edit_album", to="Anything"))
    assert {g["status"] for g in got} == {"denied"} and len({json.dumps(g) for g in got}) == 1


# -- what a yes is worth -----------------------------------------------------------


def test_the_yes_covers_only_the_items_that_were_counted(sky):
    ask_sun(sky)
    work(sky)
    sky.tag(sky.ids[4], SKY)  # fits now, but was not in the count
    sky.tag(sky.ids[1], SEA)  # was in the count, but fits no more
    yes(sky)
    work(sky)
    assert SUN in tags_on(sky, sky.ids[2])
    assert SUN not in tags_on(sky, sky.ids[4]) and SUN not in tags_on(sky, sky.ids[1])


@pytest.mark.parametrize("how", ["off", "disconnect", "denied", "old"])
def test_a_yes_is_checked_again_when_the_run_starts(sky, how):
    ask_sun(sky)
    work(sky)
    yes(sky)
    cid = sky.http.get("/api/ai", headers=_auth()).json()["connections"][0]["id"]
    if how == "off":
        sky.post("", {"on": False}, 200)
    elif how == "disconnect":
        sky.post(f"/connections/{cid}/disconnect", {}, 200)
    elif how == "denied":
        sky.post(f"/connections/{cid}/permissions", {"permissions": {"tag_items": "denied"}}, 200)
    else:
        old = _dt.datetime.now(_dt.UTC) - changes.YES_FOR - _dt.timedelta(minutes=1)
        with tx(sky.conn):
            sky.conn.execute(
                "UPDATE ai_changes SET decided_at = ?", (old.isoformat(timespec="seconds"),)
            )
    work(sky)
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)
    r = changes.row(sky.conn, 1)
    assert changes.state(sky.conn, r) in (changes.State.STOPPED, changes.State.EXPIRED)
    assert job_row(sky.conn, r["live_job"])["state"] == "failed"  # Continue can't revive it


def test_a_yes_cannot_be_given_once_access_is_gone(sky):
    ask_sun(sky)
    work(sky)
    cid = sky.http.get("/api/ai", headers=_auth()).json()["connections"][0]["id"]
    sky.post(f"/connections/{cid}/permissions", {"permissions": {"tag_items": "denied"}}, 200)
    assert yes(sky, 409) == {"error": "ai_not_allowed"}


def test_the_app_cannot_answer_or_write_through_other_routes(sky):
    ask_sun(sky)
    work(sky)
    c = last(sky)
    bearer = {"authorization": f"Bearer {sky.key}"}
    r = sky.http.post(f"/api/ai/changes/{c['id']}", headers=bearer, json={"yes": True})
    assert r.status_code == 401
    # Nor can the practice run be written past the question.
    r = sky.http.post(f"/api/jobs/{c['job']}/write", headers=_auth(), json={})
    assert r.status_code == 409


def test_pause_everything_stops_it(sky):
    from siftar.db import kv_set

    ask_sun(sky)
    work(sky)
    yes(sky)
    with tx(sky.conn):
        kv_set(sky.conn, PAUSE_KV, "1")
    work(sky)
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)


def test_open_changes_cannot_pile_up(sky):
    for i in range(changes.MAX_OPEN):
        assert ask_sun(sky, add=[f"Scene/New {i}"])["status"] == "counting"
    assert ask_sun(sky, add=["Scene/One more"])["status"] == "denied"
    assert len(page(sky)) == changes.MAX_OPEN


# -- hidden tags and the child-safety check ----------------------------------------


def test_hidden_items_are_never_changed_or_counted(sky):
    sky.by_hand(sky.ids[1], f"{OWN}/Trip")  # only Immich knows about this one
    sky.post("/hidden", {"tag": OWN}, 200)
    ask_sun(sky)
    work(sky)
    assert last(sky)["items"] == 1
    # Hidden after the yes: left alone too.
    sky.by_hand(sky.ids[2], "Other/Private")
    yes(sky)
    sky.post("/hidden", {"tag": "Other"}, 200)
    work(sky)
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)


def test_uncleared_items_are_never_changed(sky):
    with tx(sky.conn):
        safety.hold(sky.conn, "main", sky.ids[1], "ocr")
    ask_sun(sky)
    work(sky)
    assert last(sky)["items"] == 1
    yes(sky)
    with tx(sky.conn):
        safety.hold(sky.conn, "main", sky.ids[2], "ocr")
    work(sky)
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)


def test_one_answer_for_every_name_that_cannot_be_used(sky):
    sky.post("/hidden", {"tag": "Scene/Secret"}, 200)
    got = [
        ask_sun(sky, add=[name])
        for name in (
            "Scene/Secret",
            "Scene/Secret/Below",
            "Scene/Child",
            "Custom/Mine",
            "x",
            "a//b",
        )
    ]
    got += [ask_sun(sky, **{"with": [name]}) for name in ("Scene/Secret", "Scene/Nope", OWN)]
    got.append(sky.call(sky.key, "merge_tags", tags=["Scene/Sky"], into="Scene/Secret"))
    assert {g["status"] for g in got} == {"refused"} and len({json.dumps(g) for g in got}) == 1
    assert page(sky) == []


def test_counts_are_told_only_with_that_permission(sky):
    ask_sun(sky)
    work(sky)
    assert sky.call(sky.key, "list_changes")["changes"][0]["items"] == 2
    _, sky.key = sky.connect({**ASK, "see_counts": "ask"})
    ask_sun(sky)
    work(sky)
    (c,) = sky.call(sky.key, "list_changes")["changes"]  # only its own
    assert c["status"] == "waiting" and "items" not in c


# -- apart from the tag plan and the rules -----------------------------------------


def _written(e, **over):
    ask_sun(e, **over)
    work(e)
    yes(e)
    work(e)
    assert last(e)["state"] == "done"


def _apply(e, asset_id, want, *, live=True, **kw):
    """What a tag job does with one item's plan."""
    from siftar.jobs import JobKind, JobMode, create_job
    from siftar.rails import WriteBudget, WriteLimits
    from siftar.safelog import Report
    from siftar.tagging.writer import TagWriter

    job = create_job(e.conn, JobKind.TAG, JobMode.LIVE, instance="main")
    client = e.factory(e.cfg, "main")
    client.guard = UNDO
    w = TagWriter(
        e.conn,
        client,
        "main",
        job_id=job,
        live=live,
        budget=WriteBudget(WriteLimits()),
        report=Report(JobKind.TAG),
    )
    w.apply(asset_id, want, 1, **kw)
    return w.report


def test_tag_runs_leave_ai_changes_as_they_are(sky):
    a = sky.ids[1]
    _written(sky, remove=["Scene/Sky"])
    assert tags_on(sky, a) == {SUN}
    _apply(sky, a, {SKY})  # the models still want Sky and know nothing of Sun
    assert tags_on(sky, a) == {SUN}
    _apply(sky, a, set())  # they stop wanting Sky, then want it again
    rep = _apply(sky, a, {SKY})
    assert tags_on(sky, a) == {SUN} and rep["tags_left_off_by_ai"] == 1


def test_a_tag_both_put_on_stays_when_the_models_drop_it(sky):
    a = sky.ids[1]
    _written(sky)
    with tx(sky.conn):
        tid = sky.immich.tag_id(SUN)
        record(sky.conn, sky.job, 1, Change("main", a, Action.TAG_ADD, tid))
    _apply(sky, a, {SKY})
    assert SUN in tags_on(sky, a)


@pytest.mark.parametrize("live", [False, True])
def test_the_safety_check_takes_ai_tags_off_too(sky, live):
    a = sky.ids[1]
    _written(sky)
    rep = _apply(sky, a, set(), live=live, safety_skip=True)
    assert rep["tags_removed"] == 2
    assert tags_on(sky, a) == (set() if live else {SKY, SUN})
    if live:
        assert marks.effective(sky.conn, "main", a) == {}


def test_an_ai_change_never_makes_a_trash_rule_match(sky):
    """Neither a tag put on, nor one taken off that had kept an item safe."""
    from siftar.jobs import JobState
    from siftar.rules.job import run_rules_job

    _written(sky, **{"with": ["Scene/Sky", "Scene/Sea"]}, without=[], remove=["Scene/Sea"])
    assert tags_on(sky, sky.ids[0]) == {SKY, SUN}
    raw = sky.cfg.model_dump(mode="json")
    raw["rules"]["allow_trash"] = True
    cfg = type(sky.cfg).model_validate(raw)
    cfg.rules.file.write_text(
        '[[rules]]\ntitle = "a"\nwhen = {any = ["Scene/Sun"]}\nthen = {trash = true}\n'
        '[[rules]]\ntitle = "b"\nwhen = {all = ["Scene/Sky"], none = ["Scene/Sea"]}\n'
        "then = {trash = true}\n"
    )
    client = sky.factory(cfg, "main")
    _, res = run_rules_job(sky.conn, cfg, "main", client)
    assert res.state is JobState.DONE
    # Rule b matches the two items that never had Sea, and not the first one.
    assert res.report["to_trash"] == 2
    run_rules_job(sky.conn, cfg, "main", client, live=True, confirm_trash=True, confirm_large=True)
    assert not client.asset(sky.ids[0]).isTrashed


def test_counts_follow_ai_changes(sky):
    from test_ai import _ready

    _written(sky, remove=["Scene/Sky"])
    assert _ready(sky, sky.key) == {SKY: 1, SEA: 1, SUN: 2}


def test_your_own_tags_are_never_claimed_or_taken_off(sky):
    a = sky.ids[1]
    sky.by_hand(a, SUN)  # put on by hand
    _written(sky)
    assert last(sky)["items"] == 1
    assert marks.of(sky.conn, "main", a) == (set(), set())
    _written(sky, add=[], remove=["Scene/Sun"])
    assert SUN in tags_on(sky, a) and SUN not in tags_on(sky, sky.ids[2])


def test_the_limit_of_tags_per_item_holds(sky):
    raw = sky.cfg.model_dump(mode="json")
    raw["rails"]["max_tags_per_asset"] = 1
    sky.cfg = type(sky.cfg).model_validate(raw)
    ask_sun(sky)
    work(sky)
    assert last(sky)["state"] == "nothing"


# -- merges --------------------------------------------------------------------------


def test_merging_saves_the_merge_and_queues_a_dry_run_only(sky):
    got = sky.call(sky.key, "merge_tags", tags=["Scene/Sky"], into="Scene/Heaven")
    assert got["status"] == "waiting" and layer.load(sky.conn).merges == {}
    yes(sky)
    assert layer.load(sky.conn).merges == {"Scene/Sky": "Scene/Heaven"}
    job = job_row(sky.conn, last(sky)["job"])
    assert (job["kind"], job["mode"]) == ("tag", "dry_run")
    work(sky)
    assert SKY in tags_on(sky, sky.ids[0])
    sky.post(f"/changes/{last(sky)['id']}/undo", {}, 200)
    assert layer.load(sky.conn).merges == {} and last(sky)["state"] == "undone"


@pytest.mark.parametrize("how", ["direct", "into", "merged before", "other pair"])
def test_a_merge_of_tags_marked_not_the_same_always_waits(sky, how):
    pair = {"other pair": ("Scene/Sky", "Scene/Fog")}.get(how, ("Scene/Sky", "Scene/Sun"))
    with tx(sky.conn):
        sky.conn.execute("INSERT INTO tag_map_apart VALUES (?, ?, ?)", (*pair, utcnow()))
    sky.tag(sky.ids[0], SUN)
    into = "Scene/Heaven"
    if how == "merged before":  # Sun is part of Star now
        base = layer.version(layer.load(sky.conn))
        change = {"op": "merge", "tags": ["Scene/Sun"], "into": "Scene/Star"}
        layer.save(sky.conn, sky.cfg, {"base": base, "changes": [change]})
        into = "Scene/Star"
    tags = ["Scene/Sky", "Scene/Sun"] if how in ("direct", "other pair") else ["Scene/Sky"]
    if how == "into":
        into = "Scene/Sun"
    before = layer.load(sky.conn).merges
    _, sky.key = sky.connect(ALL_CHANGES)
    got = sky.call(sky.key, "merge_tags", tags=tags, into=into)
    if how == "other pair":
        assert last(sky)["state"] == "done" and not last(sky)["apart"]
        return
    assert got["status"] == "waiting" and last(sky)["apart"]
    assert layer.load(sky.conn).merges == before
    yes(sky)
    assert last(sky)["state"] == "done" and layer.load(sky.conn).merges != before


def test_a_merge_undone_on_the_tag_map_shows_as_undone(sky):
    sky.call(sky.key, "merge_tags", tags=["Scene/Sky"], into="Scene/Heaven")
    yes(sky)
    assert last(sky)["can_undo"]
    save = layer.saves(sky.conn)[0]["id"]
    layer.undo(sky.conn, save)
    assert last(sky)["state"] == "undone" and not last(sky)["can_undo"]


def test_a_merge_is_not_offered_for_undo_once_the_mapping_changed_again(sky):
    sky.call(sky.key, "merge_tags", tags=["Scene/Sky"], into="Scene/Heaven")
    yes(sky)
    base = layer.version(layer.load(sky.conn))
    more = {"op": "merge", "tags": ["Scene/Sun"], "into": "Scene/Star"}
    layer.save(sky.conn, sky.cfg, {"base": base, "changes": [more]})
    assert last(sky)["state"] == "done" and not last(sky)["can_undo"]


def test_an_app_cannot_make_a_name_with_an_age_under_18(sky):
    no = sky.call(sky.key, "merge_tags", tags=["Scene/Sky"], into="Scene/No Such/Tag")
    refused = [
        sky.call(sky.key, "merge_tags", tags=["Scene/Sky"], into="Scene/15 years old"),
        sky.call(sky.key, "edit_album", to="15 years old"),
        sky.call(
            sky.key, "change_item_tags", **{"with": ["Scene/Sky"]}, add=["Scene/15 years old"]
        ),
    ]
    assert no["status"] == "waiting" and all(r["status"] == "refused" for r in refused)
    assert last(sky)["body"]["into"].endswith("No Such/Tag")


def test_a_name_hidden_after_asking_is_not_merged(sky):
    sky.call(sky.key, "merge_tags", tags=["Scene/Sky"], into="Scene/Heaven")
    sky.post("/hidden", {"tag": "Scene/Heaven"}, 200)
    assert yes(sky, 409) == {"error": "name_not_available"}
    assert layer.load(sky.conn).merges == {}


# -- albums --------------------------------------------------------------------------


def _members(client, aid):
    return set(client.album_members(aid))


def test_items_go_in_and_out_of_an_album_and_yours_stay(sky):
    mine = sky.ids[1]
    aid, client = album(sky, "Days", members=[mine])
    args = {"with": ["Scene/Sky"], "album": "Siftar: Days"}
    sky.call(sky.key, "change_album_items", **args, do="add")
    work(sky)
    assert last(sky)["items"] == 2
    yes(sky)
    work(sky)
    assert _members(client, aid) == set(sky.ids[:3])
    sky.call(sky.key, "change_album_items", **args, do="remove")
    work(sky)
    yes(sky)
    work(sky)
    assert _members(client, aid) == {mine}
    job = last(sky)["job"]
    sky.http.post(f"/api/jobs/{job}/undo", headers=_auth(), json={"live": True})
    work(sky)
    assert _members(client, aid) == set(sky.ids[:3])


def test_albums_are_made_and_renamed_and_renames_undone(sky):
    sky.call(sky.key, "edit_album", to="Trips")
    work(sky)
    yes(sky)
    work(sky)
    client = sky.factory(sky.cfg, "main")
    assert len(client.album_ids_named("Siftar: Trips")) == 1
    sky.call(sky.key, "edit_album", album="Trips", to="Journeys")
    work(sky)
    yes(sky)
    work(sky)
    assert client.album_ids_named("Siftar: Trips") == []
    assert sky.call(sky.key, "list_albums")["albums"] == ["Journeys"]
    job = last(sky)["job"]
    sky.http.post(f"/api/jobs/{job}/undo", headers=_auth(), json={"live": True})
    work(sky)
    assert len(client.album_ids_named("Siftar: Trips")) == 1


def test_albums_of_rules_and_adopted_ones_keep_their_names(sky):
    album(sky, "Days")
    album(sky, "Mine", adopted=1)
    sky.cfg.rules.file.write_text(
        '[[rules]]\ntitle = "m"\nwhen = {any = ["Scene/Sky"]}\nthen = {album = "Days"}\n'
    )
    assert sky.call(sky.key, "edit_album", album="Days", to="New")["status"] == "refused"
    assert sky.call(sky.key, "edit_album", to="Days")["status"] == "refused"
    sky.call(sky.key, "edit_album", album="Mine", to="New")
    work(sky)
    assert last(sky)["state"] == "nothing"


# -- privacy ---------------------------------------------------------------------------


def test_no_item_ids_to_the_app_and_no_names_in_logs(sky, logbuf):
    album(sky, "Secretalbum")
    out = [
        ask_sun(sky, add=["Scene/Secretnew"], reason="Secretreason"),
        sky.call(
            sky.key, "change_album_items", **{"with": ["Scene/Sky"]}, album="Secretalbum", do="add"
        ),
    ]
    work(sky)
    yes(sky)
    work(sky)
    out.append(sky.call(sky.key, "list_changes"))
    text = json.dumps(out)
    assert CANARY not in text and not any(a in text for a in sky.ids)
    stored = json.dumps(
        [
            [tuple(r) for r in sky.conn.execute(f"SELECT {c} FROM {t}")]  # noqa: S608
            for t, c in (("audit", "action"), ("jobs", "params || counters"), ("ai_log", "tool"))
        ]
    )
    for w in ("Secret", "Sky", CANARY, PW):
        assert w not in stored and w not in logbuf.getvalue()


def test_every_state_and_count_has_words_on_the_page():
    from siftar.api.app import WEB_DIR

    ai, app = (WEB_DIR / "ai.js").read_text(), (WEB_DIR / "app.js").read_text()
    states = ai[ai.index("const STATES = {") :]
    assert all(f"{s.value}: [" in states for s in changes.State)
    src = (WEB_DIR.parent / "ai" / "changes.py").read_text()
    import re

    for k in re.findall(r'count\(\s*"([a-z_]+)"', src):
        assert f"{k}: " in app, k


# -- what the first review found ---------------------------------------------------


def _trash_rules(e, text):
    raw = e.cfg.model_dump(mode="json")
    raw["rules"]["allow_trash"] = True
    cfg = type(e.cfg).model_validate(raw)
    cfg.rules.file.write_text(text)
    return cfg, e.factory(cfg, "main")


def test_a_tag_an_app_took_off_keeps_the_item_out_of_the_trash(sky):
    """In the dry run's count and in the real run."""
    from siftar.rules.job import run_rules_job

    _written(sky, add=[], remove=["Scene/Sky"])  # items 1 and 2, not item 0
    cfg, client = _trash_rules(
        sky, '[[rules]]\ntitle = "a"\nwhen = {any = ["Scene/Sky"]}\nthen = {trash = true}\n'
    )
    _, res = run_rules_job(sky.conn, cfg, "main", client)
    assert res.report["to_trash"] == 1
    run_rules_job(sky.conn, cfg, "main", client, live=True, confirm_trash=True, confirm_large=True)
    assert [bool(client.asset(a).isTrashed) for a in sky.ids[:3]] == [True, False, False]


def test_two_trash_rules_cannot_each_match_half(sky):
    """The models' tags match one rule, the AI app's another: no trash."""
    from siftar.rules.job import run_rules_job

    _written(sky, remove=["Scene/Sky"])  # Sky off, Sun on
    cfg, client = _trash_rules(
        sky,
        '[[rules]]\ntitle = "a"\nwhen = {any = ["Scene/Sky"], none = ["Scene/Sea"]}\n'
        'then = {trash = true}\n[[rules]]\ntitle = "b"\nwhen = {any = ["Scene/Sun"]}\n'
        "then = {trash = true}\n",
    )
    _, res = run_rules_job(sky.conn, cfg, "main", client)
    assert res.report["to_trash"] == 0


def test_a_cleared_item_gets_the_models_tag_back(sky):
    a = sky.ids[1]
    _written(sky)
    _apply(sky, a, set(), safety_skip=True)
    assert tags_on(sky, a) == set()
    assert marks.of(sky.conn, "main", a) == (set(), set())  # no mark, not "keep off"
    _apply(sky, a, {SKY, SUN})
    assert tags_on(sky, a) == {SKY, SUN}
    assert len(marks.effective(sky.conn, "main", a)[a]) == 2


def test_what_an_app_took_off_stays_off_after_a_safety_stop(sky):
    a = sky.ids[1]
    _written(sky, add=[], remove=["Scene/Sky"])
    _apply(sky, a, set(), safety_skip=True)
    _apply(sky, a, {SKY})
    assert tags_on(sky, a) == set()


@pytest.mark.parametrize("which", ["Scene/Sun", "Scene/Sky", "Scene/Sea"])
def test_a_name_hidden_after_the_request_stops_the_change(sky, which):
    ask_sun(sky)
    work(sky)
    sky.post("/hidden", {"tag": which, "scope": "name"}, 200)
    assert yes(sky, 409) == {"error": "name_not_available"}
    work(sky)
    assert all(SUN not in tags_on(sky, a) for a in sky.ids)


def test_a_name_hidden_before_the_count_stops_it(sky):
    ask_sun(sky)
    sky.post("/hidden", {"tag": "Scene/Sun", "scope": "name"}, 200)
    work(sky)
    assert last(sky)["state"] == "stopped"


@pytest.mark.parametrize("batches", [0, 1])
def test_a_name_hidden_after_the_yes_stops_the_run(sky, monkeypatch, batches):
    """Before the run starts, or between two of its batches."""
    raw = sky.cfg.model_dump(mode="json")
    raw["siftar"]["batch_size"] = 1
    sky.cfg = type(sky.cfg).model_validate(raw)
    ask_sun(sky)
    work(sky)
    yes(sky)

    def hide():
        sky.post("/hidden", {"tag": "Scene/Sun", "scope": "name"}, 200)

    if not batches:
        hide()
    else:
        real = changes._Run.item

        def item(self, asset_id, batch):
            real(self, asset_id, batch)
            if self.live:
                hide()

        monkeypatch.setattr(changes._Run, "item", item)
    work(sky)
    assert sum(SUN in tags_on(sky, a) for a in sky.ids) == batches
    assert last(sky)["state"] == "stopped"


def test_an_album_hidden_after_the_request_stops_the_change(sky):
    aid, client = album(sky, "Sunny days")
    sky.call(sky.key, "change_album_items", **{"with": ["Scene/Sky"]}, album="Sunny days", do="add")
    work(sky)
    yes(sky)
    sky.post("/hidden", {"tag": "Other/Sunny", "scope": "name"}, 200)
    work(sky)
    assert _members(client, aid) == set() and last(sky)["state"] == "stopped"


def _put_in(e, title, **kw):
    aid, client = album(e, title, **kw)
    e.call(e.key, "change_album_items", **{"with": ["Scene/Sky"]}, album=title, do="add")
    work(e)
    yes(e)
    work(e)
    return aid, client


def test_the_safety_check_takes_items_out_of_an_apps_album(sky):
    mine, stopped = sky.ids[0], sky.ids[1]
    aid, client = _put_in(sky, "Days", members=[mine])
    rep = _apply(sky, stopped, set(), live=False, safety_skip=True)
    assert rep["album_removes"] == 1 and stopped in _members(client, aid)
    for a in (mine, stopped):
        _apply(sky, a, set(), safety_skip=True)
    # The one the operator put there stays, and so does the one not stopped.
    assert _members(client, aid) == {mine, sky.ids[2]}
    assert marks.albums_of(sky.conn, "main", stopped) == set()


@pytest.mark.parametrize("held", [False, True])
def test_undoing_that_puts_it_back_unless_it_is_held(sky, held):
    a = sky.ids[1]
    aid, client = _put_in(sky, "Days")
    _apply(sky, a, set(), safety_skip=True)
    job = sky.conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0]
    with tx(sky.conn):
        sky.conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job,))
        if held:
            safety.hold(sky.conn, "main", a, "ocr")
    r = sky.http.post(f"/api/jobs/{job}/undo", headers=_auth(), json={"live": True})
    assert r.status_code == 201
    work(sky)
    assert (a in _members(client, aid)) is not held
    assert marks.albums_of(sky.conn, "main", a) == (set() if held else {aid})


def test_undoing_a_removal_does_not_make_a_rules_item_the_apps(sky):
    a = sky.ids[1]
    aid, client = album(sky, "Days", members=[a])
    with tx(sky.conn):
        record(sky.conn, sky.job, 1, Change("main", a, Action.ALBUM_ADD, aid))
    args = {"with": ["Scene/Sky"], "album": "Days", "do": "remove"}
    sky.call(sky.key, "change_album_items", **args)
    work(sky)
    yes(sky)
    work(sky)
    assert _members(client, aid) == set()
    job = last(sky)["job"]
    sky.http.post(f"/api/jobs/{job}/undo", headers=_auth(), json={"live": True})
    work(sky)
    assert _members(client, aid) == {a} and marks.albums_of(sky.conn, "main", a) == set()


def test_a_merge_keeps_an_apps_items_the_apps_and_yours_yours(sky):
    from siftar.rules.job import run_rules_job

    mine, theirs = sky.ids[0], sky.ids[1]
    _put_in(sky, "Old", members=[mine])
    new, client = album(sky, "New")
    sky.cfg.rules.file.write_text('[[albums]]\nmerge = ["Old"]\ninto = "New"\nallow = true\n')
    _, res = run_rules_job(sky.conn, sky.cfg, "main", client)
    assert res.report["merge_user_items"] == 1
    run_rules_job(sky.conn, sky.cfg, "main", client, live=True, confirm_large=True)
    assert _members(client, new) == set(sky.ids[:3])
    for a in (mine, theirs):
        _apply(sky, a, set(), safety_skip=True)
    assert _members(client, new) == {mine, sky.ids[2]}
    # Nor can an app take out what you put in the album before the merge.
    assert marks.album_items(sky.conn, "main", new) == {sky.ids[2]}


# -- several at once ---------------------------------------------------------------


def test_several_changes_get_one_answer_and_only_those_shown(sky):
    for name in ("Scene/One", "Scene/Two", "Scene/Three"):
        ask_sun(sky, add=[name])
    work(sky)
    ids = {c["body"]["add"][0]: c["id"] for c in page(sky)}
    sky.post("/hidden", {"tag": "Scene/Two"}, 200)  # this one can't be approved any more
    two = [ids["Siftar/Scene/One"], ids["Siftar/Scene/Two"], ids["Siftar/Scene/One"]]
    r = sky.post("/changes", {"ids": two, "yes": True}, 200)
    assert (r["done"], r["left"]) == (1, 1)
    work(sky)
    states = {c["body"]["add"][0]: c["state"] for c in page(sky)}
    assert states == {
        "Siftar/Scene/One": "done",
        "Siftar/Scene/Two": "waiting",
        "Siftar/Scene/Three": "waiting",
    }
    r = sky.post("/changes", {"ids": list(ids.values()), "yes": False}, 200)
    assert (r["done"], r["left"]) == (2, 1)
    sky.post("/changes", {"ids": [], "yes": True}, 422)


def test_several_requests_get_one_answer(sky):
    _, key = sky.connect(dict.fromkeys(ALL, "ask"))
    for tool in ("list_tags", "list_albums"):
        assert sky.call(key, tool)["status"] != "ok"
    ids = [r["id"] for r in sky.http.get("/api/ai", headers=_auth()).json()["requests"]]
    assert len(ids) == 2
    sky.post("/requests", {"ids": ids, "answer": "always"}, 401)  # needs the password
    assert sky.post("/requests", {"ids": ids, "answer": "once"}, 200)["done"] == 2
    assert sky.call(key, "list_tags")["status"] == "ok"


def test_many_tags_are_hidden_at_once_or_none(sky):
    r = sky.post("/hidden", {"tags": ["Scene/Sky", "Private", "scene/sky"]}, 200)
    assert len(r["hidden"]) == 2
    sky.post("/hidden", {"tags": ["Other", " / "]}, 409)  # one is no tag: none is hidden
    sky.post("/hidden", {"tags": ["New", "Private"], "scope": "name"}, 401)
    for bad in ({}, {"tag": "a", "tags": ["b"]}, {"tags": []}):
        sky.post("/hidden", bad, 422)
    r = sky.http.get("/api/ai", headers=_auth()).json()
    ids = [x["id"] for x in r["hidden"]]
    assert len(ids) == 2
    sky.post("/hidden/show", {"ids": ids}, 401)
    sky.post("/hidden/show", {"ids": [*ids, 999], "password": PW}, 404)
    assert sky.post("/hidden/show", {"ids": ids, "password": PW}, 200)["hidden"] == []


def test_all_permissions_at_once_need_the_password_only_for_more(sky):
    c = sky.http.get("/api/ai", headers=_auth()).json()["connections"][0]
    path = f"/connections/{c['id']}/permissions"
    all_ = dict.fromkeys(c["permissions"], "allowed")
    sky.post(path, {"permissions": all_}, 401)
    sky.post(path, {"permissions": all_, "password": PW}, 200)
    r = sky.post(path, {"permissions": dict.fromkeys(all_, "denied")}, 200)
    assert set(r["connections"][0]["permissions"].values()) == {"denied"}


# -- albums other people can see ----------------------------------------------------


def _fill(e, title="Days"):
    args = {"with": ["Scene/Sky"], "album": title, "do": "add"}
    return e.call(e.key, "change_album_items", **args)


@pytest.mark.parametrize(
    ("how", "people", "link"),
    [
        ({}, False, False),
        ({"people": True}, True, False),
        ({"link": True}, False, True),
        ({"people": True, "link": True}, True, True),
        ({"says": {"shared": None}}, True, True),
        ({"says": {"hasSharedLink": "?"}}, True, True),
    ],
)
@pytest.mark.parametrize("version", [(2, 7, 5), (4, 0, 0)])
def test_filling_a_shared_album_always_waits_and_says_so(sky, how, people, link, version):
    sky.immich.version = version
    aid, client = album(sky, "Days")
    sky.immich.albums[aid].update(how)
    _, sky.key = sky.connect(ALL_CHANGES)
    _fill(sky)
    work(sky)
    c = last(sky)
    assert (c["shared_people"], c["shared_link"]) == (people, link)
    assert c["state"] == ("waiting" if people or link else "done")
    assert bool(_members(client, aid)) is not (people or link)
    if people or link:
        yes(sky)
        work(sky)
        assert last(sky)["state"] == "done" and len(_members(client, aid)) == 3


@pytest.mark.parametrize("batches", [0, 1])
@pytest.mark.parametrize(("before", "after"), [({}, "people"), ({"people": True}, "link")])
def test_an_album_shared_more_widely_after_the_yes_stops_it(
    sky, monkeypatch, batches, before, after
):
    raw = sky.cfg.model_dump(mode="json")
    raw["siftar"]["batch_size"] = 1
    sky.cfg = type(sky.cfg).model_validate(raw)
    aid, client = album(sky, "Days")
    sky.immich.albums[aid].update(before)
    _fill(sky)
    work(sky)
    yes(sky)
    if not batches:
        sky.immich.albums[aid][after] = True
    else:
        real = changes._Run.item

        def item(self, asset_id, batch):
            real(self, asset_id, batch)
            sky.immich.albums[aid][after] = True

        monkeypatch.setattr(changes._Run, "item", item)
    work(sky)
    assert len(_members(client, aid)) == batches and last(sky)["state"] == "stopped"


def test_taking_items_out_of_a_shared_album_shows_nobody_anything(sky):
    aid, client = _put_in(sky, "Days")
    sky.immich.albums[aid]["people"] = True
    _, sky.key = sky.connect(ALL_CHANGES)
    args = {"with": ["Scene/Sky"], "album": "Days", "do": "remove"}
    sky.call(sky.key, "change_album_items", **args)
    work(sky)
    assert last(sky)["state"] == "done" and _members(client, aid) == set()
