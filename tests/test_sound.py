"""Hearing sounds in videos with a sound model (manifest task "sound").

The model is a tiny generated ONNX graph that "hears" loudness: its labels are
made up and safe for work, plus one made-up label with a word on the
minor-safety list, to check the safety rules. Videos are WAV bytes made here
from tones and silence. No real recording is used anywhere.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import wave
from pathlib import Path

import numpy as np
import pytest
from onnx import TensorProto, helper, save

from siftar.config import Config
from siftar.db import tx, utcnow
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobState
from siftar.models import store as ms
from siftar.models.catalogue import CATALOGUE_DIR, get
from siftar.models.manifest import Manifest, ManifestError, dump_manifest
from siftar.models.store import ModelStatus, ModelStore
from siftar.scoring import sound
from siftar.scoring.job import AssetScorer, run_score_job
from siftar.scoring.selftest import run_self_test
from siftar.tagging import job as tjob
from siftar.tagging import scores
from siftar.tagging.job import run_tag_job
from siftar.tagging.vocab import Mapping
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.undo import run_undo

ROOT = Path(__file__).resolve().parents[1]
NAME = "example-sounds"
# Output order of the tiny model: loudness, peak, peak.
LABELS = ["hum", "bell", "child voice"]
RATE = 16000
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def _manifest(**over) -> dict:
    m = {
        "name": NAME,
        "version": "1.0.0",
        "task": "sound",
        "format": "onnx",
        "output": "multilabel",
        "license": "MIT",
        "source": {"repo": "example-org/example-sounds", "revision": "0" * 40},
        "files": [
            {"path": "model.onnx", "role": "model"},
            {"path": "labels.txt", "role": "labels"},
        ],
        "audio": {"rate": RATE},
    }
    m.update(over)
    return m


# -- manifests ------------------------------------------------------------------------


def test_a_sound_manifest_is_accepted_and_round_trips(tmp_path):
    m = Manifest.model_validate(_manifest())
    assert m.audio is not None and m.audio.rate == RATE and m.input is None
    p = tmp_path / "m.toml"
    p.write_text(dump_manifest(m))
    from siftar.models.manifest import load_manifest

    assert load_manifest(p) == m


@pytest.mark.parametrize(
    "over",
    [
        {"audio": None},
        {"output": "text"},
        {"format": "gguf", "files": [{"path": "model.gguf", "role": "model"}]},
        {"files": [{"path": "model.onnx", "role": "model"}]},  # no labels
        {"input": {"size": 32}},
        {"styles": ["photo"]},
        {"audio": {"rate": 4000}},
        {"files": [{"path": "model.pt", "role": "model"}]},
    ],
)
def test_bad_sound_manifests_are_refused(over):
    with pytest.raises((ManifestError, ValueError)):
        Manifest.model_validate(_manifest(**over))


def test_audio_settings_are_only_for_sound_models():
    with pytest.raises((ManifestError, ValueError)):
        Manifest.model_validate(_manifest(task="tag", input={"size": 32}))


def test_catalogue_listener_is_pinned_and_documented():
    e = get("yamnet-sounds")
    m = e.manifest
    assert m.task.value == "sound" and m.locked and m.source.track is None
    assert e.license == "Apache-2.0" and e.card()["hears"] is True
    assert {f.role.value for f in m.files} == {"model", "labels"}
    # Only the manifest ships: the labels file comes with the model.
    assert not any(p.suffix == ".csv" for p in CATALOGUE_DIR.iterdir())
    assert "`yamnet-sounds`" in (ROOT / "docs/models.md").read_text()


# -- windows and pooling ----------------------------------------------------------------


def test_windows_merge_a_short_tail():
    assert sound.windows(0, RATE, 10) == []
    assert sound.windows(RATE * 25, RATE, 10) == [(0, 160000), (160000, 320000), (320000, 400000)]
    # 20.5 s: the last half second joins the window before it.
    assert sound.windows(int(RATE * 20.5), RATE, 10) == [(0, 160000), (160000, 328000)]
    assert sound.windows(RATE // 4, RATE, 10) == [(0, RATE // 4)]  # one short clip alone


def test_pool_needs_two_windows_but_safety_takes_the_single_peak():
    minor = np.array([False, True])
    rows = [
        np.array([[0.9, 0.1], [0.7, 0.9]]),  # window 1: means 0.8, 0.5; peak of label 2: 0.9
        np.array([[0.1, 0.0]]),
        np.array([[0.3, 0.0]]),
    ]
    got = sound.pool(rows, minor, 2)
    assert got[0] == pytest.approx(0.3)  # second-best window mean
    assert got[1] == pytest.approx(0.9)  # highest single patch anywhere
    assert sound.pool(rows[:1], minor, 2)[0] == pytest.approx(0.8)  # one window: k = 1


def test_samples_read_the_wav_data_chunk():
    w = _wav(np.array([0.5, -0.5, 0.0], dtype=np.float32))
    assert np.allclose(sound.samples(w), [0.5, -0.5, 0.0], atol=1e-4)
    assert len(sound.samples(b"not a wav")) == 0


def test_ffmpeg_reads_only_the_pipe_at_the_model_rate(cfg):
    args = sound.ffmpeg_args("/usr/bin/ffmpeg", 600, 22050)
    assert args[args.index("-ar") + 1] == "22050"
    assert args[args.index("-protocol_whitelist") + 1] == "pipe"
    assert "pipe:0" in args and "pipe:1" in args
    joined = " ".join(args)
    assert "http" not in joined and "immich" not in joined and "key" not in joined


# -- a tiny generated sound model ---------------------------------------------------------


def _wav(x: np.ndarray, rate: int = RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def _tone(seconds: float, amp: float, hz: float = 440.0) -> np.ndarray:
    t = np.arange(int(seconds * RATE), dtype=np.float32) / RATE
    return (amp * np.sin(2 * np.pi * hz * t)).astype(np.float32)


def install_sound_model(root: Path, labels: list[str] = LABELS) -> Manifest:
    """A model whose one patch per window scores mean |x| * 2, max x, max x."""
    store = ModelStore(root)
    store.ensure()
    graph = helper.make_graph(
        [
            helper.make_node("Abs", ["waveform"], ["a"]),
            helper.make_node("ReduceMean", ["a"], ["m"], axes=[0], keepdims=1),
            helper.make_node("Mul", ["m", "two"], ["m2"]),
            helper.make_node("ReduceMax", ["waveform"], ["p"], axes=[0], keepdims=1),
            helper.make_node("Concat", ["m2", "p", "p"], ["c"], axis=0),
            helper.make_node("Unsqueeze", ["c", "ax0"], ["out"]),
        ],
        "tiny-ears",
        [helper.make_tensor_value_info("waveform", TensorProto.FLOAT, ["n"])],
        [helper.make_tensor_value_info("out", TensorProto.FLOAT, [1, 3])],
        [
            helper.make_tensor("two", TensorProto.FLOAT, [1], [2.0]),
            helper.make_tensor("ax0", TensorProto.INT64, [1], [0]),
        ],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8
    m0 = Manifest.model_validate(_manifest())
    d = store.final_dir(m0)
    d.mkdir(parents=True, exist_ok=True)
    save(model, str(d / "model.onnx"))
    (d / "labels.txt").write_text("\n".join(labels) + "\n")
    files = []
    for f in m0.files:
        data = (d / f.path).read_bytes()
        files.append(
            {
                "path": f.path,
                "role": f.role.value,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
        )
    m = Manifest.model_validate(_manifest(files=files))
    store.manifest_path(m.name, m.version).write_text(dump_manifest(m))
    return m


def test_sound_scorer_hears_loudness_windows(tmp_path):
    m = install_sound_model(tmp_path / "models")
    sc = sound.SoundScorer(ModelStore(tmp_path / "models"), m, window_s=1, min_windows=2)
    assert sc.is_sound and sc.info.labels == LABELS and sc.spec is None
    # A loud bell in one second of four: not enough windows for "bell"...
    x = np.concatenate([_tone(1, 0.9), np.zeros(RATE * 3, np.float32)])
    got = sc.score(x)
    assert "bell" not in got and "hum" not in got
    # ...but the safety label takes the single loudest patch.
    assert got["child voice"] == pytest.approx(0.9, abs=1e-3)
    # The same bell through two windows counts.
    y = sc.score(np.concatenate([_tone(2, 0.9), np.zeros(RATE * 2, np.float32)]))
    assert y["bell"] == pytest.approx(0.9, abs=1e-3)


def test_a_sound_model_passes_its_self_test_on_generated_sounds(tmp_path, conn):
    m = install_sound_model(tmp_path / "models")
    ms.record(conn, m, ModelStatus.VERIFIED)
    res = run_self_test(conn, ModelStore(tmp_path / "models"), m)
    assert res["passed"] and res["generated"] == 5 and res["labels_on_safety_list"] == 1
    assert ms.status(conn, NAME, "1.0.0") is ModelStatus.TESTED


def test_a_tampered_sound_model_does_not_load(tmp_path):
    from siftar.models.store import ModelError

    m = install_sound_model(tmp_path / "models")
    store = ModelStore(tmp_path / "models")
    (store.final_dir(m) / "labels.txt").write_text("hum\nbell\n")
    with pytest.raises(ModelError):
        sound.SoundScorer(store, m)


# -- the score job --------------------------------------------------------------------------


@pytest.fixture
def senv(cfg, conn, breaker, clock, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["siftar"]["batch_size"] = 2
    raw["sound"] = {"window_s": 1, "min_windows": 2, "max_seconds": 30}
    c2 = Config.model_validate(raw)
    m = install_sound_model(tmp_path / "models")
    ms.record(conn, m, ModelStatus.ACTIVE)
    immich = MockImmich(n_images=2, n_videos=3)
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    yield c2, client, immich
    client.close()


def _got(conn, aid):  # noqa: ANN001, ANN202
    out = scores.get(conn, "main", aid, {NAME: "1.0.0"})
    return out[0].scores if out else None


@needs_ffmpeg
def test_sound_job_hears_videos_only(senv, conn, clock, logbuf):
    c2, client, immich = senv
    pics, vids = immich.asset_ids()[:2], immich.asset_ids()[2:]
    immich.videos[vids[0]] = _wav(_tone(3, 0.8))  # a long loud bell
    immich.videos[vids[1]] = _wav(np.zeros(RATE * 3, np.float32))  # silence
    immich.videos[vids[2]] = b"\x00\x00\x00 not a video at all"  # no sound ffmpeg can read
    _, res = run_score_job(conn, c2, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["pictures_skipped"] == 2 and c["videos_heard"] == 2 and c["videos_no_sound"] == 1
    assert c["assets_scored"] == 3 and c.get("assets_failed", 0) == 0
    assert _got(conn, vids[0])["bell"] == pytest.approx(0.8, abs=1e-2)
    assert _got(conn, vids[1]) == {}
    assert _got(conn, vids[2]) == {}  # done, with nothing heard: not tried again
    assert all(_got(conn, p) is None for p in pics)
    # Sound has no frames: never stored with frame scores, and never redone for them.
    assert scores.get(conn, "main", vids[0], {NAME: "1.0.0"})[0].frames is None
    _, again = run_score_job(conn, c2, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert again.report.counts().get("assets_scored", 0) == 0
    assert "videos_rescored_for_frames" not in again.report.counts()
    assert immich.writes == 0
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    for blob in (logbuf.getvalue(), res.report.to_json()):
        assert CANARY not in blob


@needs_ffmpeg
def test_download_errors_fail_and_retry(senv, conn, clock):
    c2, client, immich = senv
    for a in immich.asset_ids()[2:]:
        immich.videos.pop(a, None)  # no playback file: 404
    _, res = run_score_job(conn, c2, "main", client, NAME, sleep=clock.sleep, clock=clock)
    c = res.report.counts()
    assert c.get("videos_no_sound", 0) == 0 and c["assets_failed"] == 3
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0


def test_without_ffmpeg_nothing_is_heard(senv, conn, clock, monkeypatch):
    c2, client, immich = senv
    monkeypatch.setattr(sound.audio, "ffmpeg_path", lambda: None)
    _, res = run_score_job(conn, c2, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE and res.report.counts()["sound_needs_ffmpeg"] == 1
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0


@needs_ffmpeg
def test_auto_batches_ask_a_sound_model_only_about_videos(senv, conn):
    c2, client, immich = senv
    one = AssetScorer(conn, c2, "main", client, NAME)
    pic, vid = immich.asset_ids()[0], immich.asset_ids()[2]
    assert not one.runs_on(pic) and one.runs_on(vid)


# -- the safety gate and the tag plan --------------------------------------------------------

GATE = Mapping.model_validate(
    {
        "labels": [
            {"model": "example-tagger", "label": "sky", "tag": "Scene/Sky"},
            {"model": "example-detector", "label": "kite:large", "tag": "Object/Kite"},
            {"model": NAME, "label": "bell", "tag": "Sound/Bell"},
        ]
    }
)
GATE_V = {"example-tagger": "1.0.0", "example-detector": "1.0.0", NAME: "1.0.0"}


def _gate(conn, cfg, monkeypatch, safety):  # noqa: ANN001, ANN202
    monkeypatch.setattr(tjob, "safety_models", lambda c, v: frozenset(safety))
    monkeypatch.setattr(tjob, "detector_models", lambda c, v: frozenset({"example-detector"}))
    monkeypatch.setattr(tjob, "sound_models", lambda c, v: frozenset({NAME}))
    return tjob._Planner(conn, cfg, "main", GATE, GATE_V, None)


def _put(conn, asset, kind, model, sc, detector=False):  # noqa: ANN001
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
        conn.execute(
            "INSERT OR IGNORE INTO assets(instance, asset_id, type, seen_at)"
            " VALUES ('main', ?, ?, ?)",
            (asset, kind, utcnow()),
        )
        scores.put(conn, "main", asset, model, "1.0.0", sc, detector=detector)


def test_a_sound_model_never_holds_picture_detector_tags_forever(conn, cfg, monkeypatch):
    _put(conn, "p1", "image", "example-detector", {"kite:large": 0.9}, detector=True)
    _put(conn, "p1", "image", "example-tagger", {"sky": 0.1})
    pl = _gate(conn, cfg, monkeypatch, {"example-tagger", NAME})
    # The sound model can't hear a picture; the picture model's check is enough.
    assert pl.plan("p1").tags == {"Siftar/Object/Kite"}


def test_a_video_waits_for_the_sound_model_too(conn, cfg, monkeypatch):
    _put(conn, "v1", "video", "example-detector", {"kite:large": 0.9}, detector=True)
    _put(conn, "v1", "video", "example-tagger", {"sky": 0.1})
    pl = _gate(conn, cfg, monkeypatch, {"example-tagger", NAME})
    p = pl.plan("v1")
    assert p.tags == frozenset() and p.detector_held == 1
    _put(conn, "v1", "video", NAME, {"bell": 0.9})
    assert pl.plan("v1").tags == {"Siftar/Object/Kite", "Siftar/Sound/Bell"}


def test_a_sound_model_alone_never_unlocks_the_gate(conn, cfg, monkeypatch):
    _put(conn, "v1", "video", "example-detector", {"kite:large": 0.9}, detector=True)
    _put(conn, "v1", "video", NAME, {})
    _put(conn, "p1", "image", "example-detector", {"kite:large": 0.9}, detector=True)
    pl = _gate(conn, cfg, monkeypatch, {NAME})
    for a in ("v1", "p1"):
        p = pl.plan(a)
        assert p.tags == frozenset() and p.detector_held == 1


def test_a_child_sound_skips_the_whole_video(conn, cfg, monkeypatch):
    _put(conn, "v1", "video", "example-tagger", {"sky": 0.9})
    _put(conn, "v1", "video", NAME, {"bell": 0.9, "child voice": 0.25})
    p = _gate(conn, cfg, monkeypatch, {"example-tagger", NAME}).plan("v1")
    assert p.safety_skip and p.tags == frozenset()


def test_the_real_sound_model_set_reads_manifests(cfg, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    c2 = Config.model_validate(raw)
    install_sound_model(tmp_path / "models")
    assert tjob.sound_models(c2, {NAME: "1.0.0"}) == {NAME}
    assert tjob.safety_models(c2, {NAME: "1.0.0"}) == {NAME}  # "child voice" is on the list
    assert tjob.sound_models(c2, {"missing": "1.0.0"}) == frozenset()


# -- end to end: mapping -> dry run -> live -> undo ---------------------------------------------


def _three(immich):  # noqa: ANN001, ANN202
    vids = immich.asset_ids()[2:]
    immich.videos[vids[0]] = _wav(_tone(3, 0.8))  # bell all through
    immich.videos[vids[1]] = _wav(np.concatenate([_tone(1, 0.3), np.zeros(RATE * 2, "f4")]))
    immich.videos[vids[2]] = _wav(_tone(3, 0.6))
    return vids


def _bell_mapping(tmp_path: Path) -> Path:
    mapping = tmp_path / "mapping.toml"
    mapping.write_text(
        f'[[labels]]\nmodel = "{NAME}"\nlabel = "bell"\ntag = "Sound/Bell"\nthreshold = 0.5\n'
    )
    return mapping


@needs_ffmpeg
def test_a_sound_that_trips_the_safety_list_skips_every_tag(senv, conn, clock, tmp_path):
    c2, client, immich = senv
    _three(immich)
    run_score_job(conn, c2, "main", client, NAME, sleep=clock.sleep, clock=clock)
    kw = {"mapping_path": _bell_mapping(tmp_path), "sleep": clock.sleep, "clock": clock}
    _, dry = run_tag_job(conn, c2, "main", client, **kw)
    # Every video's "child voice" peak (0.3..0.8) is over the safety line.
    assert dry.report.counts()["assets_safety_skipped"] == 3
    assert immich.writes == 0


@needs_ffmpeg
def test_sound_tags_dry_run_live_and_undo(senv, conn, clock, tmp_path, logbuf):
    c2, client, immich = senv
    install_sound_model(tmp_path / "models", labels=["hum", "bell", "gong"])
    vids = _three(immich)
    run_score_job(conn, c2, "main", client, NAME, sleep=clock.sleep, clock=clock)
    kw = {"mapping_path": _bell_mapping(tmp_path), "sleep": clock.sleep, "clock": clock}
    _, dry = run_tag_job(conn, c2, "main", client, **kw)
    assert immich.writes == 0
    job, res = run_tag_job(conn, c2, "main", client, live=True, **kw)
    assert res.state is JobState.DONE
    tagged = [a for a in vids if "Siftar/Sound/Bell" in immich.tag_values(a)]
    assert tagged == [vids[0], vids[2]]  # the short bell is in one window only
    run_undo(conn, c2, "main", client, job, sleep=clock.sleep, clock=clock)
    run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    assert not any("Siftar/Sound/Bell" in immich.tag_values(a) for a in vids)
    for blob in (logbuf.getvalue(), res.report.to_json()):
        assert "bell" not in blob.lower() and CANARY not in blob


def test_the_worker_tests_a_new_sound_model_on_generated_sounds(cfg, conn, tmp_path):
    from siftar.models.switch import test_new_versions

    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    c2 = Config.model_validate(raw)
    m = install_sound_model(tmp_path / "models")
    ms.record(conn, m, ModelStatus.VERIFIED)
    counts = test_new_versions(conn, c2, ModelStore(tmp_path / "models"))
    assert counts == {"tested": 1, "ready": 1, "held": 0}


def test_a_silent_video_still_counts_as_heard_at_the_gate(conn, cfg, monkeypatch):
    _put(conn, "v1", "video", "example-detector", {"kite:large": 0.9}, detector=True)
    _put(conn, "v1", "video", "example-tagger", {"sky": 0.1})
    _put(conn, "v1", "video", NAME, {})  # no sound track, or silence: stored empty
    p = _gate(conn, cfg, monkeypatch, {"example-tagger", NAME}).plan("v1")
    assert p.tags == {"Siftar/Object/Kite"} and p.detector_held == 0


@needs_ffmpeg
def test_no_sound_track_video_unlocks_its_gate_end_to_end(senv, conn, clock, monkeypatch):
    c2, client, immich = senv
    vid = immich.asset_ids()[2]
    immich.videos[vid] = b"\x00\x00\x00 not a video at all"
    run_score_job(conn, c2, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert _got(conn, vid) == {}
    _put(conn, vid, "video", "example-detector", {"kite:large": 0.9}, detector=True)
    _put(conn, vid, "video", "example-tagger", {"sky": 0.1})
    p = _gate(conn, c2, monkeypatch, {"example-tagger", NAME}).plan(vid)
    assert p.tags == {"Siftar/Object/Kite"}
