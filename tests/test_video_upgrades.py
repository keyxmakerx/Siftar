"""Video upgrades: frames by length, scene-cut picks, share, learned tags on frames.

Test videos are flat colour blocks made with ffmpeg's colour source (the
canary sits in their metadata). No real videos, no real embeddings.
"""

from __future__ import annotations

import shutil
import subprocess

import numpy as np
import pytest
from test_learned import ML_URL, ColourML
from test_rules import REnv
from test_scoring import NAME
from test_tagging import MODEL
from test_tagging import _cfg as tag_cfg
from test_video import make_video, venv  # noqa: F401 - fixture

from siftar.config import Config, VideoConfig
from siftar.db import tx
from siftar.health import BreakerConfig, CircuitBreaker
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobState
from siftar.learned import LABEL, embed, probe
from siftar.learned import job as ljob
from siftar.rules import edit
from siftar.rules.model import Rules, When
from siftar.scoring import video
from siftar.scoring.job import AssetScorer, run_score_job
from siftar.tagging import scores
from siftar.tagging import shares as tag_shares
from siftar.tagging.plan import Frames, ModelScores, plan_tags
from siftar.tagging.vocab import Mapping
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.undo import run_undo

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


# -- how many frames, and where ----------------------------------------------------------


def test_frames_scale_with_length_up_to_the_cap():
    vc = VideoConfig()
    assert video.frame_count(vc, 10) == 6  # never fewer than "frames"
    assert video.frame_count(vc, 5 * 60) == 10  # 2 a minute
    assert video.frame_count(vc, 3 * 3600) == 24  # never more than "max_frames"
    assert video.frame_count(VideoConfig(frames_per_minute=0), 3600) == 6
    with pytest.raises(ValueError):
        VideoConfig(frames=10, max_frames=4)


def test_picks_without_cuts_are_evenly_spaced():
    assert video.pick_times(10, 4, None) == video.even_times(10, 4) == [2, 4, 6, 8]
    assert video.pick_times(10, 4, []) == [2, 4, 6, 8]


def test_every_shot_gets_a_frame_from_inside_it():
    # Shots 0-2, 2-2.2 (too short), 2.2-9, 9-10: the short one is skipped.
    picks = video.pick_times(10, 5, [2.0, 2.2, 9.0])
    assert len(picks) == 5
    shots = [(0, 2), (2.2, 9), (9, 10)]
    for a, b in shots:
        assert any(a < t < b for t in picks)  # nothing missed, not even the last second
    assert not any(t in (2.0, 2.2, 9.0) for t in picks)  # never on a cut
    assert sum(1 for t in picks if 2.2 < t < 9) == 3  # the long shot gets the spare ones


def test_more_shots_than_frames_moves_even_times_into_shots():
    cuts = [float(c) for c in range(1, 20)]  # 20 one-second shots
    picks = video.pick_times(20, 4, cuts)
    assert len(picks) == len(set(picks)) == 4
    assert all(t % 1 == 0.5 for t in picks)  # the middle of a shot each


@needs_ffmpeg
def test_scene_pass_finds_the_cuts(tmp_path):
    (tmp_path / "v.mp4").write_bytes(make_video(tmp_path, "red", "blue", "green", seconds=2))
    ff, _ = video.ffmpeg_paths()
    cuts = video.scene_cuts(ff, tmp_path / "v.mp4", 0.3, 30)
    assert cuts is not None and [round(c) for c in cuts] == [2, 4]
    # Key frames only (long videos) is quicker but may miss a cut with no key frame.
    quick = video.scene_cuts(ff, tmp_path / "v.mp4", 0.3, 30, keyframes_only=True)
    assert quick is not None and set(round(c) for c in quick) <= {2, 4}


@needs_ffmpeg
def test_scene_pass_failure_falls_back_to_even_spacing(tmp_path, monkeypatch):
    raw = make_video(tmp_path, "red", "blue", seconds=2)
    vt = tmp_path / "vt"
    vt.mkdir()
    vc = VideoConfig(frames=3, max_frames=3, tmp_dir=vt)

    def fetch(dest, mx):
        dest.write_bytes(raw)
        return len(raw)

    got = video.read_frames(fetch, vc, size=64, timeout=30)
    assert got.scene == "cuts" and len(got.images) == 3
    real = subprocess.run

    def slow(args, **kw):
        if "showinfo" in " ".join(map(str, args)):
            raise subprocess.TimeoutExpired(args, 1)
        return real(args, **kw)

    monkeypatch.setattr(video.subprocess, "run", slow)
    got = video.read_frames(fetch, vc, size=64, timeout=30)
    assert got.scene == "fell_back" and len(got.images) == 3
    assert list(vt.iterdir()) == []


def test_frame_scores_and_safety_labels_keep_their_highest_frame():
    frames = [{"sky": 0.9, "child": 0.25}, {"sky": 0.8}, {"sky": 0.1}, {"sky": 0.02}]
    agg = video.aggregate(frames, 2)
    assert agg["child"] == 0.25  # one frame of four is enough, never averaged
    fs = video.frame_scores(frames)
    assert fs.n == 4 and fs.by_label["sky"] == (0.9, 0.8, 0.1)  # below 0.05 not kept
    assert fs.share("sky", 0.5) == 0.5 and fs.share("dog", 0.1) == 0.0


# -- share in the mapping ----------------------------------------------------------------

M = Mapping.model_validate(
    {
        "families": {"Scene": {"threshold": 0.4, "min_share": 0.5}},
        "labels": [
            {"model": "m", "label": "sky", "tag": "Scene/Sky"},
            {"model": "m", "label": "beach", "tag": "Scene/Beach"},
            {"model": "m", "label": "dog", "tag": "Animal/Dog"},
        ],
        "min_share": {"Scene/Beach": 0.75},
    }
)


def _video(sc: dict[str, float], per_label: dict[str, tuple[float, ...]], n: int = 4):
    return ModelScores("m", sc, frames=Frames(n, per_label))


def test_min_share_on_videos_only():
    out = _video(
        {"sky": 0.8, "beach": 0.8, "dog": 0.8},
        {"sky": (0.9, 0.8, 0.1), "beach": (0.9, 0.8, 0.1), "dog": (0.9,)},
    )
    p = plan_tags([out], M, parent="Siftar", max_per_asset=10)
    # Sky: 2 of 4 frames = 0.5, enough. Beach: 0.5 but its own setting asks 0.75.
    # Dog: family Animal has no share setting.
    assert p.tags == {"Siftar/Scene/Sky", "Siftar/Animal/Dog"}
    assert p.short_of_share == 1
    assert p.shares == {"Siftar/Scene/Sky": 0.5, "Siftar/Animal/Dog": 0.25}
    pic = ModelScores("m", {"sky": 0.8, "beach": 0.8})
    p = plan_tags([pic], M, parent="Siftar", max_per_asset=10)
    assert p.tags == {"Siftar/Scene/Sky", "Siftar/Scene/Beach"} and p.shares == {}


def test_share_never_lets_a_safety_label_through():
    strict = M.model_copy(update={"min_share": {"Scene/Sky": 1.0}})
    out = _video({"sky": 0.9, "child": 0.3}, {"sky": (0.9,) * 4, "child": (0.3,)})
    p = plan_tags([out], strict, parent="Siftar", max_per_asset=10)
    assert p.safety_skip and p.tags == frozenset()


# -- share in rules ----------------------------------------------------------------------


def test_when_share_matching():
    w = When.model_validate({"any": ["Scene/Beach", "Scene/Sky"], "share": 0.5})
    tags = {"Scene/Beach", "Scene/Sky"}
    assert w.matches(tags, "image")  # pictures ignore share
    assert w.matches(tags, "video", {"Scene/Beach": 0.25, "Scene/Sky": 0.5})
    assert not w.matches(tags, "video", {"Scene/Beach": 0.25, "Scene/Sky": 0.4})
    assert not w.matches(tags, "video", {})  # tagged before shares were kept
    assert not w.matches(tags, "video", None)
    a = When.model_validate({"all": ["Scene/Beach", "Scene/Sky"], "share": 0.5})
    assert not a.matches(tags, "video", {"Scene/Beach": 0.9, "Scene/Sky": 0.1})
    n = When.model_validate({"any": ["Scene/Sky"], "none": ["Scene/Beach"], "share": 0.5})
    assert not n.matches(tags, "video", {"Scene/Sky": 1.0, "Scene/Beach": 0.1})
    with pytest.raises(ValueError):
        When.model_validate({"any": ["Scene/Sky"], "share": 1.5})


SHARE_RULES = """
[[rules]]
title = "Mostly beach videos"
when = { any = ["Scene/Beach"], type = "video", share = 0.5 }
then = { album = "Beach" }
"""


@pytest.fixture
def senv(cfg, conn, breaker, clock, tmp_path):
    e = REnv(tag_cfg(cfg), conn, breaker, clock, tmp_path, MockImmich(n_images=1, n_videos=3))
    e.rules_path.write_text(SHARE_RULES)
    e.score(0, {"beach": 0.9})  # a picture
    shown = {1: (0.9, 0.9, 0.8), 2: (0.9,), 3: (0.9, 0.9, 0.9)}  # of 4 frames
    with tx(conn):
        for i, vals in shown.items():
            fr = Frames(4, {"beach": vals})
            scores.put(conn, "main", e.ids[i], MODEL, "1.0.0", {"beach": 0.9}, frames=fr)
    e.dry_then_live()
    yield e
    e.client.close()


def test_live_tag_run_keeps_shares(senv):
    got = {i: tag_shares.of(senv.conn, "main", senv.ids[i]) for i in range(4)}
    assert got == {
        0: {},
        1: {"Scene/Beach": 0.75},
        2: {"Scene/Beach": 0.25},
        3: {"Scene/Beach": 0.75},
    }
    _, dry = senv.run(False)
    assert dry.state is JobState.DONE


def test_share_rule_dry_run_live_and_undo(senv):
    # Video 3 was tagged before shares were kept.
    with tx(senv.conn):
        senv.conn.execute("DELETE FROM tag_shares WHERE asset_id = ?", (senv.ids[3],))
    w = senv.immich.writes
    _, dry = senv.rules(False)
    assert dry.state is JobState.DONE and senv.immich.writes == w
    assert dry.report["videos_share_unknown"] == 1 and dry.report["album_adds"] == 1
    _, res = senv.rules(True)
    assert res.state is JobState.DONE
    alb = senv.siftar_album()
    assert alb is not None and alb["assets"] == {senv.ids[1]}  # not the picture, not 2 or 3
    # The next tag run fills in the missing share; the next rules run then matches it.
    senv.run(True)
    jid, res = senv.rules_dry_then_live()
    assert senv.siftar_album()["assets"] == {senv.ids[1], senv.ids[3]}
    _, undo = run_undo(
        senv.conn,
        senv.cfg,
        "main",
        senv.client,
        jid,
        live=True,
        sleep=senv.clock.sleep,
        clock=senv.clock,
    )
    assert undo.state is JobState.DONE
    assert senv.siftar_album()["assets"] == {senv.ids[1]}


def test_rules_editor_keeps_share(cfg, tmp_path):
    from test_rules_edit import _cfg as edit_cfg

    ecfg = edit_cfg(cfg, tmp_path)
    rule = {
        "title": "Mostly beach",
        "when": {"any": ["Scene/Beach"], "type": "video", "share": 0.5},
        "then": {"album": "Beach"},
    }
    assert edit.check(ecfg, {"rules": [rule]})["ok"]
    text = edit.dump(Rules.model_validate({"rules": [rule]}))
    assert "share = 0.5" in text
    bad = {**rule, "when": {"any": ["Scene/Beach"], "share": 2}}
    res = edit.check(ecfg, {"rules": [bad]})
    assert {"rule": 0, "code": "share_range", "field": "share"} in res["problems"]


def test_page_explains_share_in_plain_words():
    from importlib.resources import files

    js = files("siftar.web").joinpath("app.js").read_text()
    for s in (
        "at least half of the video",
        "On videos, the tags must show in",
        "Videos tagged before this update match only after the next tag run",
    ):
        assert s in js, s


# -- old video scores are redone once, by the score job only --------------------------------


@needs_ffmpeg
def test_old_video_scores_are_redone_once(venv, conn, clock, tmp_path, monkeypatch):  # noqa: F811
    cfg, client, immich, vt = venv
    for aid in immich.asset_ids()[1:]:
        immich.videos[aid] = make_video(tmp_path, "0x1440e6", seconds=2)
    real = video.ffmpeg_paths
    monkeypatch.setattr(video, "ffmpeg_paths", lambda: None)
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.report["videos_preview_only"] == 3
    monkeypatch.setattr(video, "ffmpeg_paths", real)
    one = AssetScorer(conn, cfg, "main", client, NAME)
    # Tagging new uploads asks has(): an old video is not scored again there.
    assert all(one.has(a) for a in immich.asset_ids())
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.report["videos_rescored_for_frames"] == 3 and res.report["assets_scored"] == 3
    v = immich.asset_ids()[1]
    got = scores.get(conn, "main", v, {NAME: "1.0.0"})[0]
    assert got.frames is not None and got.frames.n >= 4
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.report.counts().get("assets_scored", 0) == 0


# -- learned tags on frames ------------------------------------------------------------------


def test_frame_score_is_the_kth_best_frame():
    rng = np.random.default_rng(1)
    p = probe.fit(rng.normal(size=(40, 5)), np.array([1, 0] * 20))
    mat = rng.normal(size=(4, 5))
    each = sorted(p.scores(mat), reverse=True)
    s, fr = ljob.frame_score(p, mat, 2)
    assert s == pytest.approx(each[1]) and fr is not None and fr.n == 4
    s1, fr1 = ljob.frame_score(p, mat[:1], 2)
    assert s1 == pytest.approx(float(p.scores(mat[0])[0])) and fr1 is None


def test_held_out_counts_score_videos_the_live_way():
    rng = np.random.default_rng(3)
    d = 6
    pos = rng.normal(size=(40, d)) + np.array([3, 0, 0, 0, 0, 0])
    neg = rng.normal(size=(120, d)) - np.array([3, 0, 0, 0, 0, 0])
    x = np.vstack([pos, neg])
    y = np.array([1] * 40 + [0] * 120)
    # Ten example "videos" show the subject in one frame of two: their mean
    # looks like an example, but the 2nd best frame (live rule) does not.
    frames: list[np.ndarray | None] = [None] * len(y)
    for i in range(10):
        f = np.vstack([pos[i], neg[i]])
        frames[i] = f
        x[i] = f.mean(axis=0)
    plain, _ = probe.held_out_scores(x, y, seed=5)
    live, _ = probe.held_out_scores(x, y, seed=5, frames=frames, min_agree=2)
    assert np.allclose(plain[10:], live[10:])  # pictures: the same
    assert np.all(live[:10] <= plain[:10] + 1e-12) and np.any(live[:10] < plain[:10] - 0.1)
    a = probe.learn(x, y, seed=5)
    b = probe.learn(x, y, seed=5, frames=frames, min_agree=2)
    assert a.steps != b.steps  # the page shows what the live run will do


@pytest.fixture
def lenv(cfg, conn, breaker, clock, tmp_path):
    raw = cfg.model_dump(mode="json")
    vt = tmp_path / "vt"
    vt.mkdir()
    raw["video"] = {"frames": 3, "max_frames": 3, "tmp_dir": str(vt)}
    raw["instances"][0]["ml_url"] = ML_URL
    c2 = Config.model_validate(raw)
    immich = MockImmich(n_images=1, n_videos=2)
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    ml = ColourML()
    mlc = ml.client(
        CircuitBreaker(
            "main-ml", BreakerConfig(consecutive_failures=5, cooldown_s=300), clock=clock
        )
    )
    emb = embed.Embeddings(conn, "main", c2.routing.clip_model, client, mlc, c2.video)
    yield c2, immich, ml, emb, vt
    client.close()


@needs_ffmpeg
def test_video_embeddings_come_from_its_frames(lenv, conn, tmp_path, logbuf):
    cfg, immich, ml, emb, vt = lenv
    pic, v1, v2 = immich.asset_ids()
    immich.videos[v1] = make_video(tmp_path, "red", "blue", "green", seconds=1)
    immich.videos[v2] = b"\x00 not a video"
    mat, fetched = emb.get_frames(v1)
    assert fetched and mat.shape[0] == 3 and ml.image_calls == 3
    assert np.allclose(np.linalg.norm(emb.get(v1)[0]), 1)  # the mean, unit length
    mat2, fetched = emb.get_frames(v1)
    assert not fetched and np.allclose(mat, mat2, atol=1e-3) and ml.image_calls == 3
    # A video that can't be read keeps the preview's vector, and isn't tried again.
    m, _ = emb.get_frames(v2)
    assert m.shape[0] == 1
    row = conn.execute("SELECT frames FROM embeddings WHERE asset_id = ?", (v2,)).fetchone()
    assert row["frames"] == 0
    calls = ml.image_calls
    emb.get_frames(v2)
    emb.get_frames(pic)
    emb.get_frames(pic)
    assert ml.image_calls == calls + 1
    assert list(vt.iterdir()) == []
    assert CANARY not in logbuf.getvalue()


@needs_ffmpeg
def test_old_preview_vectors_and_learned_scores_are_redone_once(lenv, conn, tmp_path):
    cfg, immich, ml, emb, vt = lenv
    _, v1, _ = immich.asset_ids()
    immich.videos[v1] = make_video(tmp_path, "red", "blue", seconds=1)
    # From before: one preview vector (frames NULL) and a learned score without frames.
    emb.put(v1, np.ones(10) / np.sqrt(10), frames=None)
    rng = np.random.default_rng(0)
    p = probe.fit(rng.normal(size=(40, 10)), np.array([1, 0] * 20))
    with tx(conn):
        scores.put(conn, "main", v1, "learned-1", "w1", {LABEL: 0.5})

    def scorer(redo: bool) -> ljob.LearnedScorer:
        s = ljob.LearnedScorer(conn, "main", emb, [], redo=redo)
        s.probes = [("learned-1", "w1", p)]
        return s

    assert scorer(False).missing(v1) == []  # tagging new uploads: left as it is
    s = scorer(True)
    assert len(s.missing(v1)) == 1
    from siftar.jobs import JobKind
    from siftar.safelog import Report

    rep = Report(JobKind.LEARN)
    s.score(v1, rep)
    assert rep["embeddings_fetched"] == 1 and ml.image_calls == 3
    got = scores.get(conn, "main", v1, {"learned-1": "w1"})[0]
    assert got.frames is not None and got.frames.n == 3
    assert s.missing(v1) == []
