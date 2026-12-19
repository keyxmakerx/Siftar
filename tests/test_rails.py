import pytest

from sifter.db import kv_set
from sifter.rails import (
    KillSwitch,
    PauseReason,
    RailTripped,
    SameTagStop,
    WriteBudget,
    WriteLimits,
    check_shift,
    shift_ratio,
)


def test_kill_switch_sources(data_dir, conn, monkeypatch):
    ks = KillSwitch(data_dir, conn)
    assert not ks.engaged()
    (data_dir / "PAUSE").touch()
    assert ks.engaged()
    (data_dir / "PAUSE").unlink()
    monkeypatch.setenv("SIFTER_PAUSE", "1")
    assert ks.engaged()
    monkeypatch.delenv("SIFTER_PAUSE")
    kv_set(conn, "pause", "1")
    with pytest.raises(RailTripped) as e:
        ks.check()
    assert e.value.reason is PauseReason.KILL_SWITCH


def test_write_budget_rate_and_cap(clock):
    b = WriteBudget(WriteLimits(per_minute=3, per_run=5), clock=clock, sleep=clock.sleep)
    for _ in range(3):
        b.acquire()
    t0 = clock()
    b.acquire()  # must wait for the window
    assert clock() - t0 >= 59
    b.acquire()
    with pytest.raises(RailTripped) as e:
        b.acquire()
    assert e.value.reason is PauseReason.RUN_CAP
    assert b.clamp_tags(40) == 25


def test_same_tag_stop():
    s = SameTagStop(ratio=0.9, min_assets=10)
    for _ in range(9):
        s.observe(["t1"])
    with pytest.raises(RailTripped) as e:
        s.observe(["t1"])
    assert e.value.reason is PauseReason.SAME_TAG


def test_same_tag_stop_ok_when_varied():
    s = SameTagStop(ratio=0.9, min_assets=10)
    for i in range(50):
        s.observe([f"t{i % 3}"])


def test_shift():
    before = {"a": {"x", "y"}, "b": {"x"}}
    assert shift_ratio(before, before) == 0
    assert shift_ratio({}, {"a": {"x"}}) == 0
    after = {"a": {"x"}, "b": {"z"}}
    assert shift_ratio(before, after) == 1.0  # y removed, x->z is 2 changes, over 3
    with pytest.raises(RailTripped):
        check_shift(before, after, 0.3)
