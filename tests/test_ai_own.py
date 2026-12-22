"""An AI app and the operator's own tags and albums: who gets the names, for how
long, and changes that use them."""

from __future__ import annotations

import json

import pytest
from test_ai import ALL, PW, SKY, env  # noqa: F401 - env is a fixture
from test_ai_changes import SUN, _apply, _auth, last, page, sky, work, yes  # noqa: F401

from siftar.ai import changes, marks, own
from siftar.db import tx, utcnow
from siftar.jobs import JobKind, JobMode, create_job
from siftar.tagging import safety
from siftar.testing.mock_immich import CANARY

TRIPS, FOOD = "Trips/Rome", "Food"


def tags(e, a):
    return {t for t in e.immich.tag_values(a) if not t.startswith(CANARY)}


def my_album(e, title, members=(), *, owner=None):
    aid = e.immich.user_album(list(members), owner=owner)
    e.immich.albums[aid]["albumName"] = title
    return aid


def members(e, aid):
    return e.immich.albums[aid]["assets"]


@pytest.fixture
def mine(sky):  # noqa: F811
    """Items 0-2 have Sky; 1, 2 and 5 have the operator's own tag Trips/Rome."""
    for i in (1, 2, 5):
        sky.by_hand(sky.ids[i], TRIPS)
    sky.immich._upsert([FOOD])
    sky.days = my_album(sky, "My days", [sky.ids[5]])
    _, sky.key = sky.connect(ALL)
    names(sky)
    return sky


def names(e, kind="tags"):
    got = e.call(e.key, "list_own_names", kind=kind)
    if got["status"] == "reading":
        e.count()
        got = e.call(e.key, "list_own_names", kind=kind)
    return got


def change(e, **over):
    args = {"with": [TRIPS], "add": ["Scene/Sun"], **over}
    return e.call(e.key, "change_item_tags", **args)


def undo_last(e):
    job = last(e)["job"]
    r = e.http.post(f"/api/jobs/{job}/undo", headers=_auth(), json={"live": True})
    assert r.status_code == 201
    work(e)


def rows(e):
    return e.conn.execute("SELECT COUNT(*) FROM ai_own").fetchone()[0]


# -- the names ---------------------------------------------------------------------


def test_names_are_read_only_for_an_app_that_may_see_them(sky):  # noqa: F811
    sky.by_hand(sky.ids[1], TRIPS)
    assert sky.call(sky.key, "list_own_names", kind="tags")["status"] == "denied"
    sky.count()
    assert rows(sky) == 0
    _, sky.key = sky.connect({**ALL, "own_names": "ask"})
    got = sky.call(sky.key, "list_own_names", kind="tags")
    assert got["status"] == "waiting_for_owner"
    sky.count()
    assert rows(sky) == 0  # not before the yes
    rid = sky.http.get("/api/ai", headers=_auth()).json()["requests"][0]["id"]
    sky.post(f"/requests/{rid}", {"answer": "once"}, 200)
    assert TRIPS in names(sky)["tags"] and SKY not in names(sky)["tags"]


def test_others_albums_siftars_and_doubles_are_left_out(mine):
    my_album(mine, "Theirs", owner="7a6a0000-0000-4000-8000-0000000000ff")
    my_album(mine, "Twice")
    my_album(mine, "twice")
    with tx(mine.conn):
        mine.conn.execute("DELETE FROM ai_own")
    got = names(mine, "albums")["albums"]
    assert "My days" in got and not {"Theirs", "Twice", "twice"} & set(got)


def test_hidden_and_minor_names_are_never_given(mine):
    mine.by_hand(mine.ids[3], "Family/Kids")
    mine.by_hand(mine.ids[3], "Family/15 years old")
    my_album(mine, "15 years old")
    my_album(mine, "Rome 2020")
    with tx(mine.conn):
        mine.conn.execute("DELETE FROM ai_own")
    assert TRIPS in names(mine)["tags"] and "Family/Kids" not in names(mine)["tags"]
    assert not any("15" in n for n in names(mine)["tags"] + names(mine, "albums")["albums"])
    mine.post("/hidden", {"tag": TRIPS}, 200)
    assert TRIPS not in names(mine)["tags"]  # at once, from the kept names too
    assert "Rome 2020" not in names(mine, "albums")["albums"]
    assert change(mine)["status"] == "refused"
    assert change(mine) == change(mine, **{"with": ["No/Such"]})


@pytest.mark.parametrize("how", ["denied", "off", "disconnect", "old"])
def test_names_are_deleted_not_just_ignored(mine, how):
    assert rows(mine) > 0
    conns = mine.http.get("/api/ai", headers=_auth()).json()["connections"]
    cid = conns[-1]["id"]
    if how == "denied":
        mine.post(f"/connections/{cid}/permissions", {"permissions": {"own_names": "denied"}}, 200)
    elif how == "off":
        mine.post("", {"on": False}, 200)
    elif how == "disconnect":
        mine.post(f"/connections/{cid}/disconnect", {}, 200)
    else:
        with tx(mine.conn):
            mine.conn.execute("UPDATE ai_own SET at = '2020-01-01T00:00:00+00:00'")
        assert own.stored(mine.conn, mine.cfg, "main") is None
        mine.count()
    assert rows(mine) == 0


def test_it_is_never_part_of_all(mine):
    _, key = mine.connect(dict.fromkeys(ALL, "ask"))
    for tool, args in (("list_own_names", {"kind": "tags"}), ("list_tags", {})):
        assert mine.call(key, tool, **args)["status"] == "waiting_for_owner"
    ids = [r["id"] for r in mine.http.get("/api/ai", headers=_auth()).json()["requests"]]
    for answer in ("once", "always"):
        r = mine.post("/requests", {"ids": ids, "answer": answer, "password": PW}, 200)
        assert [x["permission"] for x in r["requests"]] == ["own_names"]
    conn = mine.http.get("/api/ai", headers=_auth()).json()["connections"][-1]
    assert conn["permissions"]["own_names"] == "ask"
    path = f"/connections/{conn['id']}/permissions"
    mine.post(path, {"permissions": {"own_names": "allowed"}}, 401)  # needs the password


# -- changes -----------------------------------------------------------------------


def test_own_tags_pick_items_and_always_wait(mine):
    assert change(mine)["status"] == "counting"
    work(mine)
    c = last(mine)  # everything is Allowed, and it still waits
    assert (c["state"], c["items"], c["own"]) == ("waiting", 3, True)
    assert not any(k.startswith("own_") for k in c["body"])
    yes(mine)
    work(mine)
    assert [SUN in tags(mine, a) for a in mine.ids[:6]] == [False, True, True, False, False, True]
    # Without one of the operator's own names, Allowed goes on alone.
    change(mine, **{"with": ["Scene/Sky"]}, add=["Scene/Moon"])
    work(mine)
    assert last(mine)["state"] == "done" and last(mine)["own"] is False


def test_own_and_siftars_tags_together(mine):
    change(mine, **{"with": [TRIPS, "Scene/Sky"]})
    work(mine)
    assert last(mine)["items"] == 2
    change(mine, **{"with": ["Scene/Sky"]}, without=[TRIPS])
    work(mine)
    assert last(mine)["items"] == 1


def test_a_tag_below_the_one_asked_for_does_not_count(mine):
    mine.by_hand(mine.ids[4], "Trips")
    with tx(mine.conn):
        mine.conn.execute("DELETE FROM ai_own")
    names(mine)
    change(mine, **{"with": ["Trips"]})
    work(mine)
    assert last(mine)["items"] == 1
    # Counted exactly: one that fits only later isn't reached.
    mine.by_hand(mine.ids[1], "Trips")
    yes(mine)
    work(mine)
    assert SUN in tags(mine, mine.ids[4]) and SUN not in tags(mine, mine.ids[1])


def test_undo_puts_own_tags_back_exactly(mine):
    before = [mine.immich.tag_values(a) for a in mine.ids]
    mine.by_hand(mine.ids[2], FOOD)
    before[2] = mine.immich.tag_values(mine.ids[2])
    change(mine, add=[FOOD], remove=[TRIPS])
    work(mine)
    yes(mine)
    work(mine)
    assert all(tags(mine, mine.ids[i]) >= {FOOD} for i in (1, 2, 5))
    assert not any(TRIPS in tags(mine, a) for a in mine.ids)
    with tx(mine.conn):  # their own tag comes back even on an item held since
        safety.hold(mine.conn, "main", mine.ids[5], "ocr")
    undo_last(mine)
    assert [mine.immich.tag_values(a) for a in mine.ids] == before


@pytest.mark.parametrize("quiet", [False, True])
def test_undo_carries_on_when_an_own_tag_is_gone(mine, monkeypatch, quiet):
    change(mine, add=[FOOD], remove=[TRIPS])
    work(mine)
    yes(mine)
    work(mine)
    im = mine.immich
    gone = next(i for i, t in im.tags.items() if t["value"] == TRIPS)
    del im.tags[gone]
    if quiet:  # Immich leaves out a tag it doesn't know, and says all is well
        real = im._tag_assets
        monkeypatch.setattr(
            im,
            "_tag_assets",
            lambda b: real(b | {"tagIds": [t for t in b["tagIds"] if t in im.tags]}),
        )
    undo_last(mine)
    assert not any({FOOD, TRIPS} & tags(mine, a) for a in mine.ids)
    r = mine.conn.execute("SELECT state, counters FROM jobs ORDER BY id DESC").fetchone()
    got = json.loads(r["counters"])
    assert r["state"] == "done" and got["own_tags_gone"] == 3 and got["tags_removed"] == 3
    assert "tags_added" not in got and not any(k.startswith("http") for k in got)


def test_undo_carries_on_when_an_own_album_is_gone(mine):
    names(mine, "albums")
    args = {"with": [TRIPS], "album": "My days", "do": "remove"}
    mine.call(mine.key, "change_album_items", **args)
    work(mine)
    yes(mine)
    work(mine)
    del mine.immich.albums[mine.days]
    undo_last(mine)
    r = mine.conn.execute("SELECT state, counters FROM jobs ORDER BY id DESC").fetchone()
    assert r["state"] == "done" and json.loads(r["counters"])["own_albums_gone"] == 1


@pytest.mark.parametrize("batches", [0, 1])
def test_an_own_album_shared_after_the_yes_stops_it(mine, monkeypatch, batches):
    raw = mine.cfg.model_dump(mode="json")
    raw["siftar"]["batch_size"] = 1
    mine.cfg = type(mine.cfg).model_validate(raw)
    names(mine, "albums")
    mine.call(mine.key, "change_album_items", **{"with": [TRIPS]}, album="My days", do="add")
    work(mine)
    c = last(mine)
    assert (c["state"], c["shared_people"], c["shared_link"]) == ("waiting", False, False)
    yes(mine)
    if not batches:
        mine.immich.albums[mine.days]["people"] = True
    else:
        real = changes._Run.item

        def item(self, asset_id, batch):
            real(self, asset_id, batch)
            if len(members(mine, mine.days)) == 2:
                mine.immich.albums[mine.days]["people"] = True

        monkeypatch.setattr(changes._Run, "item", item)
    work(mine)
    assert len(members(mine, mine.days)) == 1 + batches and last(mine)["state"] == "stopped"


def test_a_shared_own_album_says_so_and_can_be_filled(mine):
    mine.immich.albums[mine.days]["link"] = True
    names(mine, "albums")
    mine.call(mine.key, "change_album_items", **{"with": [TRIPS]}, album="My days", do="add")
    work(mine)
    c = last(mine)
    assert (c["state"], c["shared_people"], c["shared_link"]) == ("waiting", False, True)
    yes(mine)
    work(mine)
    assert len(members(mine, mine.days)) == 3 and last(mine)["state"] == "done"


def test_a_name_that_is_both_means_the_operators_own(mine):
    """Scene/Sky as their own tag: Siftar's then needs its parent in front."""
    mine.by_hand(mine.ids[4], "Scene/Sky")
    with tx(mine.conn):
        mine.conn.execute("DELETE FROM ai_own")
    names(mine)
    change(mine, **{"with": ["Scene/Sky"]})
    work(mine)
    assert last(mine)["items"] == 1 and last(mine)["own"]  # item 4 only
    change(mine, **{"with": [SKY]})
    work(mine)
    assert last(mine)["items"] == 3 and not last(mine)["own"]  # items 0-2


def test_items_are_checked_again_right_before_the_write(mine):
    change(mine)
    work(mine)
    yes(mine)
    a = mine.immich._by_id[mine.ids[1]]
    a["tags"] = [t for t in a["tags"] if t["value"] != TRIPS]  # taken off by hand
    work(mine)
    assert SUN not in tags(mine, mine.ids[1]) and SUN in tags(mine, mine.ids[2])


@pytest.mark.parametrize("how", ["renamed", "denied", "hidden", "album"])
def test_a_change_stops_if_what_it_names_changed(mine, how):
    args = {"with": [TRIPS], "album": "My days", "do": "add"}
    assert mine.call(mine.key, "change_album_items", **args)["status"] == "counting"
    work(mine)
    yes(mine)
    if how == "renamed":
        mine.immich.tags[mine.immich.tag_id(TRIPS)]["value"] = "Trips/Other"
    elif how == "album":
        mine.immich.albums[mine.days]["albumName"] = "Other"
    elif how == "hidden":
        mine.post("/hidden", {"tag": "Trips"}, 200)
    else:
        cid = mine.http.get("/api/ai", headers=_auth()).json()["connections"][-1]["id"]
        mine.post(f"/connections/{cid}/permissions", {"permissions": {"own_names": "denied"}}, 200)
    work(mine)
    assert members(mine, mine.days) == {mine.ids[5]} and last(mine)["state"] == "stopped"


def test_own_albums_filled_emptied_renamed_and_undone(mine):
    names(mine, "albums")
    args = {"with": [TRIPS], "album": "My days"}
    mine.call(mine.key, "change_album_items", **args, do="add")
    work(mine)
    assert last(mine)["items"] == 2
    yes(mine)
    work(mine)
    all_ = {mine.ids[i] for i in (1, 2, 5)}
    assert members(mine, mine.days) == all_
    mine.call(mine.key, "change_album_items", **args, do="remove")
    work(mine)
    yes(mine)
    work(mine)
    assert members(mine, mine.days) == set()  # also the one they put there
    undo_last(mine)
    assert members(mine, mine.days) == all_
    mine.call(mine.key, "edit_album", album="My days", to="Our days")
    work(mine)
    assert last(mine)["state"] == "waiting"
    yes(mine)
    work(mine)
    assert mine.immich.albums[mine.days]["albumName"] == "Our days"
    undo_last(mine)
    assert mine.immich.albums[mine.days]["albumName"] == "My days"


def test_own_tags_cannot_be_merged(mine):
    got = mine.call(mine.key, "merge_tags", tags=[TRIPS], into="Scene/Sky")
    assert got["status"] == "refused" and page(mine) == []


def test_what_siftar_learns_from_can_pick_items_but_not_be_changed(mine):
    now = utcnow()
    with tx(mine.conn):
        for i, (kind, name) in enumerate((("tag", "Trips"), ("album", "My days"))):
            mine.conn.execute(
                "INSERT INTO learned_tags(instance, name, source_kind, source_name, check_state,"
                " created_at, updated_at) VALUES ('main', ?, ?, ?, 'pending', ?, ?)",
                (f"t{i}", kind, name, now, now),
            )
    assert change(mine)["status"] == "counting"
    assert change(mine, add=[], remove=[TRIPS])["status"] == "refused"
    args = {"with": [TRIPS], "album": "My days", "do": "add"}
    assert mine.call(mine.key, "change_album_items", **args)["status"] == "refused"


# -- the child-safety check ----------------------------------------------------------


def test_a_safety_stop_takes_off_only_what_the_app_put_there(mine):
    a, b = mine.ids[1], mine.ids[5]
    change(mine, add=[FOOD])
    work(mine)
    yes(mine)
    work(mine)
    args = {"with": [TRIPS], "album": "My days", "do": "add"}
    mine.call(mine.key, "change_album_items", **args)
    work(mine)
    yes(mine)
    work(mine)
    for x in (a, b):
        _apply(mine, x, set(), safety_skip=True)
    assert tags(mine, a) == {TRIPS} and tags(mine, b) == {TRIPS}
    # b was in the album by hand; a only because of the app.
    assert members(mine, mine.days) == {mine.ids[2], b}
    assert marks.own_added(mine.conn, "main", a, "tag") == set()


def test_undoing_a_safety_stop_keeps_a_held_item_clear(mine):
    from siftar.undo import run_undo

    a = mine.ids[1]
    change(mine, add=[FOOD])
    work(mine)
    yes(mine)
    work(mine)
    with tx(mine.conn):
        safety.hold(mine.conn, "main", a, "ocr")
    _apply(mine, a, set(), safety_skip=True)
    job = mine.conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0]
    _, res = run_undo(mine.conn, mine.cfg, "main", mine.factory(mine.cfg, "main"), job, live=True)
    assert res.report["own_kept_off_for_safety"] == 1 and FOOD not in tags(mine, a)


def test_uncleared_items_are_not_reached_through_an_own_tag(mine):
    with tx(mine.conn):
        safety.hold(mine.conn, "main", mine.ids[5], "ocr")
        mine.conn.execute(
            "UPDATE assets SET seen_at = '2020-01-01' WHERE asset_id = ?", (mine.ids[2],)
        )
    job = create_job(mine.conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance="main")
    with tx(mine.conn):
        mine.conn.execute(
            "UPDATE jobs SET state = 'done', created_at = '2021-01-01T00:00:00+00:00' WHERE id = ?",
            (job,),
        )
    change(mine)
    work(mine)
    assert last(mine)["items"] == 1


# -- privacy ---------------------------------------------------------------------------


def test_own_names_stay_out_of_logs_reports_and_the_call_list(mine, logbuf):
    names(mine, "albums")
    change(mine, add=[FOOD])
    work(mine)
    yes(mine)
    work(mine)
    out = json.dumps(mine.call(mine.key, "list_changes"))
    kept = json.dumps(
        [
            [tuple(r) for r in mine.conn.execute(f"SELECT {c} FROM {t}")]  # noqa: S608
            for t, c in (("audit", "action"), ("jobs", "params || counters"), ("ai_log", "tool"))
        ]
    )
    for w in ("Trips", "Rome", FOOD, "My days", CANARY):
        assert w not in kept and w not in logbuf.getvalue() and w not in out
