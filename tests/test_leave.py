"""The leave-alone list, and items that show someone who was under 18.

Made-up items, people and birthdays only. The names of people and albums carry
the canary, so a test can look for them everywhere Siftar writes.
"""

from __future__ import annotations

import ast
import datetime as dt
import inspect
import json

import pytest
from starlette.testclient import TestClient
from test_ai import ALL as AI_ALL
from test_ai import SKY
from test_ai import env as ai_env  # noqa: F401 - a fixture
from test_ai_changes import ask_sun, last, work, yes
from test_check import env as check_env  # noqa: F401 - a fixture
from test_check import ram  # noqa: F401 - a fixture
from test_ocr import env as ocr_env  # noqa: F401 - a fixture
from test_ocr import run as ocr_run
from test_rules import renv  # noqa: F401 - a fixture
from test_rules_stacks import senv  # noqa: F401 - a fixture
from test_tagging import env  # noqa: F401 - a fixture
from test_transfer import run as transfer_run
from test_transfer import spec, two  # noqa: F401 - a fixture

from siftar import safelog
from siftar.api.app import create_app
from siftar.check import store as check_store
from siftar.db import tx, utcnow
from siftar.describe.blocks import Kind as Block
from siftar.describe.job import set_on
from siftar.failures import InvariantBroken, SiftarError
from siftar.immich import client as client_module
from siftar.immich.birthdays import under_18
from siftar.instances import make_client
from siftar.jobs import JobKind, JobState
from siftar.leave import guard, store
from siftar.leave.store import Kind, LeaveRefused, LeftAlone, Refused, State
from siftar.rails import PauseReason
from siftar.tagging import safety
from siftar.testing.mock_immich import CANARY, USER_ALBUM_ID, USER_TAG
from siftar.undo import run_undo
from siftar.worker import tend_leave

KEY = "k" * 24
ALBUM = "a1b00000-0000-4000-8000-00000000cccc"
CHILD = "2015-06-01"
ADULT = "1980-06-01"


def put(conn, kind, target, instance="main"):  # noqa: ANN001
    return store.add(conn, instance, kind, target, "Siftar")


def own_album(immich, ids):  # noqa: ANN001
    immich.albums[USER_ALBUM_ID]["assets"] = set()
    immich.albums[ALBUM] = {"id": ALBUM, "albumName": CANARY, "assets": set(ids)}
    return ALBUM


# -- was someone under 18? -------------------------------------------------------------


@pytest.mark.parametrize(
    ("born", "taken", "want"),
    [
        ("2008-01-02", "2026-01-01", True),
        ("2008-01-01", "2026-01-01", True),  # the birthday itself still counts
        ("2007-12-31", "2026-01-01", False),
        ("2008-02-29", "2026-02-28", True),
        ("2008-02-29", "2026-03-02", False),
        ("2030-01-01", "2026-01-01", True),  # not born yet: a wrong date somewhere
        ("not a date", "2026-01-01", True),
        ("2000-01-01", "not a date", True),
        (None, "2010-01-01", False),
        ("9999-01-01", "2026-01-01", True),
    ],
)
def test_under_18(born, taken, want):
    assert under_18([born], [taken], today=dt.date(2060, 1, 1)) is want
    assert under_18([None, ADULT, born], [taken], today=dt.date(2060, 1, 1)) is want


def test_the_earliest_time_counts_and_someone_under_18_today_always_does():
    today = dt.date(2026, 1, 1)
    assert under_18(["2000-01-01"], ["2026-01-01", "2010-01-01"], today=today)
    # No date taken: Immich fills one in, here a wrong one after the 18th birthday.
    assert under_18(["2010-01-01"], ["2029-01-01"], today=today)
    assert under_18(["2010-01-01"], [], today=today)
    assert not under_18(["2000-01-01"], ["2026-01-01"], today=today)
    assert not under_18([], [], today=today)


# -- no write gets past the check ------------------------------------------------------

# Requests that are not a GET and change no item. A new method that sends one
# either asks the guard or is argued for here.
NO_ITEM = {
    "_search",  # a read
    "upload_check",  # a read
    "create_album",  # empty
    "upsert_tags",  # a tag on nothing
    "upload",  # a copy that wasn't there before
}


def _client_methods():
    tree = ast.parse(inspect.getsource(client_module))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ImmichClient")
    return {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}


def _sends(fn):  # noqa: ANN001
    """Line of the first request of this method that isn't a plain GET."""
    lines = [
        c.lineno
        for c in ast.walk(fn)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr in ("_request", "request", "stream", "post", "put", "patch", "delete")
        and not (c.args and isinstance(c.args[0], ast.Constant) and c.args[0].value == "GET")
    ]
    return min(lines, default=None)


def _asks(fn):  # noqa: ANN001
    lines = [
        c.lineno
        for c in ast.walk(fn)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr in ("may_change", "may_use")
    ]
    return min(lines, default=None)


def test_every_client_method_that_writes_asks_first():
    writers = set()
    for name, fn in _client_methods().items():
        sends = _sends(fn)
        if sends is None or name in {"_request", *NO_ITEM}:
            continue
        writers.add(name)
        asks = _asks(fn)
        assert asks is not None and asks < sends, f"{name} writes without asking the guard"
    assert {"add_tags", "remove_tag", "trash", "create_stack", "set_description"} <= writers
    assert set(CALLS) == writers | {"source_file"}, "a new write method needs a line in CALLS"


A, B = "5f7e0000-0000-4000-8000-000000000001", "5f7e0000-0000-4000-8000-000000000002"
CALLS = {
    "add_tags": (A, [B]),
    "remove_tag": (A, B),
    "add_to_album": (B, A),
    "remove_from_album": (B, A),
    "set_description": (A, "words"),
    "update_asset": (A,),
    "trash": ([A],),
    "restore": ([A],),
    "create_stack": ([A, B],),
    "delete_stack": (B,),
    "rename_album": (B, "words"),
    "source_file": (A,),
}


@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_client_without_a_guard_changes_nothing(env, name):  # noqa: F811
    kw = {"isFavorite": True} if name == "update_asset" else {}
    writes = env.immich.writes
    env.client.guard = None
    with pytest.raises(InvariantBroken):
        getattr(env.client, name)(*CALLS[name], **kw)
    assert env.immich.writes == writes


def test_only_the_client_talks_to_immich():
    """No other module sends a request with Immich's client, or takes the guard off."""
    from pathlib import Path

    src = Path(client_module.__file__).parent.parent
    for p in src.rglob("*.py"):
        text = p.read_text()
        if p.name != "client.py":
            assert "client._request(" not in text and "client._http" not in text, p.name
        if "guard = UNDO" in text:
            assert p.name == "undo.py", p.name


def test_a_guard_that_has_not_read_the_list_lets_nothing_through(env):  # noqa: F811
    g = guard.Guard(env.conn, "main", env.client)
    env.client.guard = g
    with pytest.raises(SiftarError):
        env.client.trash([env.ids[0]])
    assert env.immich.writes == 0


def test_the_guard_refuses_each_kind_of_entry_and_lets_the_rest_through(env):  # noqa: F811
    im, ids = env.immich, env.ids
    own_album(im, [ids[0]])
    who = im.person([ids[1]], born=ADULT)
    im.person([ids[2]], born=CHILD)
    put(env.conn, Kind.ALBUM, ALBUM)
    put(env.conn, Kind.PERSON, who)
    g = guard.Guard(env.conn, "main", env.client)
    g.read_list()
    env.client.guard = g
    for i in range(3):
        with pytest.raises(LeftAlone):
            env.client.add_to_album(USER_ALBUM_ID, ids[i])
    with pytest.raises(LeftAlone):  # one of two is enough
        env.client.create_stack([ids[3], ids[0]])
    with pytest.raises(LeftAlone):
        env.client.add_to_album(ALBUM, ids[3])
    with pytest.raises(LeftAlone):
        env.client.rename_album(ALBUM, "x")
    assert im.writes == 0
    # Something of Siftar's may come off the under-18 item, not off the others.
    env.client.remove_from_album(USER_ALBUM_ID, ids[2])
    with pytest.raises(LeftAlone):
        env.client.remove_from_album(USER_ALBUM_ID, ids[0])
    env.client.add_to_album(USER_ALBUM_ID, ids[3])


# -- the list itself -------------------------------------------------------------------


def test_what_the_list_takes(conn, env):  # noqa: F811
    url = f"https://photos.example.invalid/albums/{ALBUM}?x=1"
    put(conn, Kind.ALBUM, url)
    put(conn, Kind.PERSON, A.upper())
    put(conn, Kind.TAG, " Family/Trips/ ")
    assert [(r["kind"], r["target"]) for r in store.entries(conn, "main")] == [
        ("album", ALBUM),
        ("person", A),
        ("tag", "Family/Trips"),
    ]
    for kind, raw, why in [
        (Kind.ALBUM, ALBUM, Refused.THERE),
        (Kind.ALBUM, f"https://photos.example.invalid/people/{ALBUM}", Refused.ADDRESS),
        (Kind.PERSON, "someone", Refused.ADDRESS),
        (Kind.TAG, "siftar/Scene/Sky", Refused.SIFTARS),
        (Kind.TAG, "Siftar", Refused.SIFTARS),
        (Kind.TAG, "/", Refused.TAG),
    ]:
        with pytest.raises(LeaveRefused) as e:
            put(conn, kind, raw)
        assert e.value.reason is why
    with tx(conn):
        conn.execute(
            "INSERT INTO album_ids(instance, value, album_id, created_at)"
            " VALUES ('main', 'Beach', ?, ?)",
            (B, utcnow()),
        )
    with pytest.raises(LeaveRefused):  # Siftar's own album
        put(conn, Kind.ALBUM, B)


# -- tags ------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(Kind))
def test_listed_items_get_no_tags(env, kind):  # noqa: F811
    im, ids = env.immich, env.ids
    mine = ids[:3]
    if kind is Kind.ALBUM:
        put(env.conn, kind, own_album(im, mine))
    elif kind is Kind.PERSON:
        put(env.conn, kind, im.person(mine, born=ADULT))
    else:
        for a in im.assets:
            a["tags"] = []
        below = {"id": B, "name": "Trips", "value": "Family/Trips", "parentId": A}
        im.tags[A] = {"id": A, "name": "Family", "value": "Family", "parentId": None}
        im.tags[B] = below
        for i in mine:
            im._by_id[i]["tags"] = [dict(below)]  # a tag below the listed one counts
        put(env.conn, kind, "Family")
    _, dry = env.run(False)
    assert dry.report["assets_left_alone"] == 3 and dry.report["assets_changed"] == 7
    _, live = env.run(True)
    assert live.state is JobState.DONE
    assert live.report["assets_left_alone"] == 3
    assert [bool(env.siftar_tags(i)) for i in range(10)] == [False] * 3 + [True] * 7
    v = store.view(env.conn, "main")
    assert v["items"] == 3 and not v["unread"]
    assert v["entries"][0]["state"] == "ok" and v["entries"][0]["items"] == 3


def test_what_siftar_did_before_stays_and_undo_still_works(env):  # noqa: F811
    job, _ = env.dry_then_live()
    had = env.siftar_tags(0)
    assert had
    put(env.conn, Kind.ALBUM, own_album(env.immich, [env.ids[0]]))
    env.score(0, {"sky": 0.0})  # the models changed their mind
    env.score(5, {"sky": 0.0})
    env.dry_then_live()
    assert env.siftar_tags(0) == had
    assert env.siftar_tags(5) == set()
    _, res = run_undo(
        env.conn, env.cfg, "main", env.client, job, live=True, sleep=env.clock.sleep,
        clock=env.clock,
    )  # fmt: skip
    assert res.state is JobState.DONE
    assert env.siftar_tags(0) == set()
    assert not isinstance(env.client.guard, guard.Undo)  # only for the undo


def test_an_item_put_on_the_album_during_the_run_is_left_alone(env):  # noqa: F811
    own_album(env.immich, [env.ids[9]])
    put(env.conn, Kind.ALBUM, ALBUM)
    env.run(False)
    seen = {"n": 0}

    def hook(request):  # noqa: ANN001, ANN202
        if request.method == "PUT" and "/tags" in request.url.path:
            env.immich.albums[ALBUM]["assets"].add(env.ids[8])
            seen["n"] += 1
        return None

    env.immich.hook = hook
    _, res = env.run(True)
    assert seen["n"] and res.report["assets_left_alone"] == 2
    assert env.siftar_tags(8) == set() and env.siftar_tags(7)
    assert store.listed(env.conn, "main", env.ids[8])


@pytest.mark.parametrize(
    ("how", "state"),
    [("gone", State.GONE), ("refused", State.REFUSED), ("empty", State.GONE)],
)
def test_a_list_that_cannot_be_read_stops_the_job(env, how, state):  # noqa: F811
    im = env.immich
    who = im.person(env.ids[:1], born=ADULT)
    own_album(im, env.ids[:2])
    put(env.conn, Kind.PERSON if how == "empty" else Kind.ALBUM, who if how == "empty" else ALBUM)
    env.run(False)
    if how == "gone":
        del im.albums[ALBUM]
    elif how == "empty":  # merged into someone else, say
        im.assets[0]["_people"] = []
    else:
        im.hook = lambda r: im._err(403) if "/albums/" in r.url.path else None
    for live in (False, True):
        _, res = env.run(live)
        assert res.state is JobState.PAUSED and res.reason is PauseReason.LEAVE_ALONE
    assert im.writes == 0
    v = store.view(env.conn, "main")
    assert v["unread"] and v["entries"][0]["state"] == state
    # What it covered before is still known, so no page shows it.
    assert store.listed(env.conn, "main", env.ids[0])


def test_the_list_going_away_half_way_stops_the_run(env):  # noqa: F811
    own_album(env.immich, env.ids[:1])
    put(env.conn, Kind.ALBUM, ALBUM)
    env.run(False)
    asked = {"n": 0}

    def hook(request):  # noqa: ANN001, ANN202
        if request.url.path == "/api/users/me":  # before the job and before each batch
            asked["n"] += 1
            if asked["n"] == 3:
                del env.immich.albums[ALBUM]
                store.read_again(env.conn, "main")
        return None

    env.immich.hook = hook
    _, res = env.run(True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.LEAVE_ALONE
    assert [bool(env.siftar_tags(i)) for i in range(10)] == [False] + [True] * 3 + [False] * 6


def test_an_entry_that_comes_off_half_way_stops_the_run(env):  # noqa: F811
    own_album(env.immich, env.ids[8:])
    eid = put(env.conn, Kind.ALBUM, ALBUM)
    env.run(False)
    asked = {"n": 0}

    def hook(request):  # noqa: ANN001, ANN202
        if request.url.path == "/api/users/me":
            asked["n"] += 1
            if asked["n"] == 3:
                store.remove(env.conn, eid)
        return None

    env.immich.hook = hook
    _, res = env.run(True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.RULES_CHANGED
    assert env.siftar_tags(0) and not env.siftar_tags(8)


def test_taking_an_entry_off_needs_a_new_dry_run(env):  # noqa: F811
    from siftar.tagging.job import DryRunRequired

    own_album(env.immich, env.ids[:3])
    eid = put(env.conn, Kind.ALBUM, ALBUM)
    env.run(False)
    store.remove(env.conn, eid)
    assert not store.listed(env.conn, "main", env.ids[0])
    with pytest.raises(DryRunRequired):
        env.run(True)


def test_a_queued_run_pauses_when_an_entry_came_off_after_its_dry_run(env):  # noqa: F811
    from siftar.jobs import JobMode, create_job
    from siftar.tagging.job import tag_rules_version

    own_album(env.immich, env.ids[:3])
    eid = put(env.conn, Kind.ALBUM, ALBUM)
    dry, _ = env.run(False)
    version = tag_rules_version(env.conn, env.mapping_path, "main")
    live = create_job(
        env.conn, JobKind.TAG, JobMode.LIVE, instance="main", rules_version=version, from_job=dry
    )
    store.remove(env.conn, eid)
    _, res = env.run(True, job_id=live)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.RULES_CHANGED
    assert env.immich.writes == 0


# -- under 18 --------------------------------------------------------------------------


def test_siftars_tags_come_off_an_item_of_someone_under_18(env):  # noqa: F811
    env.dry_then_live()
    assert env.siftar_tags(0) and env.siftar_tags(1)
    env.immich.person([env.ids[0]], born=CHILD)
    env.immich.person([env.ids[1]], born=ADULT)
    with tx(env.conn):  # an hour later
        env.conn.execute("DELETE FROM kv WHERE key LIKE 'leave.birthdays%'")
    _, res = env.dry_then_live()
    assert res.report["assets_safety_skipped"] == 1
    assert env.siftar_tags(0) == set() and env.siftar_tags(1)
    v = store.view(env.conn, "main")
    assert v["birthdays"]["state"] == "ok" and v["birthdays"]["items"] == 1
    # A birthday is no hold for good: put right in Immich, it counts no more.
    assert env.conn.execute("SELECT COUNT(*) FROM safety_holds").fetchone()[0] == 0


def test_under_18_comes_before_the_list(env):  # noqa: F811
    env.dry_then_live()
    env.immich.person([env.ids[0]], born=CHILD)
    put(env.conn, Kind.ALBUM, own_album(env.immich, [env.ids[0]]))
    with tx(env.conn):
        env.conn.execute("DELETE FROM kv WHERE key LIKE 'leave.birthdays%'")
    env.dry_then_live()
    assert env.siftar_tags(0) == set()


def test_a_corrected_birthday_clears_only_its_own_answer(env):  # noqa: F811
    env.immich.person(env.ids[:2], born=CHILD)
    with tx(env.conn):
        safety.hold(env.conn, "main", env.ids[1], "ocr")
    g = guard.Guard(env.conn, "main", env.client)
    g.read_library()
    assert safety.held(env.conn, "main", env.ids[0])
    for a in env.immich.assets[:2]:
        a["_people"][0]["birthDate"] = ADULT
    g.read_library(max_age=dt.timedelta(0))
    assert not safety.held(env.conn, "main", env.ids[0])
    assert safety.held(env.conn, "main", env.ids[1])


@pytest.mark.parametrize("how", ["not told", "refused"])
def test_without_birthdays_everything_else_goes_on(env, how):  # noqa: F811
    if how == "not told":
        env.immich.people_told = False
    else:
        env.immich.hook = lambda r: (
            env.immich._err(403) if b"withPeople" in (r.content or b"") else None
        )
    _, res = env.dry_then_live()
    assert res.state is JobState.DONE and env.siftar_tags(0)
    assert store.view(env.conn, "main")["birthdays"]["state"] == "unavailable"


# -- rules -----------------------------------------------------------------------------


def test_rules_leave_listed_items_as_they_are(renv):  # noqa: F811
    renv.rules_dry_then_live()
    album = renv.siftar_album()
    assert renv.ids[1] in album["assets"] and renv.ids[3] in album["assets"]
    put(renv.conn, Kind.ALBUM, own_album(renv.immich, [renv.ids[1], renv.ids[2]]))
    renv.immich.person([renv.ids[3]], born=CHILD)
    with tx(renv.conn):
        renv.conn.execute("DELETE FROM kv WHERE key LIKE 'leave.birthdays%'")
    renv.rules_path.write_text(
        '[[rules]]\ntitle = "x"\nwhen = { all = ["Scene/Sky"] }\nthen = { rating = 2 }\n'
    )
    before = json.dumps(renv.asset(1), sort_keys=True), json.dumps(renv.asset(2), sort_keys=True)
    _, res = renv.rules_dry_then_live()
    assert res.state is JobState.DONE and res.report["assets_left_alone"] == 2
    after = json.dumps(renv.asset(1), sort_keys=True), json.dumps(renv.asset(2), sort_keys=True)
    assert before == after
    assert renv.ids[1] in album["assets"]  # Siftar put it there before: it stays
    assert renv.ids[3] not in album["assets"]  # under 18: what Siftar did comes off
    assert not renv.asset(3)["exifInfo"]["rating"] and renv.asset(4)["exifInfo"]["rating"] == 2


def test_a_burst_with_a_listed_item_is_not_stacked(senv):  # noqa: F811
    put(senv.conn, Kind.PERSON, senv.immich.person([senv.ids[5]], born=ADULT))
    stacks = dict(senv.immich.stacks)
    _, res = senv.rules_dry_then_live()
    assert res.state is JobState.DONE and res.report["stacks_left_alone"] == 1
    assert senv.immich.stacks == stacks


@pytest.mark.parametrize("mode", ["stack", "album"])
def test_a_duplicate_group_with_a_listed_item_is_left_whole(renv, mode):  # noqa: F811
    renv.immich.duplicate_groups = [renv.ids[:3], renv.ids[4:6]]
    put(renv.conn, Kind.ALBUM, own_album(renv.immich, [renv.ids[2]]))
    what = 'album = "Doubles"' if mode == "album" else "stack = true"
    renv.rules_path.write_text(f"[duplicates]\n{what}\n")
    _, res = renv.rules_dry_then_live()
    assert res.state is JobState.DONE and res.report["dup_left_alone"] == 1
    if mode == "stack":
        assert [sorted(s) for s in renv.immich.stacks.values()] == [sorted(renv.ids[4:6])]
    else:
        (made,) = [a for a in renv.immich.albums.values() if a["albumName"] == "Siftar: Doubles"]
        assert made["assets"] == set(renv.ids[4:6])


def test_trash_rules_pass_over_listed_items(renv):  # noqa: F811
    from siftar.config import Config

    raw = renv.cfg.model_dump(mode="json")
    raw["rules"]["allow_trash"] = True
    renv.cfg = Config.model_validate(raw)
    put(renv.conn, Kind.ALBUM, own_album(renv.immich, [renv.ids[0]]))
    renv.immich.person([renv.ids[1]], born=CHILD)
    with tx(renv.conn):
        renv.conn.execute("DELETE FROM kv WHERE key LIKE 'leave.birthdays%'")
    renv.rules_path.write_text(
        '[[rules]]\ntitle = "x"\nwhen = { all = ["Animal/Dog"] }\nthen = { trash = true }\n'
    )
    _, res = renv.rules_dry_then_live(confirm_trash=True, confirm_large=True)
    assert res.state is JobState.DONE and res.report["trashed"] == 1
    assert [renv.asset(i)["isTrashed"] for i in range(3)] == [False, False, True]


def test_a_listed_album_is_never_adopted(renv):  # noqa: F811
    put(renv.conn, Kind.ALBUM, own_album(renv.immich, [renv.ids[0]]))
    renv.rules_path.write_text(f'[[albums]]\nadopt = "{ALBUM}"\nname = "Trips"\nallow = true\n')
    _, res = renv.rules(False)
    assert res.report["adopt_left_alone"] == 1 and not res.report["albums_to_adopt"]


# -- transfers -------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_transfers_pass_over_listed_items(two, clock, mode):  # noqa: F811
    c2, conn, src, dst, client = two
    ids = src.asset_ids()
    put(conn, Kind.PERSON, src.person([ids[1]], born=ADULT))
    src.person([ids[2]], born=CHILD)
    sp = spec(mode=mode)
    n = len(dst.assets)
    _, dry = transfer_run(c2, conn, client, sp, clock)
    assert dry.report["assets_left_alone"] == 2 and dry.report["to_copy"] == 1
    _, res = transfer_run(c2, conn, client, sp, clock, live=True)
    assert res.state is JobState.DONE and len(dst.assets) == n + 1
    gone = [a["isTrashed"] for a in src.assets]
    assert gone == [mode == "move", False, False, mode == "move", False, False]


def test_a_transfer_goes_by_the_lists_of_both_servers(two, clock):  # noqa: F811
    from siftar.transfer import DryRunRequired

    c2, conn, src, dst, client = two
    eid = put(conn, Kind.PERSON, src.person(src.asset_ids()[:1], born=ADULT))
    transfer_run(c2, conn, client, spec(), clock)
    store.remove(conn, eid)
    with pytest.raises(DryRunRequired):
        transfer_run(c2, conn, client, spec(), clock, live=True)
    put(conn, Kind.ALBUM, ALBUM, "backup")  # not there
    _, res = transfer_run(c2, conn, client, spec(), clock)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.LEAVE_ALONE


# -- text, captions and speech share one job -------------------------------------------


def test_listed_items_are_not_read_or_described(ocr_env, conn, clock):  # noqa: F811
    c2, client, immich = ocr_env
    set_on(conn, Block.OCR, True)
    ids = immich.asset_ids()
    put(conn, Kind.PERSON, immich.person([ids[0]], born=ADULT))
    immich.person([ids[1]], born=CHILD)
    looked = []

    def hook(request):  # noqa: ANN001, ANN202
        if request.url.path.endswith("/thumbnail"):
            looked.append(request.url.path.split("/")[3])
        return None

    immich.hook = hook
    ocr_run(conn, c2, client, clock)
    _, res = ocr_run(conn, c2, client, clock, live=True)
    assert res.state is JobState.DONE and res.report["assets_left_alone"] == 1
    assert res.report["assets_safety_skipped"] >= 1
    assert ids[0] not in looked and ids[1] not in looked and ids[3] in looked
    assert "[Siftar" not in immich.description(ids[0]) + immich.description(ids[1])
    assert "[Siftar" in immich.description(ids[3])
    held = {r["asset_id"] for r in conn.execute("SELECT asset_id FROM safety_holds")}
    assert ids[1] not in held  # a birthday never becomes a hold for good


# -- AI apps ---------------------------------------------------------------------------


def test_ai_changes_pass_over_listed_items(ai_env):  # noqa: F811
    e = ai_env
    for a in e.ids[:4]:
        e.tag(a, SKY)
    e.on()
    _, e.key = e.connect({**AI_ALL, "tag_items": "ask"})
    put(e.conn, Kind.PERSON, e.immich.person([e.ids[0]], born=ADULT))
    e.immich.person([e.ids[1]], born=CHILD)
    ask_sun(e, without=[])
    work(e)
    assert last(e)["items"] == 2
    # One more is put on the list after the yes was asked for.
    put(e.conn, Kind.PERSON, e.immich.person([e.ids[2]], born=ADULT))
    yes(e)
    work(e)
    has = [any(t.endswith("/Sun") for t in e.immich.tag_values(a)) for a in e.ids[:4]]
    assert has == [False, False, False, True]


def test_ai_apps_cannot_name_a_listed_tag_or_album(ai_env):  # noqa: F811
    from siftar.ai import own

    e = ai_env
    e.on()
    e.connect(AI_ALL)
    e.immich.tags[A] = {"id": A, "name": "Trips", "value": "Family/Trips", "parentId": None}
    e.immich.tags[B] = {"id": B, "name": "Garden", "value": "Garden", "parentId": None}
    e.immich.albums[ALBUM] = {"id": ALBUM, "albumName": "Picnic", "assets": set()}
    with e.factory(e.cfg, "main") as c:
        own.fetch(e.conn, e.cfg, "main", c)
    got = own.stored(e.conn, e.cfg, "main")
    assert "Family/Trips" in got.tags and "Picnic" in got.albums
    put(e.conn, Kind.TAG, "family")
    put(e.conn, Kind.ALBUM, ALBUM)
    got = own.stored(e.conn, e.cfg, "main")
    assert "Family/Trips" not in got.tags and "Garden" in got.tags
    assert "Picnic" not in got.albums


def test_ai_counts_start_again_when_the_list_changes(ai_env):  # noqa: F811
    from siftar.ai import counts
    from siftar.ai.hidden import load
    from siftar.tagging import layer as tag_layer

    e = ai_env
    h = load(e.conn, "Siftar", tag_layer.load(e.conn))
    seen = {counts.version(e.conn, e.cfg, h, "main")}
    put(e.conn, Kind.TAG, "Family")
    seen.add(counts.version(e.conn, e.cfg, h, "main"))
    with tx(e.conn):
        e.conn.execute("INSERT INTO under_18 VALUES ('main', ?)", (e.ids[0],))
    seen.add(counts.version(e.conn, e.cfg, h, "main"))
    assert len(seen) == 3


# -- the Accuracy pictures -------------------------------------------------------------


def test_no_picture_of_a_listed_or_under_18_item(check_env):  # noqa: F811
    e = check_env
    e.score_all()
    put(e.conn, Kind.PERSON, e.immich.person(e.ids[:10], born=ADULT))
    e.immich.person(e.ids[10:15], born=CHILD)
    rid = e.start()
    asked = {r["asset_id"] for r in e.items(rid)}
    assert len(asked) == 25 and not asked & set(e.ids[:15])


def test_a_new_entry_holds_the_pictures_until_it_is_read(check_env):  # noqa: F811
    e = check_env
    e.score_all()
    rid = e.start()
    first = check_store.next_item(e.conn, e.cfg, rid)
    assert first["state"] == "ask"
    mine = check_store.item_row(e.conn, first["item"])
    put(e.conn, Kind.PERSON, e.immich.person([mine["asset_id"]], born=ADULT))
    assert check_store.next_item(e.conn, e.cfg, rid)["state"] == "waiting"
    with pytest.raises(KeyError):
        check_store.picture(e.conn, e.cfg, first["item"])
    ready = sum(1 for r in e.items(rid) if r["state"] == "ready")
    tend_leave(e.conn, e.cfg, client_factory=e.factory)
    now = check_store.next_item(e.conn, e.cfg, rid)
    assert now["state"] == "ask" and now["item"] != first["item"]
    assert sum(1 for r in e.items(rid) if r["state"] == "ready") == ready - 1


# -- the worker, the page and privacy --------------------------------------------------


def test_the_worker_reads_a_new_entry_by_itself(env, logbuf):  # noqa: F811
    def factory(cfg, name):  # noqa: ANN001, ANN202
        return make_client(
            cfg, cfg.instance(name), breaker=env.client.breaker, transport=env.immich.transport
        )

    own_album(env.immich, env.ids[:4])
    put(env.conn, Kind.ALBUM, ALBUM)
    assert store.view(env.conn, "main")["reading"]
    tend_leave(env.conn, env.cfg, client_factory=factory)
    v = store.view(env.conn, "main")
    assert not v["unread"] and v["items"] == 4
    calls = env.immich.calls
    tend_leave(env.conn, env.cfg, client_factory=factory)
    assert env.immich.calls == calls  # nothing to do
    # One that fails isn't tried again at once.
    put(env.conn, Kind.PERSON, B)
    tend_leave(env.conn, env.cfg, client_factory=factory)
    calls = env.immich.calls
    tend_leave(env.conn, env.cfg, client_factory=factory)
    v = store.view(env.conn, "main")
    assert env.immich.calls == calls and v["unread"] and not v["reading"]
    # It may run while models look at photos, so it only ever reads.
    assert env.immich.writes == 0


def test_the_page_links_entries_to_the_servers_address(cfg, conn):
    """The page finds the address by the same field the status answer has."""
    from siftar.api.app import WEB_DIR

    http = TestClient(create_app(cfg, admin_key=KEY), headers={"authorization": f"Bearer {KEY}"})
    (inst,) = http.get("/api/status").json()["instances"]
    assert inst["id"] == "main" and inst["open_url"]
    assert "immichUrl(v.instance)" in (WEB_DIR / "leave.js").read_text()
    assert "i.open_url" in (WEB_DIR / "app.js").read_text()


def test_the_page_routes(cfg, conn):
    key = KEY
    http = TestClient(create_app(cfg, admin_key=key), headers={"authorization": f"Bearer {key}"})
    assert http.get("/api/leave-alone?instance=nope").status_code == 404
    got = http.post("/api/leave-alone", json={"instance": "main", "kind": "album", "target": ALBUM})
    assert got.status_code == 201
    (entry,) = got.json()["entries"]
    assert entry["target"] == ALBUM and entry["state"] == "new"
    bad = {"instance": "main", "kind": "tag", "target": "Siftar/Scene"}
    r = http.post("/api/leave-alone", json=bad)
    assert (r.status_code, r.json()["error"]) == (409, "leave_siftars")
    assert http.post("/api/leave-alone", json={**bad, "kind": "x"}).status_code == 422
    assert http.post("/api/leave-alone/read", json={"instance": "main"}).status_code == 200
    gone = http.post(f"/api/leave-alone/{entry['id']}/remove", json={})
    assert gone.json()["entries"] == []
    assert http.post(f"/api/leave-alone/{entry['id']}/remove", json={}).status_code == 404
    anon = TestClient(create_app(cfg, admin_key=key))
    assert anon.get("/api/leave-alone?instance=main").status_code == 401


def test_birthdays_names_and_ages_are_kept_nowhere(env, logbuf):  # noqa: F811
    born = "2015-06-17"
    env.immich.person(env.ids[:2], born=born)
    who = env.immich.person(env.ids[2:4], born="1981-03-09")
    put(env.conn, Kind.PERSON, who)
    put(env.conn, Kind.ALBUM, own_album(env.immich, env.ids[4:5]))
    env.dry_then_live()
    dump = "\n".join(env.conn.iterdump())
    logs = logbuf.getvalue()
    for text in (dump, logs):
        assert born not in text and "1981-03-09" not in text
        assert f"{CANARY} person" not in text and CANARY not in text
    assert who not in logs and ALBUM not in logs
    seen = env.client.who_and_what(env.ids[0])
    assert seen.under_18 is True and born not in repr(seen) and CANARY not in repr(seen)
    with pytest.raises(safelog.PrivacyViolation):
        safelog.emit(guard.LIST_READ, target="Family/Trips")


def test_the_users_own_tag_name_is_only_compared(env, logbuf):  # noqa: F811
    """The tag the operator typed is theirs to see on the page, never in a log."""
    put(env.conn, Kind.TAG, USER_TAG["value"])  # on every item
    _, res = env.run(False)
    assert res.report["assets_left_alone"] == 10
    assert CANARY not in logbuf.getvalue()
