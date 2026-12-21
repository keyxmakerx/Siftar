"""Detectors (boxes -> per-class scores) and "needs N models to agree".

Every class name here is made up. Boxes are synthetic numbers; the tiny model
is generated in the test and never sees a real picture.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from siftar.db import tx, utcnow
from siftar.failures import SiftarError
from siftar.models.manifest import (
    DetectSpec,
    InputSpec,
    Manifest,
    ManifestError,
    Resize,
)
from siftar.models.store import ModelError, ModelStore
from siftar.scoring import detect
from siftar.scoring.labels import parse_class_names
from siftar.tagging import job as tjob
from siftar.tagging import scores
from siftar.tagging.plan import ModelScores, plan_tags
from siftar.tagging.vocab import Mapping

CLASSES = ["kite", "lantern"]
SPEC = DetectSpec(conf_min=0.25, iou=0.45, max_boxes=100, large_share=0.15)


def _out(rows: list[list[float]], n_classes: int = 2) -> np.ndarray:
    """Rows of cx, cy, w, h, class scores -> the usual [1, 4 + C, N] output."""
    a = np.asarray(rows, dtype=np.float32).reshape(-1, 4 + n_classes)
    return a.T[None, ...]


# -- decoding and NMS -----------------------------------------------------------------


def test_pseudo_labels_are_three_per_class_in_order():
    assert detect.pseudo_labels(CLASSES) == [
        "kite",
        "kite:count>=2",
        "kite:large",
        "lantern",
        "lantern:count>=2",
        "lantern:large",
    ]


def test_decode_accepts_both_axis_orders():
    rows = [[50, 50, 20, 10, 0.9, 0.1], [10, 10, 4, 4, 0.2, 0.7]]
    b1, s1 = detect.decode_yolov8(_out(rows), 2)
    b2, s2 = detect.decode_yolov8(np.asarray(rows, dtype=np.float32)[None, ...], 2)
    assert np.allclose(b1, b2) and np.allclose(s1, s2)
    assert np.allclose(b1[0], [40, 45, 60, 55])


def test_decode_refuses_a_class_list_that_does_not_fit():
    with pytest.raises(ModelError):
        detect.decode_yolov8(np.zeros((1, 9, 30), np.float32), 2)


def test_decode_refuses_non_finite_output():
    out = _out([[1, 1, 1, 1, np.nan, 0.5]])
    with pytest.raises(SiftarError):
        detect.decode_yolov8(out, 2)


def test_nms_drops_overlapping_and_keeps_separate_boxes():
    boxes = np.asarray([[0, 0, 10, 10], [1, 1, 11, 11], [50, 50, 60, 60]], np.float32)
    conf = np.asarray([0.8, 0.9, 0.5], np.float32)
    assert detect.nms(boxes, conf, 0.45, 10) == [1, 2]
    assert detect.nms(boxes, conf, 0.45, 1) == [1]


def test_letterbox_frame_leaves_out_the_padding():
    spec = InputSpec(size=100, resize=Resize.PAD)
    f = detect.content_frame(200, 100, spec)  # wide: padded above and below
    assert (f.left, f.top, f.width, f.height) == (0, 25, 100, 50)
    assert detect.content_frame(200, 100, InputSpec(size=100, resize=Resize.SQUASH)).top == 0


def test_box_scores_count_large_and_threshold():
    spec = InputSpec(size=100, resize=Resize.PAD)
    frame = detect.content_frame(200, 100, spec)  # picture is 100 x 50 inside the input
    rows = [
        [20, 50, 10, 10, 0.9, 0.0],  # kite, small
        [70, 50, 10, 10, 0.6, 0.0],  # kite, small, far away: a second kite
        [21, 50, 10, 10, 0.5, 0.0],  # kite, a duplicate of the first: suppressed
        [50, 50, 60, 60, 0.0, 0.8],  # lantern, big; half of it is in the padding
        [90, 10, 8, 8, 0.0, 0.1],  # lantern, below conf_min
    ]
    b, s = detect.decode_yolov8(_out(rows), 2)
    y = detect.class_scores(b, s, CLASSES, frame, SPEC)
    got = dict(zip(detect.pseudo_labels(CLASSES), y.tolist(), strict=True))
    assert got["kite"] == pytest.approx(0.9)
    assert got["kite:count>=2"] == pytest.approx(0.6)  # not 0.5: that one was a duplicate
    assert got["kite:large"] == 0.0
    assert got["lantern"] == pytest.approx(0.8)
    assert got["lantern:count>=2"] == 0.0
    # Clipped to the picture: 60 x 50 of 100 x 50 = 60 %.
    assert got["lantern:large"] == pytest.approx(0.8)


def test_a_box_only_in_the_padding_is_never_large():
    spec = InputSpec(size=100, resize=Resize.PAD)
    frame = detect.content_frame(200, 100, spec)
    b, s = detect.decode_yolov8(_out([[50, 10, 90, 18, 0.9, 0.0]]), 2)
    got = detect.class_scores(b, s, CLASSES, frame, SPEC)
    assert got[0] == pytest.approx(0.9) and got[2] == 0.0


def test_no_boxes_means_all_zero():
    b, s = detect.decode_yolov8(np.zeros((1, 6, 0), np.float32), 2)
    assert not detect.class_scores(b, s, CLASSES, detect.Frame(0, 0, 10, 10), SPEC).any()


# -- class names from model metadata (untrusted) --------------------------------------


def test_class_names_from_a_yolo_dict_or_a_json_list():
    assert parse_class_names("{0: 'kite', 1: 'lantern'}") == CLASSES
    assert parse_class_names('["kite", "lantern"]') == CLASSES


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "{0: 'kite', 2: 'lantern'}",  # gap
        "{0: 'kite', 1: 'kite'}",  # duplicate
        "['kite:large']",  # a faked pseudo-label suffix
        "['kite/lantern']",
        "['" + "k" * 65 + "']",
        "[" + ", ".join(f"'c{i}'" for i in range(1001)) + "]",
        "__import__('os').getcwd()",  # never evaluated
        "[1, 2]",
        "{'a': 'kite'}",
        "[" * 100_000 + "]" * 100_000,  # too deep for the parser
    ],
)
def test_bad_class_names_are_refused(raw):
    with pytest.raises(ModelError):
        parse_class_names(raw)


# -- manifests ------------------------------------------------------------------------


def _manifest(**over) -> dict:
    m = {
        "name": "example-detector",
        "version": "1.0.0",
        "task": "detect",
        "format": "onnx",
        "output": "detections",
        "license": "MIT",
        "source": {"repo": "example-org/example-detector", "revision": "0" * 40},
        "files": [{"path": "model.onnx", "role": "model"}],
        "input": {"size": 32, "layout": "nchw", "scale": 1 / 255, "pad": [114, 114, 114]},
        "labels": {"metadata_key": "names"},
        "detect": {},
    }
    m.update(over)
    return m


def test_a_detector_manifest_is_accepted():
    m = Manifest.model_validate(_manifest())
    assert m.detect is not None and m.labels_file() is None


@pytest.mark.parametrize(
    "over",
    [
        {"output": "multilabel"},
        {"format": "gguf", "files": [{"path": "model.gguf", "role": "model"}]},
        {"input": None},
        {"labels": None},
        {"files": [{"path": "model.pt", "role": "model"}]},
        {
            "files": [
                {"path": "model.onnx", "role": "model"},
                {"path": "labels.txt", "role": "labels"},
            ]
        },  # metadata names and a labels file: pick one
    ],
)
def test_bad_detector_manifests_are_refused(over):
    with pytest.raises((ManifestError, ValueError)):
        Manifest.model_validate(_manifest(**over))


def test_detection_settings_are_only_for_detectors():
    with pytest.raises((ManifestError, ValueError)):
        Manifest.model_validate(_manifest(task="tag", output="multilabel"))


# -- a tiny generated detector, end to end --------------------------------------------


def _tiny_detector(path: Path, names: str) -> None:
    """A model that ignores its input and always finds the same two boxes."""
    import onnx
    from onnx import TensorProto, helper

    rows = np.asarray([[8, 16, 6, 6, 0.9, 0.0], [24, 16, 20, 20, 0.0, 0.7]], dtype=np.float32).T[
        None, ...
    ]
    x = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 32, 32])
    y = helper.make_tensor_value_info("output0", TensorProto.FLOAT, list(rows.shape))
    const = helper.make_node(
        "Constant", [], ["boxes"], value=onnx.numpy_helper.from_array(rows, "rows")
    )
    zero = helper.make_node("ReduceSum", ["images"], ["s"], keepdims=0)
    mul = helper.make_node("Mul", ["s", "zero_f"], ["z"])
    add = helper.make_node("Add", ["boxes", "z"], ["output0"])
    zf = onnx.numpy_helper.from_array(np.asarray(0.0, np.float32), "zero_f")
    g = helper.make_graph([const, zero, mul, add], "tiny", [x], [y], initializer=[zf])
    model = helper.make_model(g, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8
    helper.set_model_props(model, {"names": names})
    onnx.save(model, path)


@pytest.fixture
def tiny(tmp_path: Path):
    src = tmp_path / "src.onnx"
    _tiny_detector(src, "{0: 'kite', 1: 'lantern'}")
    data = src.read_bytes()
    m = Manifest.model_validate(
        _manifest(
            files=[
                {
                    "path": "model.onnx",
                    "role": "model",
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "bytes": len(data),
                }
            ]
        )
    )
    store = ModelStore(tmp_path / "models")
    d = store.final_dir(m)
    d.mkdir(parents=True)
    (d / "model.onnx").write_bytes(data)
    return store, m


def test_scorer_runs_a_detector_and_keeps_only_scores(tiny):
    from siftar.scoring.scorer import Scorer

    store, m = tiny
    sc = Scorer(store, m)
    assert sc.is_detector and sc.info.labels == detect.pseudo_labels(CLASSES)
    got = sc.score(Image.new("RGB", (64, 64), (40, 120, 200)))
    assert set(got) == {"kite", "lantern", "lantern:large"}
    assert got["kite"] == pytest.approx(0.9) and got["lantern:large"] == pytest.approx(0.7)
    assert all(isinstance(v, float) for v in got.values())  # numbers only, no boxes


def test_detector_passes_the_self_test_on_generated_pictures(tiny):
    from siftar.scoring.selftest import run_self_test

    store, m = tiny
    res = run_self_test(None, store, m, record=False)
    assert res["passed"] and res["labels"] == 6 and res["labels_on_safety_list"] == 0


def test_a_detector_with_bad_metadata_names_does_not_load(tmp_path: Path):
    from siftar.scoring.scorer import Scorer

    src = tmp_path / "bad.onnx"
    _tiny_detector(src, "{0: 'kite:large', 1: 'lantern'}")
    data = src.read_bytes()
    m = Manifest.model_validate(
        _manifest(
            files=[
                {
                    "path": "model.onnx",
                    "role": "model",
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "bytes": len(data),
                }
            ]
        )
    )
    store = ModelStore(tmp_path / "models")
    store.final_dir(m).mkdir(parents=True)
    (store.final_dir(m) / "model.onnx").write_bytes(data)
    with pytest.raises(ModelError):
        Scorer(store, m)


# -- detector tags fail closed --------------------------------------------------------

MAPPING = Mapping.model_validate(
    {
        "labels": [
            {"model": "example-tagger", "label": "sky", "tag": "Scene/Sky"},
            {"model": "example-detector", "label": "kite:large", "tag": "Object/Kite"},
        ]
    }
)
VERSIONS = {"example-tagger": "1.0.0", "example-detector": "1.0.0"}


def _planner(conn, cfg, monkeypatch, *, safety: set[str]):  # noqa: ANN001, ANN202
    monkeypatch.setattr(tjob, "safety_models", lambda c, v: frozenset(safety))
    monkeypatch.setattr(tjob, "detector_models", lambda c, v: frozenset({"example-detector"}))
    return tjob._Planner(conn, cfg, "main", MAPPING, VERSIONS, None)


def _put(conn, asset: str, model: str, sc: dict[str, float], detector: bool = False) -> None:  # noqa: ANN001
    with tx(conn):
        conn.execute("INSERT OR IGNORE INTO instances(id) VALUES ('main')")
        conn.execute(
            "INSERT OR IGNORE INTO assets(instance, asset_id, type, seen_at)"
            " VALUES ('main', ?, 'image', ?)",
            (asset, utcnow()),
        )
        scores.put(conn, "main", asset, model, "1.0.0", sc, detector=detector)


def test_no_safety_model_means_no_detector_tag(conn, cfg, monkeypatch):
    _put(conn, "a1", "example-tagger", {"sky": 0.9})
    _put(conn, "a1", "example-detector", {"kite:large": 0.9}, detector=True)
    p = _planner(conn, cfg, monkeypatch, safety=set()).plan("a1")
    assert p.tags == {"Siftar/Scene/Sky"} and p.detector_held == 1


def test_detector_tag_waits_for_the_safety_model_to_score_the_item(conn, cfg, monkeypatch):
    _put(conn, "a1", "example-detector", {"kite:large": 0.9}, detector=True)
    pl = _planner(conn, cfg, monkeypatch, safety={"example-tagger"})
    p = pl.plan("a1")
    assert p.tags == frozenset() and p.detector_held == 1
    _put(conn, "a1", "example-tagger", {"sky": 0.1})
    assert pl.plan("a1").tags == {"Siftar/Object/Kite"}


def test_a_detector_never_counts_as_the_safety_model(conn, cfg, monkeypatch):
    _put(conn, "a1", "example-detector", {"kite:large": 0.9}, detector=True)
    p = _planner(conn, cfg, monkeypatch, safety={"example-detector"}).plan("a1")
    assert p.tags == frozenset() and p.detector_held == 1


def test_marked_detector_scores_are_held_even_without_a_manifest(conn, cfg, monkeypatch):
    # The manifest can't be read (detector_models misses it); the stored mark still holds.
    monkeypatch.setattr(tjob, "safety_models", lambda c, v: frozenset())
    monkeypatch.setattr(tjob, "detector_models", lambda c, v: frozenset())
    _put(conn, "a1", "example-detector", {"kite:large": 0.9}, detector=True)
    p = tjob._Planner(conn, cfg, "main", MAPPING, VERSIONS, None).plan("a1")
    assert p.tags == frozenset() and p.detector_held == 1


def test_safety_hold_comes_first(conn, cfg, monkeypatch):
    from siftar.tagging.safety import hold

    _put(conn, "a1", "example-tagger", {"sky": 0.9})
    _put(conn, "a1", "example-detector", {"kite:large": 0.9}, detector=True)
    with tx(conn):
        hold(conn, "main", "a1", "ocr")
    p = _planner(conn, cfg, monkeypatch, safety={"example-tagger"}).plan("a1")
    assert p.safety_skip and p.tags == frozenset()


def test_a_held_back_detector_output_is_still_safety_checked(conn, cfg, monkeypatch):
    _put(conn, "a1", "example-tagger", {"sky": 0.9})
    _put(conn, "a1", "example-detector", {"child": 0.5}, detector=True)
    p = _planner(conn, cfg, monkeypatch, safety=set()).plan("a1")
    assert p.safety_skip and p.tags == frozenset()


# -- agreement ------------------------------------------------------------------------


def _agree(**extra) -> Mapping:
    return Mapping.model_validate(
        {
            "labels": [
                {"model": "tagger-a", "label": "sky", "tag": "Scene/Sky"},
                {"model": "tagger-a", "label": "clouds", "tag": "Scene/Sky"},
                {"model": "tagger-b", "label": "sky", "tag": "Scene/Sky"},
                {"model": "tagger-c", "label": "sky", "tag": "Scene/Sky"},
                {"model": "tagger-a", "label": "dog", "tag": "Animal/Dog"},
            ],
            **extra,
        }
    )


OUTS = [
    ModelScores("tagger-a", {"sky": 0.9, "clouds": 0.8, "dog": 0.9}),
    ModelScores("tagger-b", {"sky": 0.6}),
    ModelScores("tagger-c", {"sky": 0.2}),  # below the 0.35 default threshold
]


def _plan(m: Mapping):  # noqa: ANN202
    return plan_tags(OUTS, m, parent="Siftar", max_per_asset=10)


def test_default_is_any_one_model():
    p = _plan(_agree())
    assert p.tags == {"Siftar/Scene/Sky", "Siftar/Animal/Dog"} and p.short_of_agreement == 0


def test_two_models_must_agree_and_labels_of_one_model_count_once():
    p = _plan(_agree(min_sources={"Scene/Sky": 2, "Animal/Dog": 2}))
    assert p.tags == {"Siftar/Scene/Sky"} and p.short_of_agreement == 1


def test_three_models_asked_but_only_two_pass():
    p = _plan(_agree(min_sources={"Scene/Sky": 3}))
    assert p.tags == {"Siftar/Animal/Dog"} and p.short_of_agreement == 1


def test_family_setting_and_per_tag_override():
    m = _agree(families={"Scene": {"min_sources": 3}, "Animal": {"min_sources": 2}})
    assert _plan(m).tags == frozenset()
    m = _agree(
        families={"Scene": {"min_sources": 3}, "Animal": {"min_sources": 2}},
        min_sources={"Scene/Sky": 2},
    )
    assert _plan(m).tags == {"Siftar/Scene/Sky"}


def test_agreeing_tag_takes_the_nth_best_score():
    # Sky: tagger-a 0.9, tagger-b 0.6. With max 1 per family and 2 needed, its
    # score is 0.6, which loses to a 0.7 tag in the same family.
    m = Mapping.model_validate(
        {
            "families": {"Scene": {"max": 1}},
            "labels": [
                {"model": "tagger-a", "label": "sky", "tag": "Scene/Sky"},
                {"model": "tagger-b", "label": "sky", "tag": "Scene/Sky"},
                {"model": "tagger-a", "label": "lake", "tag": "Scene/Lake"},
            ],
            "min_sources": {"Scene/Sky": 2},
        }
    )
    outs = [
        ModelScores("tagger-a", {"sky": 0.9, "lake": 0.7}),
        ModelScores("tagger-b", {"sky": 0.6}),
    ]
    assert plan_tags(outs, m, parent="Siftar", max_per_asset=10).tags == {"Siftar/Scene/Lake"}


@pytest.mark.parametrize("bad", [0, -1, 17])
def test_min_sources_out_of_range_is_refused(bad):
    with pytest.raises(ValueError):
        _agree(min_sources={"Scene/Sky": bad})
    with pytest.raises(ValueError):
        _agree(families={"Scene": {"min_sources": bad}})


def test_settings_no_mapping_can_meet_are_counted_not_fatal():
    m = _agree(
        min_sources={"Scene/Sky": 4, "Animal/Dog": 2}, families={"Animal": {"min_sources": 2}}
    )
    assert m.unreachable_agreement() == 3
    assert tjob.check_mapping(m)["agreement_settings_unreachable"] == 3
    assert _plan(m).tags == frozenset()


def test_example_mapping_agreement_is_reachable():
    from siftar.tagging.vocab import load_mapping

    root = Path(__file__).parent.parent
    m = load_mapping(root / "config/mapping.example.toml")
    assert m.min_sources and m.unreachable_agreement() == 0


def test_the_detector_mark_round_trips_and_plain_scores_have_none(conn):
    _put(conn, "a1", "example-detector", {"kite": 0.5}, detector=True)
    _put(conn, "a1", "example-tagger", {"sky": 0.5})
    got = {o.model: o.detector for o in scores.get(conn, "main", "a1", VERSIONS)}
    assert got == {"example-detector": True, "example-tagger": False}
