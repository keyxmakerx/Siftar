"""Patch-based (NaFlex) taggers and the one-time safetensors -> ONNX converter.

Everything here is generated: flat or patterned pictures, tiny ONNX graphs,
tiny safetensors files with safe-for-work label names. No real model, no
real photo. The converter tests that need torch run in the converter image
(CI job "converter"); elsewhere they are skipped.
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
from pathlib import Path

import numpy as np
import pytest
from onnx import TensorProto, helper, save
from PIL import Image

from siftar.cli import main
from siftar.convert import RECIPES_DIR, ConvertError, Recipe, load_recipe, read_header, recipe_names
from siftar.models import store as ms
from siftar.models.fetcher import Fetcher, Refusal, Refused
from siftar.models.manifest import InputSpec, Manifest, Resize, dump_manifest
from siftar.models.store import ModelError, ModelStore
from siftar.scoring import imaging
from siftar.scoring.imaging import naflex_grid, prepare_naflex
from siftar.scoring.scorer import Scorer
from siftar.scoring.selftest import generated, run_self_test
from siftar.tagging.safety import indicates_minor

# Safe-for-work names. "young sapling" carries an age word on purpose: a model
# with any such label is a safety-label model and runs on every item.
LABELS = ["canine", "outdoors", "sky", "young sapling"]
NAFLEX = {
    "resize": "naflex",
    "patch": 16,
    "max_patches": 256,
    "scale": 1 / 127.5,
    "mean": [1.0, 1.0, 1.0],
    "activation": "sigmoid",
}


def _sha(p: Path) -> tuple[str, int]:
    data = p.read_bytes()
    return hashlib.sha256(data).hexdigest(), len(data)


def _naflex_onnx(path: Path, n_labels: int) -> None:
    """[1, rows, cols, 768] -> mean over the grid -> one logit per label."""
    rng = np.random.default_rng(3)
    w = rng.normal(0, 0.05, (768, n_labels)).astype(np.float32)
    graph = helper.make_graph(
        [
            helper.make_node("ReduceMean", ["x", "axes"], ["m"], keepdims=0),
            helper.make_node("MatMul", ["m", "w"], ["z"]),
        ],
        "tiny-naflex",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, "rows", "cols", 768])],
        [helper.make_tensor_value_info("z", TensorProto.FLOAT, [1, n_labels])],
        [
            helper.make_tensor("axes", TensorProto.INT64, [2], [1, 2]),
            helper.make_tensor("w", TensorProto.FLOAT, list(w.shape), w.flatten().tolist()),
        ],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 18)])
    model.ir_version = 9
    save(model, str(path))


def converted_folder(folder: Path, *, labels=LABELS, styles=()) -> Path:
    """A converter output folder: model.onnx, labels.csv, one locked manifest."""
    folder.mkdir(parents=True, exist_ok=True)
    _naflex_onnx(folder / "model.onnx", len(labels))
    (folder / "labels.csv").write_text(
        "name,category\n" + "".join(f"{n},general\n" for n in labels)
    )
    files = []
    for p, role in (("model.onnx", "model"), ("labels.csv", "labels")):
        sha, n = _sha(folder / p)
        files.append({"path": p, "role": role, "sha256": sha, "bytes": n})
    m = Manifest.model_validate(
        {
            "name": "tiny-naflex",
            "version": "1.0.0",
            "task": "tag",
            "format": "onnx",
            "output": "multilabel",
            "license": "apache-2.0",
            "styles": list(styles),
            "source": {
                "kind": "converted",
                "repo": "example-org/tiny-naflex",
                "revision": "0" * 40,
                "path": "models/tiny.safetensors",
                "sha256": "a" * 64,
            },
            "files": files,
            "input": NAFLEX,
            "labels": {"name": "name", "category": "category"},
        }
    )
    (folder / "tiny-naflex@1.0.0.toml").write_text(dump_manifest(m))
    return folder


# -- the manifest ------------------------------------------------------------------


def test_naflex_input_needs_its_fields_and_nothing_else_uses_them():
    spec = InputSpec.model_validate(NAFLEX)
    assert spec.resize is Resize.NAFLEX and spec.patch == 16 and spec.max_patches == 256
    with pytest.raises(ValueError):
        InputSpec.model_validate({"resize": "naflex"})
    with pytest.raises(ValueError):
        InputSpec.model_validate({"resize": "naflex", "patch": 16})
    with pytest.raises(ValueError):
        InputSpec.model_validate({"resize": "pad", "patch": 16, "max_patches": 256})
    with pytest.raises(ValueError):
        InputSpec.model_validate({**NAFLEX, "max_patches": 10})  # below 64
    with pytest.raises(ValueError):
        InputSpec.model_validate({**NAFLEX, "patch": 3})


def test_converted_source_rules():
    base = {
        "kind": "converted",
        "repo": "example-org/x",
        "revision": "0" * 40,
        "path": "models/x.safetensors",
        "sha256": "b" * 64,
    }
    from siftar.models.manifest import Source

    assert Source.model_validate(base).converted
    for bad in (
        {**base, "track": "main"},  # never followed for updates
        {**base, "path": "models/x.pt"},  # pickle: never
        {**base, "path": "models/x.bin"},
        {k: v for k, v in base.items() if k != "sha256"},
        {**base, "path": "models/../x.safetensors"},
    ):
        with pytest.raises(ValueError):
            Source.model_validate(bad)
    with pytest.raises(ValueError):  # path and sha256 are for converted models only
        Source.model_validate({**base, "kind": "hf"})


def test_converted_manifest_round_trips(tmp_path):
    folder = converted_folder(tmp_path / "out")
    p = next(folder.glob("*.toml"))
    from siftar.models.manifest import load_manifest

    m = load_manifest(p)
    assert m.source.converted and m.locked and m.input.resize is Resize.NAFLEX
    assert load_manifest(p) == Manifest.model_validate_json(m.model_dump_json())
    assert dump_manifest(m) == p.read_text()


# -- the patch grid ----------------------------------------------------------------


@pytest.mark.parametrize(
    "w,h",
    [
        (512, 512),
        (256, 256),
        (40, 800),
        (800, 40),
        (1, 1),
        (5, 7),
        (17, 33),
        (3000, 2000),
        (10000, 9000),
        (4000, 30),
        (30, 4000),
        (999, 1001),
    ],
)
@pytest.mark.parametrize("cap", [64, 256, 1024])
def test_naflex_grid_fits_and_keeps_the_shape(w, h, cap):
    rows, cols = naflex_grid(w, h, 16, cap)
    assert rows >= 1 and cols >= 1 and rows * cols <= cap
    # Never larger than the picture itself (in whole patches, at least one).
    assert rows <= max(h // 16, 1) and cols <= max(w // 16, 1)
    if max(h // 16, 1) * max(w // 16, 1) <= cap:
        assert (rows, cols) == (max(h // 16, 1), max(w // 16, 1))  # used at its own size
    elif rows > 1 and cols > 1:
        # Scaled down: the aspect ratio holds to within one patch either way.
        ratio = w / h
        assert (cols - 1) / (rows + 1) <= ratio <= (cols + 1) / max(rows - 1, 1)


def test_naflex_grid_uses_most_of_the_cap():
    rows, cols = naflex_grid(4000, 3000, 16, 1024)
    assert rows * cols >= 0.9 * 1024 and abs(cols / rows - 4 / 3) < 0.1


def test_naflex_grid_refuses_nonsense():
    from siftar.failures import AssetFault

    with pytest.raises(AssetFault):
        naflex_grid(0, 10, 16, 256)


def test_prepare_naflex_patch_order_and_values():
    # Each 16 x 16 block has its own flat colour; check it lands in its patch.
    rows, cols = 3, 5
    arr = np.zeros((rows * 16, cols * 16, 3), dtype=np.uint8)
    for r in range(rows):
        for c in range(cols):
            arr[r * 16 : (r + 1) * 16, c * 16 : (c + 1) * 16] = (r * 40, c * 40, 200)
    arr[0, 1] = (255, 0, 0)  # one marked pixel: row 0, column 1 of patch (0, 0)
    spec = InputSpec.model_validate(NAFLEX)
    x = prepare_naflex(Image.fromarray(arr), spec)
    assert x.shape == (1, rows, cols, 768) and x.dtype == np.float32
    for r in range(rows):
        for c in range(cols):
            want = (np.array([r * 40, c * 40, 200], dtype=np.float32) / 127.5) - 1.0
            px = x[0, r, c].reshape(16, 16, 3)
            if (r, c) != (0, 0):
                assert np.allclose(px, want, atol=1e-6)
    assert np.allclose(x[0, 0, 0].reshape(16, 16, 3)[0, 1], [1.0, -1.0, -1.0], atol=1e-6)
    assert x.min() >= -1.0 and x.max() <= 1.0


def test_prepare_naflex_caps_and_is_deterministic():
    spec = InputSpec.model_validate({**NAFLEX, "max_patches": 64})
    rng = np.random.default_rng(1)
    for size in ((4000, 25), (25, 4000), (1, 1), (640, 480), (2000, 2000)):
        img = Image.fromarray(rng.integers(0, 256, (size[1], size[0], 3), dtype=np.uint8))
        a = imaging.prepare(img, spec)
        b = imaging.prepare(img, spec)
        assert a.shape[1] * a.shape[2] <= 64 and a.shape[3] == 768
        assert np.array_equal(a, b)


# -- safetensors headers -------------------------------------------------------------


def write_safetensors(path: Path, tensors: dict[str, np.ndarray], meta: dict[str, str]) -> None:
    """A safetensors file written by hand (F32 only), so no torch is needed."""
    header: dict[str, object] = {"__metadata__": meta}
    blobs, off = [], 0
    for name, arr in tensors.items():
        b = np.ascontiguousarray(arr, dtype="<f4").tobytes()
        header[name] = {
            "dtype": "F32",
            "shape": list(arr.shape),
            "data_offsets": [off, off + len(b)],
        }
        blobs.append(b)
        off += len(b)
    raw = json.dumps(header).encode()
    raw += b" " * (-len(raw) % 8)
    path.write_bytes(struct.pack("<Q", len(raw)) + raw + b"".join(blobs))


def test_read_header_accepts_safetensors(tmp_path):
    p = tmp_path / "ok.safetensors"
    write_safetensors(p, {"a": np.zeros((2, 3)), "b": np.ones(4)}, {"k": "v"})
    h = read_header(p)
    assert h.metadata == {"k": "v"} and set(h.tensors) == {"a", "b"}


def test_read_header_refuses_anything_else(tmp_path):
    p = tmp_path / "bad.safetensors"
    p.write_bytes(b"\x80\x04\x95" + b"\x00" * 64)  # a pickle
    with pytest.raises(ConvertError):
        read_header(p)
    p.write_bytes(b"PK\x03\x04" + b"\x00" * 64)  # a zip (torch checkpoint)
    with pytest.raises(ConvertError):
        read_header(p)
    p.write_bytes(struct.pack("<Q", 10**9) + b"{}")  # header larger than the file
    with pytest.raises(ConvertError):
        read_header(p)
    hdr = json.dumps(
        {
            "a": {"dtype": "F32", "shape": [4], "data_offsets": [0, 16]},
            "b": {"dtype": "F32", "shape": [4], "data_offsets": [8, 24]},
        }
    ).encode()
    p.write_bytes(struct.pack("<Q", len(hdr)) + hdr + b"\x00" * 24)  # overlapping tensors
    with pytest.raises(ConvertError):
        read_header(p)
    hdr = json.dumps({"a": {"dtype": "F32", "shape": [5], "data_offsets": [0, 16]}}).encode()
    p.write_bytes(struct.pack("<Q", len(hdr)) + hdr + b"\x00" * 16)  # shape does not fit
    with pytest.raises(ConvertError):
        read_header(p)


# -- the recipe ------------------------------------------------------------------------


def test_hydra_recipe_is_pinned_safetensors_only():
    assert "hydra-3.5" in recipe_names()
    r = load_recipe("hydra-3.5")
    assert r.path.endswith(".safetensors") and len(r.revision) == 40 and len(r.sha256) == 64
    assert r.license == "apache-2.0" and r.bytes > 10**9
    with pytest.raises(ConvertError):
        load_recipe("../etc")
    # Recipes and reference files only; no weights, labels or code from upstream.
    assert {p.suffix for p in RECIPES_DIR.iterdir()} <= {".toml", ".json"}
    for ref in RECIPES_DIR.glob("*.json"):
        doc = json.loads(ref.read_text())
        assert all(isinstance(i, int) for i in doc["indices"])  # label numbers, never names
        assert all(isinstance(v, float) for row in doc["logits"] for v in row)


def test_fetcher_refuses_converted_models(tmp_path):
    folder = converted_folder(tmp_path / "out")
    from siftar.models.manifest import load_manifest

    m = load_manifest(next(folder.glob("*.toml")))
    with Fetcher(ModelStore(tmp_path / "models")) as f:
        for call in (f.fetch, f.lock):
            with pytest.raises(Refused) as e:
                call(m)
            assert e.value.why is Refusal.CONVERTED
        with pytest.raises(Refused):
            f.head(m)  # never followed


def test_fetch_source_checks_hash_and_size(tmp_path):
    import httpx

    body = b"\x08" * 100
    r = Recipe(
        name="tiny-naflex",
        version="1.0.0",
        kind="hydra2",
        license="apache-2.0",
        repo="example-org/tiny",
        revision="0" * 40,
        path="models/tiny.safetensors",
        sha256=hashlib.sha256(body).hexdigest(),
        bytes=len(body),
        architecture="x",
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path.endswith("/resolve/" + "0" * 40 + "/models/tiny.safetensors")
        return httpx.Response(200, content=served)

    store = ModelStore(tmp_path / "models")
    served = body
    with Fetcher(store, transport=httpx.MockTransport(handler)) as f:
        assert f.fetch_source(r) == store.sources / "tiny.safetensors"
    served = body[:-1] + b"\x00"  # wrong bytes: nothing is kept
    (store.sources / "tiny.safetensors").unlink()
    with Fetcher(store, transport=httpx.MockTransport(handler)) as f:
        assert f.fetch_source(r) is None
    assert not list(store.sources.iterdir())


# -- import, scoring, safety ---------------------------------------------------------


@pytest.fixture
def mcfg(cfg, tmp_path):
    """The test config with its models folder under tmp_path."""
    return cfg.model_copy(
        update={"models": cfg.models.model_copy(update={"dir": tmp_path / "models"})}
    )


def test_import_scores_and_self_tests(tmp_path, conn):
    folder = converted_folder(tmp_path / "out")
    store = ModelStore(tmp_path / "models")
    m, res = store.import_converted(folder)
    assert res.ok and store.verify_dir(m, store.final_dir(m)).ok
    ms.record(conn, m, ms.ModelStatus.VERIFIED)
    src = conn.execute("SELECT source FROM models WHERE name = ?", (m.name,)).fetchone()[0]
    assert src.startswith("converted:")
    sc = Scorer(store, m)
    for img in generated():
        y = sc.raw(img)
        assert y.shape == (len(LABELS),) and np.all((y >= 0) & (y <= 1))
    out = run_self_test(conn, store, m, scorer=sc)
    assert out["passed"] and out["generated_bad"] == 0 and out["labels_on_safety_list"] == 1
    assert ms.status(conn, m.name, m.version) is ms.ModelStatus.TESTED


def test_import_refuses_tampered_or_unconverted(tmp_path):
    folder = converted_folder(tmp_path / "out")
    (folder / "labels.csv").write_text("name,category\nchanged,general\n")
    _m, res = ModelStore(tmp_path / "m1").import_converted(folder)
    assert not res.ok  # hash mismatch: never promoted
    folder2 = converted_folder(tmp_path / "out2")
    p = next(folder2.glob("*.toml"))
    text = p.read_text().replace('kind = "converted"', 'kind = "hf"')
    text = "\n".join(
        x for x in text.splitlines() if not x.startswith(('path = "models/', 'sha256 = "aaaa'))
    )
    p.write_text(text + "\n")
    with pytest.raises(ModelError):
        ModelStore(tmp_path / "m2").import_converted(folder2)
    (tmp_path / "out3").mkdir()
    with pytest.raises(ModelError):
        ModelStore(tmp_path / "m3").import_converted(tmp_path / "out3")


def test_naflex_model_with_an_age_label_runs_on_every_item(tmp_path, mcfg):
    # Even with styles set, a model whose labels include any on the safety
    # list is never skipped by style routing, and counts as a safety model.
    from siftar.scoring.job import NO_FILTER, style_filter
    from siftar.tagging.job import safety_models

    assert indicates_minor("young sapling") and not any(indicates_minor(n) for n in LABELS[:3])
    folder = converted_folder(tmp_path / "out", styles=("drawing",))
    store = ModelStore(mcfg.models.dir)
    m, res = store.import_converted(folder)
    assert res.ok
    rcfg = mcfg.model_copy(update={"routing": mcfg.routing.model_copy(update={"enabled": True})})
    assert style_filter(rcfg, m, LABELS) is NO_FILTER
    assert safety_models(mcfg, {m.name: m.version}) == {m.name}
    clean = converted_folder(tmp_path / "out-clean", labels=LABELS[:3], styles=("drawing",))
    m2, _ = ModelStore(tmp_path / "other").import_converted(clean)
    assert style_filter(rcfg, m2, LABELS[:3]) is not NO_FILTER


def test_cli_import_and_fetch_skip(tmp_path, mcfg, capsys):
    cfg = mcfg
    folder = converted_folder(tmp_path / "out")
    cfg_path = tmp_path / "siftar.toml"
    cfg_path.write_text(
        f'[siftar]\ndata_dir = "{cfg.siftar.data_dir}"\nsecrets_dir = "{cfg.siftar.secrets_dir}"\n'
        f'[models]\ndir = "{cfg.models.dir}"\n'
    )
    assert main(["--config", str(cfg_path), "models", "import", str(folder)]) == 0
    assert '"imported": "tiny-naflex@1.0.0"' in capsys.readouterr().out
    # The fetcher has no database: import must not create one, only a receipt.
    assert not cfg.db_path.exists()
    assert (cfg.models.dir / "receipts" / "tiny-naflex@1.0.0.json").is_file()
    # fetch has nothing to download for a converted model, and does not try.
    assert main(["--config", str(cfg_path), "models", "fetch"]) == 0
    assert "tiny-naflex" not in capsys.readouterr().out


# -- the converter (torch; runs in the converter image) ---------------------------------


def _tiny():
    from siftar.convert import hydra as H

    return H.Dims(width=32, depth=2, heads=2, mlp=48, pool_dim=32, pool_head=8, pool_ff=40)


def _tiny_source(tmp_path: Path, labels: list[str]) -> tuple[Path, Recipe]:
    torch = pytest.importorskip("torch")
    pytest.importorskip("safetensors")
    from siftar.convert import hydra as H

    d = _tiny()
    torch.manual_seed(0)
    net = H.build(len(labels), d)
    for p in net.parameters():
        torch.nn.init.normal_(p, std=0.05)
    tensors = {k: v.detach().numpy() for k, v in net.state_dict().items()}
    tensors["validation"] = np.zeros((len(labels), 3, 4), dtype=np.float32)
    meta = {
        "modelspec.architecture": "naflexvit_so400m_patch16_siglip+rr_hydra2",
        "classifier.labels": "\n".join(f"{n.replace(' ', '_')} general" for n in labels),
    }
    src = tmp_path / "tiny.safetensors"
    write_safetensors(src, tensors, meta)
    sha, n = _sha(src)
    r = Recipe(
        name="tiny-hydra",
        version="1.0.0",
        kind="hydra2",
        license="apache-2.0",
        repo="example-org/tiny",
        revision="0" * 40,
        path="models/tiny.safetensors",
        sha256=sha,
        bytes=n,
        architecture=meta["modelspec.architecture"],
    )
    return src, r


def test_aa_weights_match_torch_interpolate():
    torch = pytest.importorskip("torch")
    from siftar.convert.hydra import aa_weights

    for out in (1, 3, 5, 8, 12, 15, 16, 17, 20, 45, 80, 200):
        eye = torch.eye(16, dtype=torch.float64)[None, None]
        ref = torch.nn.functional.interpolate(
            eye, size=(16, out), mode="bilinear", antialias=True, align_corners=False
        )[0, 0]
        assert torch.allclose(aa_weights(torch, out, 16, torch.float64).T, ref, atol=1e-9)


def test_convert_tiny_hydra_end_to_end(tmp_path, conn):
    src, recipe = _tiny_source(tmp_path, LABELS)
    pytest.importorskip("onnx")
    from siftar.convert import hydra as H

    out = tmp_path / "converted"
    res = H.convert(src, out, recipe, dims=_tiny())
    assert res["labels"] == len(LABELS) and res["max_logit_diff_x1e6"] < 2000
    store = ModelStore(tmp_path / "models")
    m, vr = store.import_converted(out)
    assert vr.ok and m.source.converted and m.source.sha256 == recipe.sha256
    assert m.input.resize is Resize.NAFLEX
    ms.record(conn, m, ms.ModelStatus.VERIFIED)
    result = run_self_test(conn, store, m)
    assert result["passed"] and result["labels_on_safety_list"] == 1
    # The ONNX model answers for any grid shape, as the torch network does.
    sc = Scorer(store, m)
    for size in ((640, 480), (30, 900), (900, 30)):
        assert sc.raw(Image.new("RGB", size, (90, 160, 220))).shape == (len(LABELS),)


def test_convert_refuses_wrong_file_or_architecture(tmp_path):
    src, recipe = _tiny_source(tmp_path, LABELS)
    from siftar.convert import hydra as H

    with pytest.raises(ConvertError):  # SHA-256 does not match the recipe
        H.convert(
            src, tmp_path / "o1", recipe.model_copy(update={"sha256": "c" * 64}), dims=_tiny()
        )
    with pytest.raises(ConvertError):  # a different architecture
        H.convert(
            src, tmp_path / "o2", recipe.model_copy(update={"architecture": "other"}), dims=_tiny()
        )


def test_reference_check_catches_a_wrong_network(tmp_path):
    src, recipe = _tiny_source(tmp_path, LABELS)
    from siftar.convert import hydra as H

    out = tmp_path / "converted"
    H.convert(src, out, recipe, dims=_tiny())
    import onnxruntime as ort

    sess = ort.InferenceSession(str(out / "model.onnx"), providers=["CPUExecutionProvider"])
    grids = H.generated_grids(5)
    good = {
        "seed": 5,
        "indices": [0, 3],
        "logits": [sess.run(None, {"patches": g})[0][0, [0, 3]].tolist() for g in grids],
    }
    assert H.reference_check(out / "model.onnx", good, 1e-4) < 1e-4
    bad = {**good, "logits": [[v + 0.5 for v in row] for row in good["logits"]]}
    with pytest.raises(ConvertError):
        H.reference_check(out / "model.onnx", bad, 1e-2)
    assert math.isfinite(H.reference_check(out / "model.onnx", good, 1e-4))


def test_linear_resize_is_naflex_only_and_changes_little():
    with pytest.raises(ValueError):
        InputSpec.model_validate({"resize": "pad", "linear_resize": True})
    rng = np.random.default_rng(2)
    img = Image.fromarray(rng.integers(0, 256, (300, 450, 3), dtype=np.uint8))
    plain = prepare_naflex(img, InputSpec.model_validate(NAFLEX))
    lin = prepare_naflex(img, InputSpec.model_validate({**NAFLEX, "linear_resize": True}))
    assert plain.shape == lin.shape and not np.array_equal(plain, lin)
    assert float(np.abs(plain - lin).mean()) < 0.2  # same picture, slightly different pixels
    flat = Image.new("RGB", (450, 300), (120, 60, 200))  # a flat colour stays that colour
    out = prepare_naflex(flat, InputSpec.model_validate({**NAFLEX, "linear_resize": True}))
    assert np.allclose(out[0, 0, 0, :3], np.array([120, 60, 200]) / 127.5 - 1, atol=1 / 127.5)


def test_torch_stays_out_of_the_runtime_images():
    root = Path(__file__).resolve().parents[1]
    for lock in ("cpu.lock", "vulkan.lock", "rocm.lock"):
        text = (root / "requirements" / lock).read_text()
        assert "\ntorch==" not in text and "safetensors==" not in text
    for df in ("Dockerfile", "docker/vulkan.Dockerfile", "docker/rocm.Dockerfile"):
        assert "converter" not in (root / df).read_text()
    conv = (root / "requirements" / "converter.lock").read_text()
    assert "\ntorch==" in conv and "+cpu" in conv and "nvidia" not in conv


def test_cli_test_records_fresh_import(tmp_path, mcfg, capsys, monkeypatch):
    """`models test` right after a fetcher import: syncs the receipt first."""
    from siftar import cli

    cfg = mcfg
    folder = converted_folder(tmp_path / "out")
    cfg_path = tmp_path / "siftar.toml"
    cfg_path.write_text(
        f'[siftar]\ndata_dir = "{cfg.siftar.data_dir}"\nsecrets_dir = "{cfg.siftar.secrets_dir}"\n'
        f'[models]\ndir = "{cfg.models.dir}"\n'
    )
    assert main(["--config", str(cfg_path), "models", "import", str(folder)]) == 0
    capsys.readouterr()
    seen = {}

    def fake_self_test(conn, store, m, **_kw):
        seen["status"] = ms.status(conn, m.name, m.version)
        return {"passed": True}

    monkeypatch.setattr("siftar.scoring.selftest.run_self_test", fake_self_test)
    monkeypatch.setattr("siftar.scoring.job.make_scorer", lambda *a, **k: None)
    assert cli.main(["--config", str(cfg_path), "models", "test", "tiny-naflex@1.0.0"]) == 0
    assert seen["status"] is ms.ModelStatus.VERIFIED


def test_cli_import_refusals_are_codes(tmp_path, mcfg, capsys):
    cfg = mcfg
    cfg_path = tmp_path / "siftar.toml"
    cfg_path.write_text(
        f'[siftar]\ndata_dir = "{cfg.siftar.data_dir}"\nsecrets_dir = "{cfg.siftar.secrets_dir}"\n'
        f'[models]\ndir = "{cfg.models.dir}"\n'
    )
    (tmp_path / "empty").mkdir()
    assert main(["--config", str(cfg_path), "models", "import", str(tmp_path / "empty")]) == 2
    assert '"error": "import_refused"' in capsys.readouterr().out
    assert main(["--config", str(cfg_path), "models", "test", "nothing@1.0.0"]) == 2
    assert '"error": "not_in_store"' in capsys.readouterr().out
