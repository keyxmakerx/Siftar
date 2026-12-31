"""Transfers: Siftar's tags on the copies, picking by any tag, and waiting for tagging."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient
from test_transfer import AUTH, KEY, run, spec, two  # noqa: F401 - a fixture

from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import tx
from siftar.failures import AssetFault, ErrorCode
from siftar.immich.client import ImmichClient
from siftar.instances import ensure_row
from siftar.jobs import JobKind, JobMode, JobState, create_job
from siftar.leave import store as leave
from siftar.ledger import Action, Change, record
from siftar.tagging import safety
from siftar.transfer import TransferSpec
from siftar.transfer.tags import put_on
from siftar.undo import run_undo
from siftar.worker import claim

SKY, SEA = "Siftar/Scene/Sky", "Siftar/Scene/Sky/Sea"
CAT, OWN = "Siftar/Animal/Cat", "Mine/Own"


def put(mock, asset_id, *paths):
    for t in mock._upsert(list(paths)):
        mock._by_id[asset_id]["tags"].append(dict(t))


def take(mock, asset_id, path):
    a = mock._by_id[asset_id]
    a["tags"] = [t for t in a["tags"] if t["value"] != path]


def copy_of(conn, src_id):
    row = conn.execute(
        "SELECT target_asset FROM transfers WHERE source_asset = ? ORDER BY job_id DESC", (src_id,)
    ).fetchone()
    return row[0]


def both(two, clock, sp, **kw):  # noqa: F811
    c2, conn, _, _, client = two
    _, dry = run(c2, conn, client, sp, clock)
    job, res = run(c2, conn, client, sp, clock, live=True, **kw)
    assert dry.state is res.state is JobState.DONE
    for k in ("tags_added", "tags_removed", "picked"):
        assert dry.report[k] == res.report[k], k  # the dry run told the truth
    return job, res.report


def test_spec_keeps_old_versions_and_round_trips():
    old = spec()
    assert old.version() == spec(match="all", carry=None).version()
    assert "carry" not in old.params() and "match" not in old.params()
    for kw in (
        {"carry": "all"},
        {"carry": ["Scene/Sky", "A/B"]},
        {"tags": ["A/B"], "match": "any"},
    ):
        sp = spec(**kw)
        assert TransferSpec.from_job("backup", sp.params()) == sp
        assert sp.version() != old.version()
    for bad in ([], "some", ["nofamily"]):
        with pytest.raises(ValidationError):
            spec(carry=bad)


def test_copies_get_siftars_tags_and_undo_takes_them_off(two, clock):  # noqa: F811
    c2, conn, src, dst, client = two
    a, b = src.asset_ids()[0], src.asset_ids()[1]  # the target already holds a
    put(src, a, SKY)
    put(src, b, CAT, SEA, OWN)
    there = "d0000000-0000-4000-8000-000000000001"
    put(dst, there, OWN)
    job, r = both(two, clock, spec(carry="all"))
    assert r["tags_added"] == 3
    assert dst.tag_values(there) == {SKY, OWN}
    assert dst.tag_values(copy_of(conn, b)) == {CAT, SEA}  # not the operator's own
    assert src.writes == 0
    run_undo(conn, c2, "backup", client("backup"), job, live=True, sleep=clock.sleep, clock=clock)
    assert dst.tag_values(there) == {OWN}


def test_only_the_tags_picked(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    b = src.asset_ids()[1]
    put(src, b, CAT, SEA)
    both(two, clock, spec(carry=["Scene/Sky"]))
    assert dst.tag_values(copy_of(conn, b)) == {SEA}  # below the one picked


def test_nothing_is_carried_unless_asked(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    put(src, src.asset_ids()[1], SKY)
    both(two, clock, spec())
    assert dst.tag_values(copy_of(conn, src.asset_ids()[1])) == set()


def test_running_again_follows_the_tags(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    ids = src.asset_ids()
    for i in ids[:3]:
        put(src, i, SKY, CAT)
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky"], carry="all")
    both(two, clock, sp)
    copies = [copy_of(conn, i) for i in ids[:3]]
    take(src, ids[1], CAT)  # still picked
    put(src, ids[1], "Siftar/Scene/New")
    take(src, ids[2], SKY)  # no longer picked
    put(dst, copies[2], "Theirs/Tag")
    _, r = both(two, clock, sp)
    assert (r["picked"], r["tags_added"], r["tags_removed"]) == (2, 1, 2)
    assert dst.tag_values(copies[1]) == {SKY, "Siftar/Scene/New"}
    assert dst.tag_values(copies[2]) == {CAT, "Theirs/Tag"}
    assert not dst._by_id[copies[2]]["isTrashed"]  # the copy stays
    _, r = both(two, clock, sp)
    assert not r["tags_added"] and not r["tags_removed"]


def test_deleting_the_tag_takes_it_off_the_copies(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    b = src.asset_ids()[1]
    put(src, b, SKY, CAT)
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky"], carry="all")
    both(two, clock, sp)
    take(src, b, SKY)
    src.tags = {k: v for k, v in src.tags.items() if v["value"] != SKY}
    _, r = both(two, clock, sp)
    assert r["tags_removed"] == 1 and dst.tag_values(copy_of(conn, b)) == {CAT}


def test_what_they_did_on_the_target_wins(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    b, c = src.asset_ids()[1:3]
    put(src, b, SKY)
    put(src, c, SKY)
    both(two, clock, spec())
    put(dst, copy_of(conn, c), SKY)  # their own
    both(two, clock, spec(carry="all"))
    take(dst, copy_of(conn, b), SKY)  # they took it off
    take(src, c, SKY)
    both(two, clock, spec(carry="all"))
    assert dst.tag_values(copy_of(conn, b)) == set()
    assert dst.tag_values(copy_of(conn, c)) == {SKY}


def test_safety_and_leave_alone(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    b, c = src.asset_ids()[1:3]
    for i in (b, c):
        put(src, i, SKY, CAT)
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky"], carry="all")
    both(two, clock, sp)
    held = copy_of(conn, b)
    with tx(conn):
        safety.hold(conn, "main", b, "test")
    put(src, c, OWN)
    leave.add(conn, "main", leave.Kind.TAG, OWN, "Siftar")
    take(src, c, CAT)
    run(two[0], conn, two[4], sp, clock)
    run(two[0], conn, two[4], sp, clock, live=True)
    assert dst.tag_values(held) == set()  # stopped: loses what a transfer gave it
    assert dst.tag_values(copy_of(conn, c)) == {SKY, CAT}  # left alone: stays as it is


def test_an_original_that_is_gone_changes_nothing(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    b = src.asset_ids()[1]
    put(src, b, SKY)
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky"], carry="all")
    both(two, clock, sp)
    copy = copy_of(conn, b)
    src.assets = [a for a in src.assets if a["id"] != b]
    del src._by_id[b]
    _, r = both(two, clock, sp)
    assert not r["assets_failed"] and dst.tag_values(copy) == {SKY}


def test_move_brings_tags_along(two, clock):  # noqa: F811
    _, conn, src, dst, _ = two
    b = src.asset_ids()[1]
    put(src, b, SKY)
    both(two, clock, spec(carry="all", mode="move"))
    assert dst.tag_values(copy_of(conn, b)) == {SKY} and src._by_id[b]["isTrashed"]
    _, r = both(two, clock, spec(carry="all"))
    assert not r["tags_removed"]


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_any_of_the_tags_counts_each_item_once(two, clock, mode):  # noqa: F811
    _, conn, src, dst, _ = two
    ids = src.asset_ids()
    for i in ids[:5]:
        put(src, i, SEA)
    for i in ids[3:]:
        put(src, i, CAT)
    kw = {"source": "main", "target": "backup", "mode": mode}
    tags = ["Scene/Sky", "Animal/Cat", "Not/There"]
    _, r = both(two, clock, TransferSpec(**kw, tags=tags, match="any"))
    assert r["picked"] == 6 and r["copied"] == 5  # one was there already
    assert r["tags_not_on_source"] == 1


def test_a_transfer_that_uses_tags_waits_for_tagging(two):  # noqa: F811
    _, conn, *_ = two
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky"])

    with tx(conn):
        ensure_row(conn, "main")
        ensure_row(conn, "backup")

    def queue(kind, instance, params=None):
        return create_job(conn, kind, JobMode.DRY_RUN, instance=instance, params=params or {})

    tagged = queue(JobKind.TRANSFER, "backup", sp.params())
    carried = queue(JobKind.TRANSFER, "backup", spec(carry="all").params())
    plain = queue(JobKind.TRANSFER, "backup", spec().params())
    look = queue(JobKind.SCORE, "main", {"model": "m"})
    order = []
    while (row := claim(conn)) is not None:
        order.append(row["id"])
        with tx(conn):
            conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (row["id"],))
    assert order == [plain, look, tagged, carried]
    # Paused tagging, or tagging on another server, holds nothing up.
    paused = queue(JobKind.TAG, "main")
    with tx(conn):
        conn.execute("UPDATE jobs SET state = 'paused' WHERE id = ?", (paused,))
    first = queue(JobKind.TRANSFER, "backup", sp.params())
    queue(JobKind.SCORE, "backup", {"model": "m"})
    assert claim(conn)["id"] == first


def test_the_page_starts_one_and_reads_it_back(two):  # noqa: F811
    http = TestClient(create_app(two[0], admin_key=KEY))
    body = {"kind": "transfer", "source": "main", "instance": "backup", "tags": ["A/B", "C/D"]}

    def start(**kw):
        r = http.post("/api/jobs", headers=AUTH, json={**body, **kw})
        assert r.status_code < 300, r.text
        listed = http.get("/api/jobs", headers=AUTH).json()["jobs"]
        return next(j for j in listed if j["id"] == r.json()["job"])

    j = start(match="any", carry=["C/D"])
    assert j["picked_any"] is True and j["carried_tags"] == ["C/D"]
    j = start(carry="all")
    assert j["picked_any"] is False and j["carried_tags"] == "all"
    assert start()["carried_tags"] is None
    bad = {"kind": "inventory", "instance": "main", "carry": "all"}
    assert http.post("/api/jobs", headers=AUTH, json=bad).status_code == 422
    params = two[1].execute("SELECT params FROM jobs ORDER BY id LIMIT 1").fetchone()[0]
    assert json.loads(params)["match"] == "any"


def go_on(conn, job, cursor=None):
    """Put a paused or done job back to running, as Continue does."""
    with tx(conn):
        conn.execute("UPDATE jobs SET state = 'running', pause_reason = NULL WHERE id = ?", (job,))
        if cursor is not None:
            conn.execute("UPDATE jobs SET cursor = ? WHERE id = ?", (cursor, job))


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_a_pause_before_the_tags_loses_none(two, clock, mode):  # noqa: F811
    c2, conn, src, dst, client = two
    ids = src.asset_ids()[:4]
    for i in ids:
        put(src, i, SKY)
    # A second file the target has already, so there is a "linked" one either way.
    there = dict(src._by_id[ids[1]], tags=[], _data=src.original_bytes(ids[1]))
    dst.assets.append({**there, "id": "d0000000-0000-4000-8000-000000000002"})
    dst._by_id = {a["id"]: a for a in dst.assets}
    raw = c2.model_dump(mode="json")
    raw["rails"]["max_writes_per_run"] = 1
    small = Config.model_validate(raw)
    sp = spec(carry="all", mode=mode, into="Album")
    run(c2, conn, client, sp, clock)
    job, res = run(small, conn, client, sp, clock, live=True)
    pauses = 0
    while res.state is JobState.PAUSED and pauses < 20:
        pauses += 1
        go_on(conn, job)
        _, res = run(small, conn, client, sp, clock, live=True, job_id=job)
    assert pauses and res.state is JobState.DONE
    assert all(dst.tag_values(copy_of(conn, i)) == {SKY} for i in ids)
    assert all(src._by_id[i]["isTrashed"] is (mode == "move") for i in ids)


def test_an_original_stays_until_its_copy_has_the_tags(two, clock, monkeypatch):  # noqa: F811
    c2, conn, src, dst, client = two
    ids = src.asset_ids()[:4]
    for i in ids:
        put(src, i, SKY)
    sp = spec(carry="all", mode="move")
    run(c2, conn, client, sp, clock)
    real, failed = ImmichClient.add_tags, set()

    def once(self, asset_id, tags):
        if asset_id not in failed:
            failed.add(asset_id)
            raise AssetFault(ErrorCode.HTTP_4XX)
        return real(self, asset_id, tags)

    monkeypatch.setattr(ImmichClient, "add_tags", once)
    run(c2, conn, client, sp, clock, live=True)
    assert failed
    for i in ids:
        if src._by_id[i]["isTrashed"]:
            assert dst.tag_values(copy_of(conn, i)) == {SKY}


def test_tags_from_another_source_are_left_alone(two, clock):  # noqa: F811
    """Two servers can hold the same file, each with tags of its own."""
    _, conn, src, dst, _ = two
    b = src.asset_ids()[1]
    put(src, b, SKY)
    both(two, clock, spec(carry="all"))
    copy = copy_of(conn, b)
    tag = dst.tag_id(SKY)
    assert put_on(conn, "backup", copy, "main") == {tag}
    with tx(conn):  # as if the transfer had come from another server
        conn.execute(
            "UPDATE jobs SET params = json_set(params, '$.source', 'other') WHERE kind = 'transfer'"
        )
    assert put_on(conn, "backup", copy, "main") == set()
    take(src, b, SKY)
    _, r = both(two, clock, spec(carry="all"))
    assert not r["tags_removed"] and dst.tag_values(copy) == {SKY}


@pytest.mark.parametrize("how", ["held", "scores"])
def test_undo_puts_no_tag_back_if_the_original_is_stopped(two, clock, how, monkeypatch):  # noqa: F811
    c2, conn, src, dst, client = two
    b = src.asset_ids()[1]
    put(src, b, SKY)
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky"], carry="all")
    both(two, clock, sp)
    copy = copy_of(conn, b)
    if how == "held":
        with tx(conn):
            safety.hold(conn, "main", b, "test")
    else:
        for mod in ("siftar.transfer.tags", "siftar.undo"):
            monkeypatch.setattr(f"{mod}.safety_flagged", lambda _, i, a: (i, a) == ("main", b))
    run(c2, conn, client, sp, clock)
    job, _ = run(c2, conn, client, sp, clock, live=True)
    assert dst.tag_values(copy) == set()
    kw = {"others": {"main": client("main")}, "sleep": clock.sleep, "clock": clock}
    _, res = run_undo(conn, c2, "backup", client("backup"), job, live=True, **kw)
    assert dst.tag_values(copy) == set() and res.report["tags_kept_off_for_safety"] == 1


@pytest.mark.parametrize(
    ("off", "on", "kind"),
    [
        (Action.YOU_TAG_REMOVE, Action.YOU_TAG_ADD, JobKind.FIX),
        (Action.AI_TAG_REMOVE, Action.AI_TAG_ADD, JobKind.AI_CHANGE),
    ],
)
def test_a_tag_put_back_on_the_copy_stays(two, clock, off, on, kind):  # noqa: F811
    _, conn, src, dst, _ = two
    b = src.asset_ids()[1]
    put(src, b, SKY)
    both(two, clock, spec(carry="all"))
    copy, tag = copy_of(conn, b), dst.tag_id(SKY)
    job = create_job(conn, kind, JobMode.LIVE, instance="backup")
    with tx(conn):
        record(conn, job, 0, Change("backup", copy, off, tag, before=True, after=False))
        record(conn, job, 0, Change("backup", copy, on, tag, before=False, after=True))
    take(src, b, SKY)
    both(two, clock, spec(carry="all"))
    assert dst.tag_values(copy) == {SKY}
    with tx(conn):  # the child-safety check comes before that
        safety.hold(conn, "main", b, "test")
    both(two, clock, spec(carry="all"))
    assert dst.tag_values(copy) == set()


@pytest.mark.parametrize("cursor", ["0:", "0.1:"])
def test_a_tag_that_goes_away_during_a_pause(two, clock, cursor):  # noqa: F811
    c2, conn, src, dst, client = two
    ids = src.asset_ids()
    for i in ids[:3]:
        put(src, i, SKY)
    for i in ids[3:]:
        put(src, i, CAT)
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky", "Animal/Cat"], match="any")
    run(c2, conn, client, sp, clock)
    job, _ = run(c2, conn, client, sp, clock, live=True)
    with tx(conn):
        conn.execute("DELETE FROM transfers WHERE job_id = ?", (job,))
    go_on(conn, job, cursor)
    src.tags = {k: v for k, v in src.tags.items() if v["value"] != SKY}
    _, res = run(c2, conn, client, sp, clock, live=True, job_id=job)
    assert res.state is JobState.DONE
    done = {
        r[0] for r in conn.execute("SELECT source_asset FROM transfers WHERE job_id = ?", (job,))
    }
    assert done == set(ids[3:])


def test_a_tag_that_appears_during_a_pause(two, clock):  # noqa: F811
    """Its search was passed over, so what has it is found by its other tag."""
    c2, conn, src, _, client = two
    ids = src.asset_ids()
    for i in ids[:3]:
        put(src, i, CAT)
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky", "Animal/Cat"], match="any")
    run(c2, conn, client, sp, clock)
    job, _ = run(c2, conn, client, sp, clock, live=True)
    with tx(conn):
        conn.execute("DELETE FROM transfers WHERE job_id = ?", (job,))
    for i in ids[:3]:
        put(src, i, SKY)
    go_on(conn, job, "1:")
    run(c2, conn, client, sp, clock, live=True, job_id=job)
    done = {
        r[0] for r in conn.execute("SELECT source_asset FROM transfers WHERE job_id = ?", (job,))
    }
    assert done == set(ids[:3])
