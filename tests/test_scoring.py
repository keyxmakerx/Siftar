"""Scoring: labels, safe decoding, input tensors, the scorer, the score job and self-test.

The model is a tiny generated ONNX graph that scores the average colour of
a picture. Pictures are generated flat colours. No real photos are used.
"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import numpy as np
import pytest
from onnx import TensorProto, helper, save
from PIL import Image

from sifter.config import Config
from sifter.db import tx, utcnow
from sifter.failures import AssetFault, ErrorCode
from sifter.instances import make_client
from sifter.inventory import run_inventory
from sifter.jobs import JobState
from sifter.models import store as ms
from sifter.models.manifest import InputSpec, LabelsSpec, Manifest
from sifter.models.store import ModelError, ModelStatus, ModelStore
from sifter.scoring import imaging
from sifter.scoring.job import run_score_job
from sifter.scoring.labels import load_labels
from sifter.scoring.scorer import Scorer, pick_backend
from sifter.scoring.selftest import run_self_test
from sifter.tagging import scores
from sifter.tagging.job import run_tag_job
from sifter.testing.mock_immich import CANARY, MockImmich

NAME = "example-tagger"
LABELS = ["sky", "grass", "sunset", "night", "snow", "cloud"]
#            r     g     b   (mean colour, 0..1)
W = np.array(
    [
        [-6, -2, 8],  # sky: blue
        [-4, 8, -4],  # grass: green
        [8, -2, -6],  # sunset: red
        [-6, -6, -6],  # night: dark
        [3, 3, 3],  # snow: bright
        [0, 0, 0],  # cloud: always 0.5 - bias
    ],
    dtype=np.float32,
).T
B = np.array([-1, -1, -1, 3, -6, -0.5], dtype=np.float32)


def _sha(p: Path) -> tuple[str, int]:
    data = p.read_bytes()
    return hashlib.sha256(data).hexdigest(), len(data)


def install_model(root: Path, *, labels=LABELS, version="1.0.0", layout="nhwc") -> Manifest:
    """Write a tiny model and its labels into a store, as the fetcher would."""
    store = ModelStore(root)
    store.ensure()
    shape = ["batch", 32, 32, 3] if layout == "nhwc" else ["batch", 3, 32, 32]
    axes = [1, 2] if layout == "nhwc" else [2, 3]
    graph = helper.make_graph(
        [
            helper.make_node("ReduceMean", ["x", "axes"], ["m"], keepdims=0),
            helper.make_node("MatMul", ["m", "w"], ["h"]),
            helper.make_node("Add", ["h", "b"], ["z"]),
        ],
        "tiny-tagger",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, shape)],
        [helper.make_tensor_value_info("z", TensorProto.FLOAT, ["batch", len(LABELS)])],
        [
            helper.make_tensor("axes", TensorProto.INT64, [2], axes),
            helper.make_tensor("w", TensorProto.FLOAT, list(W.shape), W.flatten().tolist()),
            helper.make_tensor("b", TensorProto.FLOAT, [len(B)], B.tolist()),
        ],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 18)])
    model.ir_version = 9
    m0 = Manifest.model_validate(
        {
            "name": NAME,
            "version": version,
            "task": "tag",
            "format": "onnx",
            "output": "multilabel",
            "license": "mit",
            "source": {"repo": "example-org/tiny-tagger", "revision": "0" * 40},
            "files": [
                {"path": "model.onnx", "role": "model"},
                {"path": "labels.csv", "role": "labels"},
            ],
            "input": {"size": 32, "layout": layout, "scale": 1 / 255, "activation": "sigmoid"},
            "labels": {"category": "category", "category_names": {"0": "general"}},
        }
    )
    d = store.final_dir(m0)
    d.mkdir(parents=True, exist_ok=True)
    save(model, str(d / "model.onnx"))
    (d / "labels.csv").write_text(
        "tag_id,name,category\n" + "".join(f"{i},{n},0\n" for i, n in enumerate(labels))
    )
    files = []
    for f in m0.files:
        sha, size = _sha(d / f.path)
        files.append({"path": f.path, "role": f.role.value, "sha256": sha, "bytes": size})
    m = m0.model_copy(update={"files": [type(m0.files[0]).model_validate(x) for x in files]})
    from sifter.models.manifest import dump_manifest

    store.manifest_path(m.name, m.version).write_text(dump_manifest(m))
    return store.get_manifest(m.name, m.version)


def png(color, size=(64, 48), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


# -- labels -------------------------------------------------------------------


def test_labels_csv_txt_json(tmp_path):
    (tmp_path / "l.csv").write_text("name,category\nsky,0\nfox,4\nsky,0\n")
    names, cats = load_labels(
        tmp_path / "l.csv", LabelsSpec(category="category", category_names={"0": "general"})
    )
    assert names == ["sky", "fox", "sky"] and cats == {"sky": "general", "fox": "4"}
    (tmp_path / "l.txt").write_text("a\n\nb\n")
    assert load_labels(tmp_path / "l.txt", None)[0] == ["a", "b"]
    (tmp_path / "l.json").write_text('[{"name": "a", "category": "x"}, "b"]')
    assert load_labels(tmp_path / "l.json", LabelsSpec(category="category")) == (
        ["a", "b"],
        {"a": "x"},
    )


@pytest.mark.parametrize("body,suffix", [("", ".txt"), ("{}", ".json"), ("x,y\n1,2\n", ".csv")])
def test_labels_bad_files(tmp_path, body, suffix):
    p = tmp_path / f"l{suffix}"
    p.write_text(body)
    with pytest.raises(ModelError):
        load_labels(p, None)


# -- decoding and input tensors -----------------------------------------------


def test_decode_png_jpeg_and_alpha():
    assert imaging.decode(png((10, 20, 30))).getpixel((0, 0)) == (10, 20, 30)
    img = imaging.decode(png((255, 0, 0, 0), mode="RGBA"))
    assert img.mode == "RGB" and img.getpixel((0, 0)) == (255, 255, 255)
    buf = io.BytesIO()
    Image.new("RGB", (2000, 1500), (0, 0, 255)).save(buf, "JPEG")
    small = imaging.decode(buf.getvalue(), target=256)
    assert max(small.size) < 2000  # JPEG draft mode decodes small


@pytest.mark.parametrize("data", [b"", b"not an image", png((1, 2, 3))[:40]])
def test_decode_garbage_is_an_asset_fault(data):
    with pytest.raises(AssetFault) as ei:
        imaging.decode(data)
    assert ei.value.code is ErrorCode.DECODE


def test_decode_pixel_limit(monkeypatch):
    monkeypatch.setattr(imaging, "MAX_PIXELS", 100)
    with pytest.raises(AssetFault):
        imaging.decode(png((0, 0, 0), size=(20, 20)))


def test_prepare_layouts_and_resize():
    img = Image.new("RGB", (40, 20), (255, 0, 0))
    a = imaging.prepare(img, InputSpec(size=16))
    assert a.shape == (1, 16, 16, 3) and a.dtype == np.float32
    assert a[0, 0, 0].tolist() == [255, 255, 255]  # padded corner
    assert a[0, 8, 8].tolist() == [255, 0, 0]
    b = imaging.prepare(
        img, InputSpec(size=16, layout="nchw", channels="bgr", scale=1 / 255, resize="crop")
    )
    assert b.shape == (1, 3, 16, 16)
    assert b[0, :, 0, 0].tolist() == [0, 0, 1]
    c = imaging.prepare(
        img,
        InputSpec(
            size=16, resize="squash", mean=(0.5, 0.5, 0.5), std=(0.5, 0.5, 0.5), scale=1 / 255
        ),
    )
    assert c[0, 0, 0].tolist() == [1, -1, -1]


# -- scorer -------------------------------------------------------------------


@pytest.mark.parametrize("layout", ["nhwc", "nchw"])
def test_scorer_scores_colours(tmp_path, layout):
    m = install_model(tmp_path, layout=layout)
    sc = Scorer(ModelStore(tmp_path), m)
    blue = sc.score(Image.new("RGB", (64, 64), (20, 60, 230)))
    assert blue["sky"] > 0.9 and blue.get("grass", 0) < 0.1
    dark = sc.score(Image.new("RGB", (64, 64), (0, 0, 0)))
    assert dark["night"] > 0.9
    assert all(0.05 <= v <= 1 for v in dark.values())  # tiny scores are not kept


def test_scorer_refuses_a_tampered_file(tmp_path):
    m = install_model(tmp_path)
    store = ModelStore(tmp_path)
    (store.final_dir(m) / "labels.csv").write_text("name\nsky\n")
    with pytest.raises(ModelError):
        Scorer(store, m)


def test_scorer_refuses_labels_that_do_not_fit(tmp_path):
    m = install_model(tmp_path, labels=LABELS[:4])
    sc = Scorer(ModelStore(tmp_path), m)
    with pytest.raises(ModelError) as ei:
        sc.score(Image.new("RGB", (8, 8)))
    assert ei.value.code is ErrorCode.MODEL_OUTPUT


def test_backend_pick(cfg, conn):
    assert pick_backend(conn, cfg, NAME).value == "cpu"
    with tx(conn):
        conn.execute("INSERT INTO kv(key, value) VALUES (?, 'vulkan')", (f"accel.pick.{NAME}",))
    assert pick_backend(conn, cfg, NAME).value == "vulkan"
    raw = cfg.model_dump(mode="json")
    raw["accel"]["backend"] = "cpu"
    assert pick_backend(conn, Config.model_validate(raw), NAME).value == "cpu"


# -- self-test ----------------------------------------------------------------


def test_self_test_generated_pictures(tmp_path, conn):
    m = install_model(tmp_path)
    ms.record(conn, m, ModelStatus.VERIFIED)
    res = run_self_test(conn, ModelStore(tmp_path), m)
    assert res["passed"] and res["generated_bad"] == 0 and res["labels"] == 6
    assert ms.status(conn, m.name, m.version) is ModelStatus.TESTED


def test_self_test_with_test_pictures(tmp_path, conn):
    m = install_model(tmp_path)
    ms.record(conn, m, ModelStatus.VERIFIED)
    pics = tmp_path / "pics"
    pics.mkdir()
    (pics / "blue.png").write_bytes(png((20, 60, 230)))
    (pics / "green.png").write_bytes(png((20, 230, 40)))
    (pics / "expect.toml").write_text('"blue.png" = ["sky"]\n"green.png" = ["grass"]\n')
    assert run_self_test(conn, ModelStore(tmp_path), m, images=pics)["passed"]
    (pics / "expect.toml").write_text('"blue.png" = ["sunset"]\n"green.png" = ["snow"]\n')
    ms.record(conn, m, ModelStatus.VERIFIED)
    res = run_self_test(conn, ModelStore(tmp_path), m, images=pics)
    assert not res["passed"] and res["expected_labels_hit"] == 0
    assert ms.status(conn, m.name, m.version) is ModelStatus.HELD


def test_self_test_counts_safety_labels(tmp_path, conn):
    m = install_model(tmp_path, labels=["sky", "grass", "sunset", "night", "child", "cloud"])
    ms.record(conn, m, ModelStatus.VERIFIED)
    res = run_self_test(conn, ModelStore(tmp_path), m)
    assert res["labels_on_safety_list"] == 1
    assert res["generated_safety_skips"] >= 1  # "child" fires on bright pictures here


def test_self_test_load_failure_holds(tmp_path, conn):
    m = install_model(tmp_path)
    ms.record(conn, m, ModelStatus.VERIFIED)
    (ModelStore(tmp_path).final_dir(m) / "model.onnx").write_bytes(b"broken")
    res = run_self_test(conn, ModelStore(tmp_path), m)
    assert not res["passed"] and res["load_failed"] == 1


# -- score job and the whole pipeline ------------------------------------------


@pytest.fixture
def scored_env(cfg, conn, breaker, clock, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["sifter"]["batch_size"] = 4
    raw["video"] = {"enabled": False}  # videos have their own tests
    c2 = Config.model_validate(raw)
    m = install_model(tmp_path / "models")
    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, ?, '[]', 'hf:x/y@0', 'active', ?)",
            (m.name, m.version, utcnow()),
        )
    immich = MockImmich(n_images=6, n_videos=2)
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    yield c2, client, immich, m
    client.close()


def test_score_job(scored_env, conn, clock):
    cfg, client, immich, m = scored_env
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    assert res.report["assets_scored"] == 6  # videos are not scored by an image model
    n = conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
    assert n == 6
    _, again = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert again.report["assets_scored"] == 0
    assert immich.writes == 0


def test_score_job_bad_preview_fails_one_asset(scored_env, conn, clock):
    cfg, client, immich, m = scored_env
    ids = immich.asset_ids()
    immich.previews[ids[0]] = b"\xff\xd8 not really a jpeg"
    immich.asset_status[ids[1]] = 404
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    assert res.report["assets_scored"] == 4 and res.report["assets_failed"] == 2
    assert res.report["error.decode"] == 1


def test_score_job_needs_an_active_model(scored_env, conn, clock):
    cfg, client, immich, m = scored_env
    with pytest.raises(ModelError):
        run_score_job(conn, cfg, "main", client, "other-model")


def test_pipeline_score_then_tag(scored_env, conn, clock, tmp_path, logbuf):
    cfg, client, immich, m = scored_env
    # Every generated preview is mostly one bright colour, so "cloud" (always
    # about 0.38) is the steady label; map it, plus a category rule.
    mapping = tmp_path / "mapping.toml"
    mapping.write_text(
        '[[labels]]\nmodel = "example-tagger"\nlabel = "cloud"\ntag = "Scene/Cloud"\n'
        "threshold = 0.3\n"
        '[[categories]]\nmodel = "example-tagger"\ncategory = "general"\nfamily = "Look"\n'
        "threshold = 0.5\n"
    )
    run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    kw = {"mapping_path": mapping, "sleep": clock.sleep, "clock": clock}
    run_tag_job(conn, cfg, "main", client, **kw)
    _, res = run_tag_job(conn, cfg, "main", client, live=True, **kw)
    assert res.state is JobState.DONE
    for aid in immich.asset_ids()[:6]:
        assert "Sifter/Scene/Cloud" in immich.tag_values(aid)
    assert res.report["tags_added"] >= 6
    # The preview's metadata carried the canary; none of it got anywhere.
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    for blob in (logbuf.getvalue(), res.report.to_json(), cfg.db_path.read_bytes()):
        data = blob.encode() if isinstance(blob, str) else blob
        assert CANARY.encode() not in data


def test_stored_scores_round_trip(conn, cfg):
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
        conn.execute(
            "INSERT INTO assets(instance, asset_id, type, seen_at)"
            " VALUES ('main', 'a1', 'image', ?)",
            (utcnow(),),
        )
        scores.put(conn, "main", "a1", NAME, "1", {"sky": 0.912345})
    out = scores.get(conn, "main", "a1", {NAME: "1"})
    assert out[0].scores == {"sky": 0.9123}
