"""Rules that stack bursts: taken close together, favourite on top, undo."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_rules import REnv
from test_tagging import _cfg

from siftar.db import tx
from siftar.jobs import JobState
from siftar.rules.model import Rules
from siftar.testing.mock_immich import MockImmich
from siftar.undo import run_undo

STACK_RULES = """
stack_within_s = 5

[[rules]]
title = "Beach bursts"
when = { all = ["Scene/Beach"] }
then = { stack = true }
"""

# Seconds after the first shot, for the beach items (odd indexes).
TAKEN = {1: 0, 3: 2, 5: 4, 7: 100, 9: 103}
T0 = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)


@pytest.fixture
def senv(cfg, conn, breaker, clock, tmp_path):
    e = REnv(_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=10))
    for i in range(10):
        e.score(i, {"sky": 0.9, "beach": 0.8 if i % 2 else 0.1})
    e.dry_then_live()  # Siftar tags: Sky on all, Beach on odd
    e.rules_path.write_text(STACK_RULES)
    with tx(conn):
        for i, s in TAKEN.items():
            conn.execute(
                "UPDATE assets SET taken_at = ? WHERE asset_id = ?",
                ((T0 + timedelta(seconds=s)).isoformat(), e.ids[i]),
            )
    e.asset(3)["isFavorite"] = True  # goes on top of its stack
    e.immich.stack([e.ids[8], e.ids[9]])  # the user's own stack: left alone
    yield e
    e.client.close()


def test_inventory_keeps_when_items_were_taken(senv):
    rows = senv.conn.execute("SELECT COUNT(*) FROM assets WHERE taken_at IS NOT NULL")
    assert rows.fetchone()[0] == 10


def test_stack_rule_checks():
    ok = {"title": "x", "when": {"all": ["A/B"]}, "then": {"stack": True, "album": "X"}}
    Rules.model_validate({"rules": [ok]})
    with pytest.raises(ValueError):
        Rules.model_validate({"rules": [{**ok, "then": {"stack": True, "trash": True}}]})
    with pytest.raises(ValueError):
        Rules.model_validate({"stack_within_s": 0, "rules": [ok]})


def test_dry_run_counts_bursts(senv):
    w = senv.immich.writes
    _, res = senv.rules(False)
    c = res.report.counts()
    assert senv.immich.writes == w
    assert c["stacks_to_make"] == 1 and c["items_to_stack"] == 3
    assert c["stack_already_stacked"] == 1 and c["stacks_skipped"] == 1


def test_live_stacks_once_and_undo_takes_apart(senv):
    senv.rules(False)
    job, res = senv.rules(True)
    assert res.state is JobState.DONE and res.report["stacks_made"] == 1
    mine = [s for s, ids in senv.immich.stacks.items() if senv.ids[1] in ids]
    assert len(mine) == 1
    sid = mine[0]
    assert senv.immich.stacks[sid] == [senv.ids[3], senv.ids[1], senv.ids[5]]

    # The user takes it apart: later runs leave it apart.
    senv.immich.unstack(sid)
    senv.rules(False)
    _, again = senv.rules(True)
    assert again.report.counts().get("stacks_made", 0) == 0
    assert len(senv.immich.stacks) == 1  # only the user's own

    _, und = run_undo(senv.conn, senv.cfg, "main", senv.client, job, live=True)
    assert und.state is JobState.DONE and und.report["already_right"] >= 1


def test_undo_leaves_a_stack_the_user_changed(senv):
    senv.rules(False)
    job, _ = senv.rules(True)
    sid = next(s for s, ids in senv.immich.stacks.items() if senv.ids[1] in ids)
    _, dry = run_undo(senv.conn, senv.cfg, "main", senv.client, job)
    assert dry.report["stacks_taken_apart"] == 1
    senv.immich.stacks[sid].remove(senv.ids[5])  # the user took one out
    _, und = run_undo(senv.conn, senv.cfg, "main", senv.client, job, live=True)
    assert und.report["stacks_changed_by_you"] == 1 and sid in senv.immich.stacks

    senv.immich.stacks[sid].append(senv.ids[5])  # back as Siftar made it
    _, und = run_undo(senv.conn, senv.cfg, "main", senv.client, job, live=True)
    assert und.report["stacks_taken_apart"] == 1 and sid not in senv.immich.stacks
    assert senv.immich._by_id[senv.ids[1]]["stack"] is None
