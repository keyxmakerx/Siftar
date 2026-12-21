"""Album clean-ups: rename, merge, adopt, and Immich's duplicates. With undo."""

from __future__ import annotations

import pytest
from test_rules import RULES, REnv
from test_tagging import _cfg

from siftar.failures import SiftarError
from siftar.jobs import JobState
from siftar.rails import PauseReason
from siftar.rules.model import Rules, load_rules
from siftar.testing.mock_immich import CANARY, USER_ALBUM_ID, MockImmich
from siftar.undo import run_undo

DOGS = """
[[rules]]
title = "Dog album"
when = { any = ["Animal/Dog"] }
then = { album = "Dogs" }
"""
MERGE = """
[[albums]]
merge = ["Beach", "Dogs"]
into = "Outdoors"
allow = true
"""
RENAME = """
[[albums]]
rename = "Beach"
to = "Seaside"
"""


def _env(cfg, conn, breaker, clock, tmp_path, n=10, **rails):
    e = REnv(_cfg(cfg, **rails), conn, breaker, clock, tmp_path, MockImmich(n_images=n))
    for i in range(n):
        e.score(i, {"sky": 0.9, "beach": 0.8 if i % 2 else 0.1, "dog": 0.6 if i < 3 else 0.0})
    e.dry_then_live()  # Siftar tags: Sky on all, Beach on odd, Dog on 0-2
    return e


@pytest.fixture
def aenv(cfg, conn, breaker, clock, tmp_path):
    e = _env(cfg, conn, breaker, clock, tmp_path)
    yield e
    e.client.close()


def _named(e: REnv, name: str) -> dict | None:
    hits = [a for a in e.immich.albums.values() if a["albumName"] == name]
    assert len(hits) <= 1
    return hits[0] if hits else None


def _ids(e: REnv, *idx: int) -> set[str]:
    return {e.ids[i] for i in idx}


def _undo(e: REnv, job: int, live: bool = True):
    return run_undo(
        e.conn, e.cfg, "main", e.client, job, live=live, sleep=e.clock.sleep, clock=e.clock
    )


def _counts_clean(*results) -> None:
    for r in results:
        assert CANARY not in r.report.to_json()
        assert "Beach" not in r.report.to_json() and "Outdoors" not in r.report.to_json()


# -- the rules file ----------------------------------------------------------


def test_album_rule_checks():
    base = {"rules": []}
    ok = Rules.model_validate({**base, "albums": [{"rename": "A", "to": "B"}]})
    assert ok.resolve("a") == "B" and ok.resolve("C") == "C"
    bad = [
        {"rename": "A"},  # no new name
        {"rename": "A", "to": "a"},  # the same name
        {"merge": ["A", "B"], "into": "C"},  # merge needs allow
        {"merge": ["A", "A"], "into": "C", "allow": True},
        {"merge": ["A"], "into": "A", "allow": True},
        {"adopt": "4a0b0000-0000-4000-8000-000000000001", "name": "X"},  # needs allow
        {"adopt": "not an album", "name": "X", "allow": True},
        {"rename": "A", "to": "B", "merge": ["C"], "into": "D", "allow": True},
    ]
    for entry in bad:
        with pytest.raises(ValueError):
            Rules.model_validate({**base, "albums": [entry]})
    with pytest.raises(ValueError):  # names going round in a loop
        Rules.model_validate(
            {**base, "albums": [{"rename": "A", "to": "B"}, {"rename": "B", "to": "A"}]}
        )
    with pytest.raises(ValueError):  # one old name, two places
        Rules.model_validate(
            {
                **base,
                "albums": [
                    {"rename": "A", "to": "B"},
                    {"merge": ["A"], "into": "C", "allow": True},
                ],
            }
        )
    with pytest.raises(ValueError):
        Rules.model_validate({**base, "duplicates": {"stack": True, "album": "D"}})
    with pytest.raises(ValueError):
        Rules.model_validate({**base, "duplicates": {}})


def test_adopt_takes_a_link_and_keeps_only_the_id():
    aid = "4a0b0000-0000-4000-8000-00000000abcd"
    for ref in (aid, aid.upper(), f"https://photos.example.org/albums/{aid}", f"/albums/{aid}?x=1"):
        r = Rules.model_validate({"albums": [{"adopt": ref, "name": "Family", "allow": True}]})
        assert r.albums[0].adopt == aid


# -- rename ------------------------------------------------------------------


def test_rename_keeps_the_album_and_undo_puts_the_name_back(aenv):
    aenv.rules_dry_then_live()
    album = aenv.siftar_album()
    assert album is not None
    before = set(album["assets"])
    aenv.rules_path.write_text(RULES + RENAME)
    w = aenv.immich.writes
    _, dry = aenv.rules(False)
    assert aenv.immich.writes == w
    c = dry.report.counts()
    assert c["albums_to_rename"] == 1 and c.get("album_adds", 0) == 0
    assert c.get("album_removes", 0) == 0  # the rule follows the album to its new name
    job, live = aenv.rules(True)
    assert live.state is JobState.DONE and live.report["albums_renamed"] == 1
    assert album["albumName"] == "Siftar: Seaside" and album["assets"] == before
    assert live.report["album_adds"] == 0
    # Standing: the next run has nothing to do.
    _, again = aenv.rules_dry_then_live()
    assert again.report["albums_renamed"] == 0 and again.report["album_adds"] == 0
    _, res = _undo(aenv, job)
    assert res.state is JobState.DONE and res.report["albums_renamed"] == 1
    assert album["albumName"] == "Siftar: Beach" and album["assets"] == before
    _counts_clean(dry, live, res)


def test_rename_never_touches_an_album_siftar_did_not_make(aenv):
    aenv.rules_path.write_text(
        RULES
        + f"""
[[albums]]
adopt = "{USER_ALBUM_ID}"
name = "Mine"
allow = true

[[albums]]
rename = "Mine"
to = "Other"
"""
    )
    _, res = aenv.rules_dry_then_live()
    assert res.report["albums_adopted"] == 1 and res.report["rename_not_siftars"] == 1
    assert aenv.immich.albums[USER_ALBUM_ID]["albumName"] == CANARY


# -- merge -------------------------------------------------------------------


def _merged_env(aenv):
    aenv.rules_path.write_text(RULES + DOGS)
    aenv.rules_dry_then_live()
    beach, dogs = aenv.siftar_album(), _named(aenv, "Siftar: Dogs")
    assert beach["assets"] == _ids(aenv, 1, 3, 5, 7, 9) and dogs["assets"] == _ids(aenv, 0, 1, 2)
    beach["assets"].add(aenv.ids[8])  # the user puts one in Siftar's album
    aenv.rules_path.write_text(RULES + DOGS + MERGE)
    return beach, dogs


def test_merge_moves_everything_and_leaves_old_albums_empty(aenv):
    beach, dogs = _merged_env(aenv)
    w = aenv.immich.writes
    _, dry = aenv.rules(False)
    assert aenv.immich.writes == w
    c = dry.report.counts()
    assert c["items_to_merge"] == 9 and c["merge_user_items"] == 1
    assert c["albums_left_empty"] == 2
    job, live = aenv.rules(True)
    assert live.state is JobState.DONE
    out = _named(aenv, "Siftar: Outdoors")
    assert out["assets"] == _ids(aenv, 0, 1, 2, 3, 5, 7, 8, 9)
    assert beach["assets"] == set() and dogs["assets"] == set()
    assert beach["id"] in aenv.immich.albums and dogs["id"] in aenv.immich.albums  # never deleted
    assert live.report["items_merged"] == 9 and live.report["merge_user_items"] == 1
    assert aenv.immich.albums[USER_ALBUM_ID]["assets"] == set(aenv.ids)  # the user's: untouched
    # Standing and idempotent: nothing more to do.
    _, again = aenv.rules_dry_then_live()
    assert again.report["items_merged"] == 0 and again.report["album_removes"] == 0
    assert out["assets"] == _ids(aenv, 0, 1, 2, 3, 5, 7, 8, 9)
    _counts_clean(dry, live, again)


def test_merge_undo_puts_items_back(aenv):
    beach, dogs = _merged_env(aenv)
    job, _ = aenv.rules_dry_then_live()
    out = _named(aenv, "Siftar: Outdoors")
    _, res = _undo(aenv, job)
    assert res.state is JobState.DONE
    assert beach["assets"] == _ids(aenv, 1, 3, 5, 7, 8, 9)
    assert dogs["assets"] == _ids(aenv, 0, 1, 2)
    assert out["assets"] == set()


def test_merged_user_item_is_never_taken_out_by_rules(aenv):
    _merged_env(aenv)
    aenv.rules_dry_then_live()
    out = _named(aenv, "Siftar: Outdoors")
    # The merge goes away; the rules want the old albums again.
    aenv.rules_path.write_text(RULES + DOGS)
    aenv.rules_dry_then_live()
    assert aenv.ids[8] in out["assets"]  # the user's item stays where the merge put it
    assert aenv.siftar_album()["assets"] == _ids(aenv, 1, 3, 5, 7, 9)


def test_merge_cap_pauses_and_undo_after_a_partial_run(cfg, conn, breaker, clock, tmp_path):
    e = _env(cfg, conn, breaker, clock, tmp_path, album_cap=3)
    try:
        beach, dogs = _merged_env(e)
        e.rules(False)
        job, res = e.rules(True)
        assert res.state is JobState.PAUSED and res.reason is PauseReason.DESTRUCTIVE_CAP
        out = _named(e, "Siftar: Outdoors")
        assert res.report["items_merged"] == 3  # item 1 sat in both old albums
        assert out["assets"] == _ids(e, 0, 1)
        # Undo the part that ran: everything is back where it was.
        _, u = _undo(e, job)
        assert u.state is JobState.DONE
        assert beach["assets"] == _ids(e, 1, 3, 5, 7, 8, 9)
        assert dogs["assets"] == _ids(e, 0, 1, 2) and out["assets"] == set()
    finally:
        e.client.close()


def test_merge_resumes_after_the_cap(cfg, conn, breaker, clock, tmp_path):
    e = _env(cfg, conn, breaker, clock, tmp_path, album_cap=4)
    try:
        beach, dogs = _merged_env(e)
        e.rules(False)
        job, res = e.rules(True)
        n = 0
        while res.state is JobState.PAUSED:
            assert res.reason is PauseReason.DESTRUCTIVE_CAP
            job, res = e.rules(True, job_id=job)
            n += 1
            assert n < 10
        out = _named(e, "Siftar: Outdoors")
        assert out["assets"] == _ids(e, 0, 1, 2, 3, 5, 7, 8, 9)
        assert beach["assets"] == set() and dogs["assets"] == set()
    finally:
        e.client.close()


def test_large_merge_asks_first(cfg, conn, breaker, clock, tmp_path):
    e = REnv(_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=40))
    try:
        for i in range(40):
            e.score(i, {"sky": 0.9, "beach": 0.8 if i % 2 else 0.1})
        e.dry_then_live()
        e.rules_path.write_text(RULES)
        e.rules_dry_then_live(confirm_large=True)
        e.rules_path.write_text(
            RULES + '\n[[albums]]\nmerge = ["Beach"]\ninto = "Sea"\nallow = true\n'
        )
        e.rules(False)
        w = e.immich.writes
        _, res = e.rules(True)
        assert res.state is JobState.PAUSED and res.reason is PauseReason.CONFIRM_LARGE
        assert e.immich.writes == w
    finally:
        e.client.close()


def test_merge_without_allow_is_refused(aenv):
    aenv.rules_path.write_text(RULES + MERGE.replace("allow = true\n", ""))
    with pytest.raises(SiftarError):
        aenv.rules(False)


# -- adopt -------------------------------------------------------------------


def _adopt(aenv, owner: str | None = None) -> str:
    aid = aenv.immich.user_album([aenv.ids[0], aenv.ids[4]], owner=owner)
    aenv.rules_path.write_text(
        RULES
        + f"""
[[rules]]
title = "Dogs to family"
when = {{ any = ["Animal/Dog"] }}
then = {{ album = "Family" }}

[[albums]]
adopt = "https://photos.example.org/albums/{aid}"
name = "Family"
allow = true
"""
    )
    return aid


def test_adopt_lets_rules_use_your_album_and_undo_lets_go(aenv):
    aid = _adopt(aenv)
    w = aenv.immich.writes
    _, dry = aenv.rules(False)
    assert aenv.immich.writes == w and dry.report["albums_to_adopt"] == 1
    job, live = aenv.rules(True)
    assert live.report["albums_adopted"] == 1
    album = aenv.immich.albums[aid]
    assert album["assets"] == _ids(aenv, 0, 1, 2, 4) and album["albumName"] == CANARY
    row = aenv.conn.execute(
        "SELECT adopted FROM owned WHERE kind = 'album' AND object_id = ?", (aid,)
    ).fetchone()
    assert row["adopted"] == 1
    _, res = _undo(aenv, job)
    assert res.state is JobState.DONE and res.report["albums_let_go"] == 1
    assert album["assets"] == _ids(aenv, 0, 4)  # just what you had in it
    assert (
        aenv.conn.execute("SELECT COUNT(*) FROM owned WHERE object_id = ?", (aid,)).fetchone()[0]
        == 0
    )
    _counts_clean(dry, live, res)


def test_adopt_undo_waits_while_a_later_job_uses_the_album(aenv):
    aid = _adopt(aenv)
    job, _ = aenv.rules_dry_then_live()
    aenv.score(9, {"sky": 0.9, "beach": 0.8, "dog": 0.7})
    aenv.dry_then_live()
    aenv.rules_dry_then_live()  # a later job adds item 9 to the adopted album
    assert aenv.ids[9] in aenv.immich.albums[aid]["assets"]
    _, res = _undo(aenv, job)
    assert res.report["adopt_in_use"] == 1
    assert (
        aenv.conn.execute("SELECT COUNT(*) FROM owned WHERE object_id = ?", (aid,)).fetchone()[0]
        == 1
    )


def test_adopt_refuses_an_album_you_do_not_own(aenv):
    aid = _adopt(aenv, owner="0b0b0b0b-0000-4000-8000-0000000000ff")
    _, res = aenv.rules_dry_then_live()
    assert res.report["adopt_not_yours"] >= 1 and res.report["albums_adopted"] == 0
    assert aenv.immich.albums[aid]["assets"] == _ids(aenv, 0, 4)


# -- duplicates --------------------------------------------------------------


def test_duplicates_stack_once_and_undo(aenv):
    aenv.immich.duplicate_groups = [
        [aenv.ids[0], aenv.ids[2]],
        [aenv.ids[4], aenv.ids[6]],
    ]
    aenv.immich.stack([aenv.ids[6], aenv.ids[7]])  # the user's own stack: group left alone
    aenv.asset(2)["isFavorite"] = True
    aenv.rules_path.write_text(RULES + "\n[duplicates]\nstack = true\n")
    w = aenv.immich.writes
    _, dry = aenv.rules(False)
    assert aenv.immich.writes == w
    assert dry.report["dup_groups"] == 2 and dry.report["dup_stacks_to_make"] == 1
    assert dry.report["dup_already_stacked"] == 1
    job, live = aenv.rules(True)
    assert live.report["dup_stacks_made"] == 1
    mine = [s for s, ids in aenv.immich.stacks.items() if aenv.ids[0] in ids]
    assert len(mine) == 1 and aenv.immich.stacks[mine[0]] == [aenv.ids[2], aenv.ids[0]]
    assert all(not a["isTrashed"] for a in aenv.immich.assets)  # nothing removed
    _, again = aenv.rules_dry_then_live()
    assert again.report["dup_stacks_made"] == 0
    _, res = _undo(aenv, job)
    assert res.report["stacks_taken_apart"] == 1 and mine[0] not in aenv.immich.stacks


def test_duplicates_album_follows_immich(aenv):
    aenv.immich.duplicate_groups = [[aenv.ids[0], aenv.ids[2]]]
    aenv.rules_path.write_text(RULES + '\n[duplicates]\nalbum = "Possible duplicates"\n')
    job, live = aenv.rules_dry_then_live()
    dup = _named(aenv, "Siftar: Possible duplicates")
    assert dup["assets"] == _ids(aenv, 0, 2)
    # You sort it out in Immich: the group is gone, so Siftar takes them back out.
    aenv.immich.duplicate_groups = []
    aenv.rules_dry_then_live()
    assert dup["assets"] == set()
    assert all(not a["isTrashed"] for a in aenv.immich.assets)
    _counts_clean(live)


def test_duplicates_album_undo(aenv):
    aenv.immich.duplicate_groups = [[aenv.ids[0], aenv.ids[2]]]
    aenv.rules_path.write_text(RULES + '\n[duplicates]\nalbum = "Possible duplicates"\n')
    job, _ = aenv.rules_dry_then_live()
    _, res = _undo(aenv, job)
    assert res.state is JobState.DONE
    assert _named(aenv, "Siftar: Possible duplicates")["assets"] == set()


# -- the web page's rules editor ---------------------------------------------


def test_editor_checks_saves_and_keeps_album_cleanups(cfg, conn, tmp_path):
    from test_rules_edit import BEACH, DOGS
    from test_rules_edit import _cfg as ecfg_of

    from siftar.rules import edit

    ecfg = ecfg_of(cfg, tmp_path)
    aid = "4a0b0000-0000-4000-8000-00000000abcd"
    albums = [
        {"rename": "Beach", "to": "Seaside"},
        {"merge": ["Dogs", "Cats"], "into": "Pets", "allow": True},
        {"adopt": f"https://photos.example.org/albums/{aid}", "name": "Family", "allow": True},
        {"rename": "Old", "to": "New", "enabled": False},
    ]
    body = {"rules": [BEACH, DOGS], "albums": albums, "duplicates": {"stack": True}}
    res = edit.check(ecfg, body)
    assert res["ok"], res["problems"]
    assert res["summary"]["album_rules"] == 4 and res["summary"]["album_rules_changed"] == 1
    edit.save(conn, ecfg, {**body, "base": res["version"]})
    back = load_rules(ecfg.rules.file)
    assert [a.kind for a in back.albums] == ["rename", "merge", "adopt", "rename"]
    assert back.albums[2].adopt == aid and back.duplicates.stack is True
    assert "example.org" not in ecfg.rules.file.read_text()  # only the id is kept
    # A save that sends rules only keeps the clean-ups in the file.
    ver = edit.check(ecfg, {"rules": [BEACH]})["version"]
    edit.save(conn, ecfg, {"rules": [BEACH], "base": ver})
    assert len(load_rules(ecfg.rules.file).albums) == 4

    bad = {
        "rules": [BEACH],
        "albums": [
            {"merge": ["A"], "into": "B"},  # no allow
            {"adopt": "nope", "name": "X", "allow": True},
            {"rename": "A", "to": ""},
        ],
        "duplicates": {"stack": True, "album": "D"},
    }
    res = edit.check(ecfg, bad)
    codes = {(p.get("album"), p["code"]) for p in res["problems"]}
    assert (0, "album_allow") in codes and (1, "album_link") in codes
    assert (2, "album_name") in codes and (None, "duplicates_choice") in codes
    assert all(p["code"] in edit.CODES for p in res["problems"])
    loop = edit.check(
        ecfg,
        {"rules": [BEACH], "albums": [{"rename": "A", "to": "B"}, {"rename": "B", "to": "A"}]},
    )
    assert [p["code"] for p in loop["problems"]] == ["album_loop"]


def test_plan_shows_album_gate_counts_only(aenv):
    from siftar.api import views

    _merged_env(aenv)
    job, _ = aenv.rules(False)
    p = views.plan(aenv.conn, aenv.cfg, job)
    gate = next(c for c in p["checks"] if c["name"] == "album_gate")
    assert gate["value"] == 9 and gate["empty"] == 2 and gate["threshold"] == 100
    blob = repr(p)
    assert "Beach" not in blob and "Outdoors" not in blob and CANARY not in blob


@pytest.mark.parametrize("version", [(2, 5, 0), (3, 3, 5), (4, 0, 0)])
def test_album_owner_is_read_from_every_immich_version(aenv, version):
    aenv.immich.version = version
    mine = aenv.immich.user_album([aenv.ids[0]])
    other = "0b0b0b0b-0000-4000-8000-000000000002"
    theirs = aenv.immich.user_album([aenv.ids[0]], owner=other)
    assert aenv.client.album_owner(mine) == MockImmich.OWNER_ID
    assert aenv.client.album_owner(theirs) == other
