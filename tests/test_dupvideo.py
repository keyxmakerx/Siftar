"""Duplicate videos Immich misses: fingerprints and copies, which videos are
read, the groups, what the operator says about them, the duplicates rule that
goes by it, and what is kept.

The videos are generated: bright dots that wander over a dark ground, a
different way for each "film". Copies of them are made here with ffmpeg.
"""

from __future__ import annotations

import datetime as dt
import functools
import inspect
import itertools
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx
import numpy as np
import pytest
from starlette.testclient import TestClient
from test_check import ADMIN, AUTH, MAPPING, SEES, install

from siftar import autorules, carry_on, worker
from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.dupvideo import compare, prints, store
from siftar.dupvideo import job as djob
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import (
    JobKind,
    JobMode,
    JobRunner,
    JobState,
    RunnerLimits,
    ask_stop,
    create_job,
    job_row,
)
from siftar.leave import store as leave
from siftar.rails import PauseReason
from siftar.rules.job import DUPLICATES, run_version
from siftar.scoring import video
from siftar.tagging import safety, scores
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.undo import run_undo

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE, W, H = 25, 192, 144
STACK = "[duplicates]\nstack = true\n"
ALBUM = '[duplicates]\nalbum = "Twice"\n'


def _wander(rng: np.random.Generator, n: int) -> np.ndarray:
    """A smooth path from 0 to 1 that never repeats itself."""
    knots = rng.uniform(0.05, 0.95, n // 15 + 3)
    x = np.arange(n) / 15
    i = x.astype(int)
    f = (1 - np.cos((x - i) * np.pi)) / 2
    return knots[i] * (1 - f) + knots[i + 1] * f


RAW = ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}", "-r", str(RATE)]


def dots(seed: int, seconds: float = 8.0) -> bytes:
    """The frames of a film: dots wandering about."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    y, x = np.mgrid[0:H, 0:W]
    frames = np.full((n, H, W), 30.0, np.float32)
    for size in (14, 18, 24):
        px, py = _wander(rng, n) * W, _wander(rng, n) * H
        for i in range(n):
            frames[i] += 180 * np.exp(-((x - px[i]) ** 2 + (y - py[i]) ** 2) / (2 * size**2))
    return frames.clip(0, 255).astype(np.uint8).tobytes()


@functools.cache
def film(seed: int, seconds: float = 8.0) -> bytes:
    """An mp4 of one, as a camera would save it."""
    return _ffmpeg(dots(seed, seconds), RAW, ["-crf", "16", "-g", "25"])


def _ffmpeg(data: bytes, before: list[str], after: list[str]) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        a, b = Path(tmp) / "a", Path(tmp) / "b.mp4"
        a.write_bytes(data)
        args = ["ffmpeg", "-v", "error", *before, "-i", str(a), "-c:v", "libx264", *after]
        args += ["-pix_fmt", "yuv420p", "-metadata", f"title={CANARY}", str(b)]
        subprocess.run(args, check=True)
        return b.read_bytes()


@functools.cache
def copy(seed: int, *how: str) -> bytes:
    return _ffmpeg(film(seed), [], list(how))


SMALL = ("-vf", "scale=96:72", "-crf", "34")
CUT = ("-ss", "1.4", "-crf", "30")


def loop(seconds: int = 12) -> bytes:
    """The same second over and over."""
    return _ffmpeg(film(9, 1.0), ["-stream_loop", str(seconds - 1)], [])


def read(data: bytes) -> compare.Video:
    ff, probe = video.ffmpeg_paths()
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "v"
        p.write_bytes(data)
        length = video.duration(probe, p, 30)
        return compare.Video(length, prints.read(ff, p, length, timeout=30))


# -- fingerprints --------------------------------------------------------------------------


def found(*videos: compare.Video) -> set[tuple[int, int]]:
    return {(min(p), max(p)) for p in compare.pairs(list(videos))[0]}


def test_copies_are_found_and_other_films_are_not():
    vs = [
        read(film(1)),
        read(copy(1, *SMALL)),
        read(copy(1, *CUT)),
        read(copy(1, "-r", "15", "-crf", "30")),
        read(copy(1, "-t", "6.5", "-crf", "30")),
        read(film(2)),
        read(copy(2, *SMALL)),
        read(film(3)),
    ]
    assert found(*vs) == {*itertools.combinations(range(5), 2), (5, 6)} - {(2, 4)}


def test_a_fingerprint_is_kept_as_it_is():
    p = read(film(1)).print
    q = prints.unpack(p.pack())
    assert len(p.pack()) == 5 + 46 * len(p.at)
    for k in ("at", "motion", "moved", "contrast", "shape"):
        assert np.array_equal(getattr(p, k), getattr(q, k)), k


def test_movement_that_repeats_is_never_offered():
    vs = [read(loop(12)), read(_ffmpeg(loop(12), [], list(SMALL))), read(film(1))]
    pairs, loops = compare.pairs(vs)
    assert not pairs and loops == {0, 1}


def test_nothing_moves_nothing_found():
    flat = _ffmpeg(film(1), [], ["-vf", "drawbox=c=gray:t=fill"])
    assert found(read(flat), read(flat)) == set()


def test_every_video_of_a_group_matches_its_longest():
    never = lambda a, b: False  # noqa: E731
    # 0 is like 1, 1 like 2, but 0 isn't like 2: no chain.
    assert compare.groups([10, 9, 8], [(0, 1), (1, 2)], never) == [[0, 1]]
    assert compare.groups([10, 9, 8], [(0, 1), (0, 2)], never) == [[0, 1, 2]]
    # Two that are not the same are never in one group.
    got = compare.groups([10, 9, 8], [(0, 1), (0, 2)], lambda a, b: {a, b} == {1, 2})
    assert len(got) == 1 and len(got[0]) == 2 and got[0][0] == 0


# -- a small library ---------------------------------------------------------------------------

A, A_SMALL, A_CUT, B, B_SMALL, C, SHORT = range(7)


class Env:
    def __init__(self, cfg, conn, breaker, clock, tmp_path, version=(2, 5, 0)) -> None:  # noqa: ANN001
        self.held = tmp_path / "ram"
        self.held.mkdir()
        self.rules_file = tmp_path / "rules.toml"
        raw = cfg.model_dump(mode="json")
        raw["models"] = {"dir": str(tmp_path / "models")}
        raw["tagging"] = {"mapping": str(tmp_path / "mapping.toml")}
        raw["rules"] = {"file": str(self.rules_file), "allow_trash": True}
        raw["rails"]["large_change_ratio"] = 1.0
        raw["video"]["tmp_dir"] = str(self.held)
        raw["siftar"]["batch_size"] = 2
        self.cfg = Config.model_validate(raw)
        self.cfg.tagging.mapping.write_text(MAPPING)
        self.conn, self.breaker, self.clock = conn, breaker, clock
        install(self.cfg.models.dir, SEES, ["beach", "sky", "child"])
        self.immich = MockImmich(n_images=2, n_videos=7, version=version)
        self.ids = self.immich.asset_ids()[2:]
        films = [film(1), copy(1, *SMALL), copy(1, *CUT), film(2), copy(2, *SMALL), film(3)]
        for i, data in enumerate([*films, film(4, 2.0)]):
            self.put(i, data, 8.0 if i != A_CUT else 6.6)
        self.long(SHORT, 2.0)
        with tx(conn):
            conn.execute(
                "INSERT INTO models(name, version, files, source, status, updated_at)"
                " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
                (SEES, utcnow()),
            )
        self.see()
        self.web = TestClient(create_app(self.cfg, admin_key=ADMIN), headers=AUTH)

    def put(self, i: int, data: bytes, length: float) -> None:
        self.immich.videos[self.ids[i]] = data
        self.long(i, length)
        size = {"exifImageWidth": 100 + 10 * (i == B_SMALL), "exifImageHeight": 100}
        self.asset(i)["exifInfo"] |= size

    def long(self, i: int, s: float) -> None:
        old = self.immich.version[0] < 3
        self.asset(i)["duration"] = f"0:00:{s:08.5f}" if old else int(s * 1000)

    def asset(self, i: int) -> dict:
        return self.immich._by_id[self.ids[i]]

    def factory(self, cfg, name):  # noqa: ANN001, ANN201
        return make_client(
            cfg, cfg.instance(name), breaker=self.breaker, transport=self.immich.transport
        )

    def see(self, sc: dict | None = None) -> None:
        """A library check, and the model looks at everything."""
        with self.factory(self.cfg, "main") as c:
            run_inventory(self.conn, self.cfg, "main", c, sleep=self.clock.sleep, clock=self.clock)
        with tx(self.conn):
            for a in self.immich.asset_ids():
                scores.put(self.conn, "main", a, SEES, "1.0.0", sc or {"sky": 0.1, "child": 0.0})

    def work(self) -> dict:
        jid = worker.run_one(
            self.conn,
            self.cfg,
            client_factory=self.factory,
            sleep=self.clock.sleep,
            clock=self.clock,
        )
        return dict(job_row(self.conn, jid))

    def step(self, step: str) -> dict:
        store.start(self.conn, self.cfg, "main", step)
        return self.work()

    def find(self) -> dict:
        """Both steps. The counts of the second."""
        assert self.step(store.LIST)["state"] == "done"
        row = self.step(store.READ)
        assert row["state"] == "done"
        return json.loads(row["counters"])

    def view(self) -> dict:
        return self.web.get("/api/dup-videos?instance=main").json()

    def groups(self, state: str = store.OPEN) -> list[set[int]]:
        return [
            {self.ids.index(r["asset_id"]) for r in store.items(self.conn, g)}
            for g in store.group_ids(self.conn, "main", state)
        ]

    def gid(self, *members: int, state: str = store.OPEN) -> int:
        at = self.groups(state).index(set(members))
        return store.group_ids(self.conn, "main", state)[at]

    def post(self, path: str, **body) -> httpx.Response:  # noqa: ANN003
        return self.web.post(f"/api/dup-videos{path}", json=body)

    def same(self, *members: int) -> None:
        assert self.post(f"/{self.gid(*members)}/same").status_code == 200

    def rules(self, mode: str, **body) -> dict:  # noqa: ANN003
        """A rules run over the library, started as the page does."""
        if mode == "dry":
            self.dry = self.web.post(
                "/api/jobs", json={"kind": "rules", "instance": "main"}
            ).json()["job"]
        else:
            r = self.web.post(f"/api/jobs/{self.dry}/write", json=body)
            assert r.status_code == 201, r.json()
        row = self.work()
        assert row["kind"] == "reorganize"
        return row | {"counts": json.loads(row["counters"])}

    def undo(self, job: int) -> None:
        with self.factory(self.cfg, "main") as c:
            for live in (False, True):
                _, res = run_undo(
                    self.conn,
                    self.cfg,
                    "main",
                    c,
                    job,
                    live=live,
                    sleep=self.clock.sleep,
                    clock=self.clock,
                )
                assert res.state is JobState.DONE

    def stacks(self) -> list[list[int]]:
        return sorted([self.ids.index(a) for a in s] for s in self.immich.stacks.values())

    def album(self) -> set[int]:
        for a in self.immich.albums.values():
            if a["albumName"] == "Siftar: Twice":
                return {self.ids.index(x) for x in a["assets"]}
        return set()


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    return Env(cfg, conn, breaker, clock, tmp_path)


# -- searching ---------------------------------------------------------------------------------


@pytest.mark.parametrize("version", [(2, 5, 0), (3, 0, 0), (4, 0, 0)])
def test_the_two_steps_find_the_copies_and_write_nothing(
    cfg, conn, breaker, clock, tmp_path, version
):
    env = Env(cfg, conn, breaker, clock, tmp_path, version)
    asked = []
    env.immich.hook = lambda r: asked.append(r.url.path)
    row = env.step(store.LIST)
    c = json.loads(row["counters"])
    assert row["mode"] == "dry_run" and c["videos_listed"] == 6 and c["videos_too_short"] == 1
    assert not any("playback" in p for p in asked)  # only the list so far
    s = env.view()["search"]
    assert s["state"] == "listed" and (s["videos"], s["fetch"], s["unsized"]) == (6, 6, 0)
    assert s["bytes"] == sum(len(env.immich.videos[env.ids[i]]) for i in range(6))
    c = json.loads(env.step(store.READ)["counters"])
    assert c["videos_read"] == c["videos_compared"] == 6 and c["dup_video_groups"] == 2
    assert env.groups() == [{A, A_SMALL, A_CUT}, {B, B_SMALL}]
    assert env.immich.writes == 0 and not list(env.held.iterdir())
    # A second search reads nothing again.
    env.step(store.LIST)
    assert env.view()["search"]["fetch"] == 0
    assert "videos_read" not in json.loads(env.step(store.READ)["counters"])
    assert len(env.groups()) == 2


def test_no_length_or_size_from_immich(env):
    env.asset(A)["duration"] = None
    env.asset(B)["duration"] = "nonsense"
    for i in range(6):
        env.immich._fill(env.asset(i))
        env.asset(i)["exifInfo"]["fileSizeInByte"] = None
    c = json.loads(env.step(store.LIST)["counters"])
    assert c["videos_without_length"] == 2 and c["videos_listed"] == 4
    s = env.view()["search"]
    assert s["bytes"] == 0 and s["unsized"] == s["fetch"] == 4
    env.step(store.READ)
    assert env.groups() == [{A_SMALL, A_CUT}]
    v = env.view()["open"][0]["videos"]
    assert all(x["size"] is None and x["length"] > 6 for x in v)


STOPS = {
    "held": lambda e, a: safety.hold(e.conn, "main", a, "text"),
    "flagged": lambda e, a: scores.put(e.conn, "main", a, "another", "1.0.0", {"child": 0.99}),
}


def test_what_the_child_safety_check_or_the_list_stops_is_never_read(env, monkeypatch):
    # Text found, an older model's flag, someone under 18, the list, not looked at yet.
    left = env.ids[C]
    monkeypatch.setattr(leave, "listed", lambda c, i, a: a == left)
    with tx(env.conn):
        safety.hold(env.conn, "main", env.ids[A], "text")
        scores.put(env.conn, "main", env.ids[B], SEES, "0.9.0", {"child": 0.99})
        env.conn.execute("DELETE FROM scores WHERE asset_id = ?", (env.ids[B_SMALL],))
    env.immich.person([env.ids[A_CUT]], born="2015-01-01")
    asked = []
    env.immich.hook = lambda r: asked.append(r.url.path)
    c = json.loads(env.step(store.LIST)["counters"])
    assert c["videos_kept_back_for_safety"] == 3  # one number, whatever the reason
    assert c["assets_left_alone"] == 1 and c["videos_waiting_for_a_look"] == 1
    env.step(store.READ)
    assert env.groups() == [] and not any("playback" in p for p in asked)


@pytest.mark.parametrize("how", ["held", "flagged"])
def test_a_video_stopped_after_the_search_hides_its_group(env, how):
    env.find()
    gid = env.gid(A, A_SMALL, A_CUT)
    with tx(env.conn):
        STOPS[how](env, env.ids[A_CUT])
    assert [len(g["videos"]) for g in env.view()["open"]] == [2]  # the other group
    for path, body in (("same", {}), ("apart", {}), ("apart", {"only": env.ids[A]})):
        assert env.post(f"/{gid}/{path}", **body).status_code == 404
    assert env.groups(store.SAME) == []


def test_stopped_between_reading_and_comparing(env, monkeypatch):
    env.step(store.LIST)
    real = djob._Read._compare

    def late(self) -> None:  # noqa: ANN001
        with tx(self.conn):
            safety.hold(self.conn, "main", env.ids[B], "text")
        real(self)

    monkeypatch.setattr(djob._Read, "_compare", late)
    c = json.loads(env.step(store.READ)["counters"])
    assert env.groups() == [{A, A_SMALL, A_CUT}] and c["videos_compared"] == 5


def test_a_leave_alone_list_that_is_not_read_yet_waits(env, monkeypatch):
    env.find()
    monkeypatch.setattr(leave, "unread", lambda c, i: True)
    v = env.view()
    assert v["current"] is False and v["open"] == []
    jid = store.start(env.conn, env.cfg, "main", store.LIST)
    env.immich.hook = lambda r: httpx.Response(500) if "playback" in r.url.path else None
    assert env.work()["id"] == jid


def test_no_model_with_child_safety_labels_no_search(env):
    install(env.cfg.models.dir, SEES, ["beach", "sky"])
    row = env.step(store.LIST)
    assert row["state"] == "done" and env.view()["search"]["code"] == "no_safety_model"
    assert env.post("/read", instance="main").json()["error"] == "dups_old"


def test_the_models_changed_so_the_groups_no_longer_show(env):
    env.find()
    gid = env.gid(B, B_SMALL)
    with tx(env.conn):
        env.conn.execute("UPDATE models SET version = '2.0.0'")
    v = env.view()
    assert v["current"] is False and v["open"] == []
    assert env.post(f"/{gid}/same").json()["error"] == "dups_old"
    assert env.post("/read", instance="main").json()["error"] == "dups_old"


def test_pairs_immich_has_and_stacks_are_not_offered(env):
    env.immich.duplicate_groups = [[env.ids[B], env.ids[B_SMALL]]]
    env.immich.stack([env.ids[A], env.ids[A_SMALL]])
    c = env.find()
    assert c["dup_pairs_immich_has"] == 1 and c["dup_pairs_stacked"] == 1
    assert env.groups() == [{A, A_CUT}]


def test_without_the_permission_for_immichs_list_it_goes_on(env):
    env.immich.hook = lambda r: (
        httpx.Response(403, json={"message": CANARY}) if r.url.path == "/api/duplicates" else None
    )
    c = env.find()
    assert c["immich_list_not_allowed"] == 1 and len(env.groups()) == 2


def test_videos_that_cannot_be_read_are_counted_and_the_rest_goes_on(env):
    env.immich.videos[env.ids[C]] = b"no video"
    env.immich.videos[env.ids[A]] += b"\0" * 10**6
    env.cfg = env.cfg.model_copy(
        update={"video": env.cfg.video.model_copy(update={"max_bytes": 10**6})}
    )
    env.step(store.LIST)
    c = json.loads(env.step(store.READ)["counters"])
    assert c["videos_unreadable"] == 1 and c["videos_too_big"] == 1
    assert env.groups() == [{A_SMALL, A_CUT}, {B, B_SMALL}]
    assert not list(env.held.iterdir())


# -- stop, go on, and the folder ----------------------------------------------------------------


def _stop_at(env, monkeypatch, n: int) -> None:  # noqa: ANN001
    real, seen = prints.read, []

    def one(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        seen.append(len(list(env.held.iterdir())))
        if len(seen) == n:
            with tx(env.conn):
                ask_stop(env.conn, env.conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0])
        return real(*a, **kw)

    monkeypatch.setattr(prints, "read", one)
    env.seen = seen


def test_a_stopped_search_goes_on_with_the_rest(env, monkeypatch):
    env.step(store.LIST)
    _stop_at(env, monkeypatch, 3)
    row = env.step(store.READ)
    assert (row["state"], row["pause_reason"]) == ("failed", "operator") and not list(
        env.held.iterdir()
    )
    done = len(env.seen)
    assert set(env.seen) == {1}  # one video at a time
    assert env.web.post(f"/api/jobs/{row['id']}/continue", json={}).status_code == 200
    row = env.work()
    assert row["state"] == "done" and len(env.groups()) == 2
    assert len(env.seen) <= done + 4  # the one it stopped in is read again, no other
    assert JobKind.DUP_VIDEOS in carry_on.KINDS


def test_it_does_not_go_on_after_the_models_changed(env, monkeypatch):
    env.step(store.LIST)
    _stop_at(env, monkeypatch, 2)
    row = env.step(store.READ)
    with tx(env.conn):
        env.conn.execute("UPDATE models SET version = '2.0.0'")
    assert env.web.post(f"/api/jobs/{row['id']}/continue", json={}).status_code == 409


def test_a_storage_that_is_gone_pauses_the_search_and_it_goes_on(env, monkeypatch):
    env.step(store.LIST)
    monkeypatch.setattr(djob, "RunnerLimits", functools.partial(RunnerLimits, poison_run=3))
    env.immich.hook = lambda r: httpx.Response(500) if "playback" in r.url.path else None
    row = env.step(store.READ)
    assert row["pause_reason"] == PauseReason.UNREADABLE_ITEMS.value
    assert not list(env.held.iterdir())
    env.immich.hook = None
    assert env.web.post(f"/api/jobs/{row['id']}/continue", json={}).status_code == 200
    row = env.work()  # after the three it couldn't get
    assert row["state"] == "done" and json.loads(row["counters"])["videos_read"] == 3
    # The next search tries those again.
    env.step(store.LIST)
    assert env.view()["search"]["fetch"] == 3
    env.step(store.READ)
    assert len(env.groups()) == 2


@pytest.mark.parametrize("step", [store.LIST, store.READ])
def test_an_immich_update_is_accepted_on_the_job(cfg, conn, breaker, clock, tmp_path, step):
    env = Env(cfg, conn, breaker, clock, tmp_path, (4, 0, 0))
    if step == store.READ:
        env.step(store.LIST)
    env.immich.version = (4, 1, 0)
    row = env.step(step)
    assert row["pause_reason"] == PauseReason.IDENTITY_CHANGED.value
    said = env.web.get(f"/api/jobs/{row['id']}").json()["immich"]
    assert said == {
        "instance": "main", "old": "4.0.0", "new": "4.1.0", "account": True, "tested": True,
        "accepted": False,
    }  # fmt: skip


def test_the_folder_is_empty_after_a_fault_and_after_a_kill(env, monkeypatch):
    env.step(store.LIST)
    (env.held / "siftar-dup-left").mkdir()  # a worker was killed here
    (env.held / "siftar-dup-left" / "v").write_bytes(b"x")
    (env.held / "other").mkdir()

    def broken(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError(CANARY)

    monkeypatch.setattr(prints, "read", broken)
    env.step(store.READ)
    assert [p.name for p in env.held.iterdir()] == ["other"]


def test_one_search_at_a_time_and_none_can_be_forgotten_under_way(env):
    assert env.post("", instance="main").status_code == 201
    assert env.post("", instance="main").json()["error"] == "dups_busy"
    assert env.post("/forget", instance="main").json()["error"] == "dups_busy"


# -- what the operator says ----------------------------------------------------------------------


def test_not_the_same_is_remembered_until_forgotten(env):
    env.find()
    assert env.post(f"/{env.gid(B, B_SMALL)}/apart").status_code == 200
    env.find()
    assert env.groups() == [{A, A_SMALL, A_CUT}] and env.view()["apart"] == 1
    assert env.post("/forget-apart", instance="main").status_code == 200
    env.find()
    assert len(env.groups()) == 2


def test_one_of_three_can_be_left_out(env):
    env.find()
    gid = env.gid(A, A_SMALL, A_CUT)
    assert env.post(f"/{gid}/apart", only=env.ids[C]).status_code == 404
    env.post(f"/{gid}/apart", only=env.ids[A_SMALL])
    assert env.groups()[0] == {A, A_CUT} and env.view()["apart"] == 2
    env.same(A, A_CUT)
    env.find()
    assert env.groups() == [{B, B_SMALL}] and env.groups(store.SAME) == [{A, A_CUT}]


def test_a_new_copy_joins_the_group_you_said_is_the_same(env):
    env.conn.execute("DELETE FROM scores WHERE asset_id = ?", (env.ids[A_SMALL],))
    env.find()
    env.same(A, A_CUT)
    env.see()
    env.find()
    env.same(A, A_SMALL, A_CUT)
    assert env.groups(store.SAME) == [{A, A_SMALL, A_CUT}]


# -- the duplicates rule ------------------------------------------------------------------------


@pytest.fixture
def said(env):
    """Both groups are "same", and the stack rule is on."""
    env.rules_file.write_text(STACK)
    env.find()
    env.same(A, A_SMALL, A_CUT)
    env.same(B, B_SMALL)
    return env


def test_saying_same_changes_nothing_until_the_dry_run_and_the_real_run(said):
    assert said.immich.writes == 0
    dry = said.rules("dry")
    assert dry["counts"]["dup_yours"] == 2 and dry["counts"]["dup_stacks_to_make"] == 2
    assert said.immich.writes == 0
    live = said.rules("live")
    assert live["state"] == "done" and live["counts"]["dup_stacks_made"] == 2
    # On top: the larger picture, else the larger file.
    tops = [s[0] for s in said.stacks()]
    big = max((A, A_SMALL, A_CUT), key=lambda i: len(said.immich.videos[said.ids[i]]))
    assert sorted(tops) == sorted([big, B_SMALL])
    assert [set(s) for s in said.stacks()] == [{A, A_SMALL, A_CUT}, {B, B_SMALL}]
    assert not any(a["isTrashed"] for a in said.immich.assets)
    said.undo(live["id"])
    assert said.stacks() == []


def test_a_favourite_goes_on_top(said):
    said.asset(A_CUT)["isFavorite"] = True
    said.rules("dry")
    said.rules("live")
    assert A_CUT in [s[0] for s in said.stacks()]


def test_an_answer_needs_a_new_dry_run(env):
    env.rules_file.write_text(STACK)
    env.find()
    env.rules("dry")
    env.same(B, B_SMALL)
    assert env.rules("live")["pause_reason"] == PauseReason.RULES_CHANGED.value
    env.rules("dry")
    jid = env.gid(B, B_SMALL, state=store.SAME)
    assert env.post(f"/{jid}/back").status_code == 200
    assert env.rules("live")["pause_reason"] == PauseReason.RULES_CHANGED.value
    assert env.immich.writes == 0


def test_answers_count_only_while_the_duplicates_rule_is_on(said):
    def version(instance: str | None = "main") -> str:
        return run_version(said.conn, said.rules_file, instance=instance)

    assert DUPLICATES in version() and DUPLICATES not in version(None)
    said.rules_file.write_text(
        '[[rules]]\ntitle = "x"\nwhen = { any = ["Scene/Sky"] }\nthen = { favorite = true }\n'
    )
    assert DUPLICATES not in version() and version() == version(None)


def test_answers_do_not_stop_sorting_new_uploads(env):
    rule = '[[rules]]\ntitle = "x"\nwhen = { any = ["Scene/Sky"] }\nthen = { favorite = true }\n'
    env.rules_file.write_text(STACK + rule)
    env.find()
    env.rules("dry")
    fp = autorules.fingerprint(env.conn, env.cfg, "main")
    before = autorules.passed_dry_run(env.conn, env.cfg, "main", fp)
    env.same(B, B_SMALL)
    after = autorules.passed_dry_run(env.conn, env.cfg, "main", fp)
    assert before is not None and after is not None and after["id"] == before["id"]
    env.rules("dry")  # with the answer in its version: counts for uploads too
    assert autorules.passed_dry_run(env.conn, env.cfg, "main", fp)["id"] == env.dry


@pytest.mark.parametrize("how", ["held", "flagged"])
def test_a_group_with_a_stopped_video_is_left_out_whole(said, how):
    said.rules("dry")
    with tx(said.conn):
        STOPS[how](said, said.ids[A_SMALL])
    said.rules("live")
    assert [set(s) for s in said.stacks()] == [{B, B_SMALL}]
    row = next(g for g in said.view()["same"] if g["skipped"])
    assert row["videos"] == []


def test_a_video_that_changed_ends_what_was_said(said):
    said.immich.touch(said.ids[A_SMALL], "2026-05-01T00:00:00.000Z", new_file=True)
    c = said.rules("dry")["counts"]
    assert c["dup_video_changed"] == 1 and c["dup_yours"] == 1
    assert said.groups(store.SAME) == [{B, B_SMALL}]
    said.rules("live")  # the dry run already stood for the rest
    assert [set(s) for s in said.stacks()] == [{B, B_SMALL}]


def test_a_video_that_changed_after_the_dry_run_needs_another_one(said):
    said.rules("dry")
    said.immich.touch(said.ids[A_SMALL], "2026-05-01T00:00:00.000Z", new_file=True)
    row = said.rules("live")
    assert row["state"] == "paused" and row["pause_reason"] == PauseReason.RULES_CHANGED.value
    assert said.immich.writes == 0


def test_not_the_same_wins_over_immichs_groups(said):
    # Immich has B with C. The operator says B is B_SMALL, and C isn't B_SMALL.
    ids = said.ids
    said.immich.duplicate_groups = [[ids[B], ids[C]]]
    a, b = sorted((ids[C], ids[B_SMALL]))
    said.conn.execute("INSERT INTO dup_apart VALUES ('main', ?, ?, ?)", (a, b, utcnow()))
    c = said.rules("dry")["counts"]
    assert c["dup_yours_left_out"] == 1 and c["dup_yours"] == 1
    said.rules("live")
    assert {B, C} in [set(s) for s in said.stacks()]
    assert not any({C, B_SMALL} <= set(s) for s in said.stacks())


def test_a_group_of_immichs_with_two_that_are_not_the_same_is_left_out(env):
    env.rules_file.write_text(STACK)
    env.find()
    env.post(f"/{env.gid(B, B_SMALL)}/apart")
    env.immich.duplicate_groups = [[env.ids[B], env.ids[B_SMALL]]]
    c = env.rules("dry")["counts"]
    assert c["dup_said_apart"] == 1 and "dup_stacks_to_make" not in c


def test_groups_that_share_a_video_become_one(said):
    said.immich.duplicate_groups = [[said.ids[B], said.ids[C]]]
    said.rules("dry")
    said.rules("live")
    assert [set(s) for s in said.stacks()] == [{A, A_SMALL, A_CUT}, {B, B_SMALL, C}]


def test_in_an_album_and_taken_back(said):
    said.rules_file.write_text(ALBUM)
    said.rules("dry")
    job = said.rules("live")
    assert said.album() == {A, A_SMALL, A_CUT, B, B_SMALL}
    said.post(f"/{said.gid(B, B_SMALL, state=store.SAME)}/back")
    said.rules("dry")
    said.rules("live")
    assert said.album() == {A, A_SMALL, A_CUT}
    assert job["state"] == "done" and not any(a["isTrashed"] for a in said.immich.assets)


def test_nothing_ever_goes_to_the_trash(said):
    asked = []
    said.immich.hook = lambda r: asked.append((r.method, r.url.path))
    said.find()
    said.rules("dry")
    said.rules("live")
    assert ("DELETE", "/api/assets") not in asked
    src = "".join(p.read_text() for p in Path(store.__file__).parent.glob("*.py"))
    assert "trash(" not in src and "delete_assets" not in src


@pytest.mark.parametrize("live", [False, True])
def test_an_answer_given_while_a_run_gets_ready(env, monkeypatch, live):
    from siftar.rules import job as rjob

    env.rules_file.write_text(STACK)
    env.find()
    env.same(B, B_SMALL)
    if live:
        env.rules("dry")
    real = rjob.leave_guard.begin

    def late(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        r = real(*a, **kw)
        env.same(A, A_SMALL, A_CUT)
        return r

    monkeypatch.setattr(rjob.leave_guard, "begin", late)
    row = env.rules("live" if live else "dry")
    monkeypatch.undo()
    assert env.immich.writes == 0
    if live:  # its dry run never showed that group
        assert row["pause_reason"] == PauseReason.RULES_CHANGED.value
        return
    # The dry run counts it, and stands for it.
    assert row["counts"]["dup_stacks_to_make"] == 2
    env.rules("live")
    assert len(env.stacks()) == 2


@pytest.mark.parametrize("live", [False, True])
def test_an_answer_given_after_the_groups_were_read_is_not_part_of_the_run(env, live, monkeypatch):
    env.rules_file.write_text(STACK)
    env.find()
    env.same(B, B_SMALL)
    if live:
        env.rules("dry")
    real, done = store.said, []

    def late(conn, instance):  # noqa: ANN001, ANN202
        got = real(conn, instance)
        if "for_rules" in {f.function for f in inspect.stack()} and not done:
            done.append(1)
            env.same(A, A_SMALL, A_CUT)
        return got

    monkeypatch.setattr(store, "said", late)
    row = env.rules("live" if live else "dry")
    assert done and row["counts"]["dup_yours"] == 1
    if live:
        assert [set(s) for s in env.stacks()] == [{B, B_SMALL}]
    else:  # and the dry run doesn't stand for it
        assert env.rules("live")["pause_reason"] == PauseReason.RULES_CHANGED.value


def test_a_stopped_dry_run_goes_on_only_if_nothing_more_was_said(env, monkeypatch):
    env.rules_file.write_text(STACK)
    env.find()
    env.same(B, B_SMALL)
    one, looked = JobRunner._one, []

    def stop(self, *a) -> None:  # noqa: ANN001, ANN002
        one(self, *a)
        looked.append(1)
        if len(looked) == 3:
            with tx(self.conn):
                ask_stop(self.conn, self.job_id)

    monkeypatch.setattr(JobRunner, "_one", stop)
    for more in (False, True):
        looked.clear()
        jid = env.web.post("/api/jobs", json={"kind": "rules", "instance": "main"}).json()["job"]
        assert env.work()["pause_reason"] == "operator"
        if more:
            env.same(A, A_SMALL, A_CUT)
        r = env.web.post(f"/api/jobs/{jid}/continue", json={})
        assert r.status_code == (409 if more else 200), r.json()
        if not more:
            assert env.work()["state"] == "done"


# -- what is kept -------------------------------------------------------------------------------


def _age(env, days: int) -> None:  # noqa: ANN001
    at = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat()
    with tx(env.conn):
        env.conn.execute("UPDATE dup_searches SET at = ?", (at,))
        env.conn.execute("UPDATE jobs SET updated_at = ?", (at,))


def _rows(env, table: str) -> int:  # noqa: ANN001
    return env.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608


def test_a_search_is_kept_for_thirty_days_and_what_you_said_for_longer(env):
    env.find()
    env.same(B, B_SMALL)
    env.post(f"/{env.gid(A, A_SMALL, A_CUT)}/apart", only=env.ids[A_CUT])
    _age(env, 29)
    store.tidy(env.conn)
    assert _rows(env, "dup_videos") == 6 and env.groups() == [{A, A_SMALL}]
    _age(env, 31)
    store.tidy(env.conn)
    assert _rows(env, "dup_videos") == _rows(env, "dup_searches") == 0
    assert env.groups() == [] and env.groups(store.SAME) == [{B, B_SMALL}]
    assert _rows(env, "dup_apart") == 2


def test_open_groups_go_after_thirty_days_whatever_is_under_way(env):
    env.find()
    env.same(B, B_SMALL)
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=31)).isoformat()
    with tx(env.conn):
        env.conn.execute("UPDATE dup_groups SET at = ?", (old,))
    env.step(store.LIST)  # a newer search that only read the list
    gid = env.gid(A, A_SMALL, A_CUT)
    assert env.view()["open"] == [] and env.post(f"/{gid}/same").status_code == 404
    env.post("/read", instance="main")  # ... or that waits
    store.tidy(env.conn)
    assert env.groups() == [] and env.groups(store.SAME) == [{B, B_SMALL}]
    assert _rows(env, "dup_videos") == 6


def test_fingerprints_made_another_way_are_made_again(env, monkeypatch):
    env.find()
    monkeypatch.setattr(prints, "VERSION", prints.VERSION + 1)
    monkeypatch.setattr(store, "VERSION", prints.VERSION)
    assert env.view()["current"] is False
    env.step(store.LIST)
    assert env.view()["search"]["fetch"] == 6
    assert json.loads(env.step(store.READ)["counters"])["videos_read"] == 6
    assert len(env.groups()) == 2


def test_forget_deletes_the_search_at_once(env):
    env.find()
    env.same(B, B_SMALL)
    assert env.post("/forget", instance="main").status_code == 200
    v = env.view()
    assert v["search"] is None and v["open"] == [] and len(v["same"]) == 1
    assert _rows(env, "dup_videos") == 0


def test_videos_that_left_immich_go(said):
    gone = said.ids[B_SMALL]
    said.immich.assets = [a for a in said.immich.assets if a["id"] != gone]
    said.conn.execute("UPDATE assets SET seen_at = '2026-01-01T00:00:00+00:00'")
    jid = create_job(said.conn, JobKind.INVENTORY, JobMode.DRY_RUN, instance="main")
    assert said.work()["id"] == jid
    store.tidy(said.conn)
    assert said.groups(store.SAME) == [{A, A_SMALL, A_CUT}]
    assert _rows(said, "dup_videos") == 5
    assert not said.conn.execute(
        "SELECT 1 FROM dup_group_items WHERE asset_id = ?", (gone,)
    ).fetchall()


def test_nothing_private_in_logs_reports_or_audit(said, logbuf):
    said.rules("dry")
    said.rules("live")
    said.post(f"/{said.gid(B, B_SMALL, state=store.SAME)}/back")
    jobs = json.dumps([dict(r) for r in said.conn.execute("SELECT * FROM jobs")])
    audit = json.dumps([dict(r) for r in said.conn.execute("SELECT * FROM audit")])
    for text in (logbuf.getvalue(), jobs, audit, json.dumps(said.view())):
        assert CANARY not in text
    for r in said.conn.execute("SELECT params, counters FROM jobs WHERE kind = 'dup_videos'"):
        assert not any(a in r["params"] + r["counters"] for a in said.ids)
    assert not any(a in audit for a in said.ids)


def test_ai_apps_get_nothing_about_it():
    from siftar import ai

    for p in Path(ai.__file__).parent.glob("*.py"):
        assert "dup_groups" not in p.read_text() and "dupvideo" not in p.read_text()


def test_the_routes_need_the_page_session_and_a_known_server(env):
    bare = TestClient(create_app(env.cfg, admin_key=ADMIN))
    for path in ("", "/read", "/forget", "/forget-apart", "/1/same", "/1/apart", "/1/back"):
        assert bare.post(f"/api/dup-videos{path}", json={"instance": "main"}).status_code == 401
    assert bare.get("/api/dup-videos?instance=main").status_code == 401
    assert env.web.get("/api/dup-videos?instance=other").status_code == 404
    assert env.post("", instance="main", extra=1).status_code in (400, 422)
    assert env.post("/999/same").status_code == 404


def test_the_migration(tmp_path, monkeypatch):
    import siftar.db as db
    from siftar.db.schema import MIGRATIONS

    c = db.connect(tmp_path / "old.db")
    monkeypatch.setattr(db, "MIGRATIONS", MIGRATIONS[:29])
    monkeypatch.setattr(db, "SCHEMA_VERSION", 29)
    assert db.migrate(c) == 29
    monkeypatch.undo()
    assert db.migrate(c) == len(MIGRATIONS) - 29
    assert not c.execute("SELECT * FROM dup_videos").fetchall()
    c.close()
