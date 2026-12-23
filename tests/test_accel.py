import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
onnx = pytest.importorskip("onnx")
pytest.importorskip("onnxruntime")

from onnx import TensorProto, helper  # noqa: E402

from siftar.accel import Backend  # noqa: E402
from siftar.accel import bench as bmod  # noqa: E402
from siftar.accel.agree import max_abs_diff, topk_agreement  # noqa: E402
from siftar.accel.bench import Outcome, override_attempts, parse_llama_bench, run_bench  # noqa: E402
from siftar.accel.onnx import open_session  # noqa: E402
from siftar.accel.probe import Probe, gfx_name, probe  # noqa: E402


@pytest.fixture
def tiny_model(tmp_path) -> Path:
    """A 16-in, 50-out linear layer plus sigmoid: shaped like a small tagger."""
    rng = np.random.default_rng(1)
    w = helper.make_tensor("w", TensorProto.FLOAT, [16, 50], rng.standard_normal(800).tolist())
    graph = helper.make_graph(
        [helper.make_node("MatMul", ["x", "w"], ["h"]), helper.make_node("Sigmoid", ["h"], ["y"])],
        "tiny",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, ["batch", 16])],
        [helper.make_tensor_value_info("y", TensorProto.FLOAT, ["batch", 50])],
        [w],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 9
    p = tmp_path / "tiny.onnx"
    onnx.save(model, p)
    return p


def test_gfx_names():
    assert gfx_name(110003) == "gfx1103"
    assert gfx_name(110000) == "gfx1100"
    assert gfx_name(90010) == "gfx90a"
    assert gfx_name(0) is None


def _fake_sysfs(root: Path) -> None:
    (root / "proc").mkdir(parents=True)
    (root / "proc/meminfo").write_text("MemTotal:       98304000 kB\nMemFree: 1 kB\n")
    (root / "dev/dri").mkdir(parents=True)
    (root / "dev/dri/renderD128").touch()
    (root / "dev/kfd").touch()
    for n, ver in (("0", 0), ("1", 110003)):
        d = root / f"sys/class/kfd/kfd/topology/nodes/{n}"
        d.mkdir(parents=True)
        (d / "properties").write_text(f"cpu_cores_count 16\ngfx_target_version {ver}\n")
    dev = root / "sys/class/drm/card0/device"
    dev.mkdir(parents=True)
    (dev / "vendor").write_text("0x1002\n")
    (dev / "mem_info_vram_total").write_text(str(512 * 1024 * 1024))
    (dev / "mem_info_gtt_total").write_text(str(44 * 1024**3))
    (root / "sys/class/drm/card0-HDMI-A-1").mkdir()


def test_probe_reads_an_apu(tmp_path):
    _fake_sysfs(tmp_path)
    pr = probe(tmp_path, llama_dirs={"vulkan": tmp_path / "nope"})
    assert pr.ram_mb == 96000
    assert pr.render_nodes == 1 and pr.kfd
    assert len(pr.gpus) == 1
    g = pr.gpus[0]
    assert (g.gfx, g.vram_mb, g.gtt_mb) == ("gfx1103", 512, 44 * 1024)
    assert pr.suggested_override() == "11.0.0"
    assert pr.llama_builds == {"vulkan": False}
    json.dumps(pr.as_dict())  # safe to print


def test_override_attempts():
    pr = Probe(gpus=[])
    assert override_attempts(pr, "auto") == [None]
    pr.gpus = [__import__("siftar.accel.probe", fromlist=["GpuInfo"]).GpuInfo(gfx="gfx1103")]
    assert override_attempts(pr, "auto") == [None, "11.0.0"]
    assert override_attempts(pr, "off") == [None]
    assert override_attempts(pr, "11.0.2") == ["11.0.2"]


def test_cpu_session_and_gpu_fallback(tiny_model):
    o = open_session(tiny_model, Backend.CPU, threads=1)
    assert o.backend is Backend.CPU and not o.fell_back
    o = open_session(tiny_model, Backend.ROCM, threads=1)
    assert o.backend is Backend.CPU and o.fell_back
    with pytest.raises(Exception):  # noqa: B017
        open_session(tiny_model, Backend.VULKAN, threads=1, allow_fallback=False)


def test_agreement_metrics():
    a = np.random.default_rng(0).random((4, 100))
    assert topk_agreement(a, a) == 1.0
    assert max_abs_diff(a, a) == 0.0
    assert topk_agreement(a, 1 - a) < 0.5
    assert topk_agreement(a, a[:, :50]) == 0.0


def test_bench_cpu_for_real(tiny_model, logbuf):
    rep = run_bench(tiny_model, "tiny", Probe(), runs=3, threads=1)
    by = {r.backend: r for r in rep.results}
    assert by[Backend.CPU].outcome is Outcome.OK and by[Backend.CPU].median_ms is not None
    assert by[Backend.VULKAN].outcome is Outcome.UNAVAILABLE
    assert by[Backend.ROCM].outcome is Outcome.UNAVAILABLE
    assert rep.pick is Backend.CPU
    json.dumps(rep.as_dict())


def test_bench_picks_a_fast_gpu_only_when_it_agrees(tiny_model, monkeypatch, logbuf):
    from siftar.accel.probe import GpuInfo

    pr = Probe(
        render_nodes=1,
        kfd=True,
        vulkan_loader=True,
        webgpu_plugin=True,
        ort_providers=["MIGraphXExecutionProvider"],
        gpus=[GpuInfo(gfx="gfx1103")],
    )
    ref = np.random.default_rng(3).random((1, 50)).astype(np.float32)
    seen_env = []

    def fake_child(req, env, timeout):
        seen_env.append(env.get("HSA_OVERRIDE_GFX_VERSION"))
        b = req["backend"]
        if b == "cpu":
            np.save(req["out"], ref)
            return {"median_ms": 10.0, "p95_ms": 11.0, "load_ms": 5.0, "peak_rss_mb": 80}
        if b == "vulkan":
            np.save(req["out"], 1 - ref)  # fast but wrong
            return {"median_ms": 2.0, "p95_ms": 2.5, "load_ms": 50.0, "peak_rss_mb": 90}
        if env.get("HSA_OVERRIDE_GFX_VERSION") is None:
            return {"error": "HipError"}  # plain ROCm doesn't know gfx1103
        np.save(req["out"], ref + 1e-6)
        return {"median_ms": 4.0, "p95_ms": 4.4, "load_ms": 900.0, "peak_rss_mb": 300}

    monkeypatch.setattr(bmod, "_child", fake_child)
    rep = run_bench(tiny_model, "tiny", pr)
    by = {r.backend: r for r in rep.results}
    assert by[Backend.VULKAN].outcome is Outcome.MISMATCH
    assert by[Backend.ROCM].outcome is Outcome.OK and by[Backend.ROCM].hsa_override == "11.0.0"
    assert by[Backend.ROCM].agreement == 1.0
    assert rep.pick is Backend.ROCM
    assert seen_env == [None, None, None, "11.0.0"]


def test_bench_ignores_silent_fallback(tiny_model, monkeypatch, logbuf):
    pr = Probe(render_nodes=1, vulkan_loader=True, webgpu_plugin=True)
    ref = np.ones((1, 50), dtype=np.float32)

    def fake_child(req, env, timeout):
        np.save(req["out"], ref)
        fast = req["backend"] == "vulkan"
        return {
            "median_ms": 1.0 if fast else 10.0,
            "p95_ms": 1.0,
            "load_ms": 1.0,
            "peak_rss_mb": 1,
            "fell_back": fast,
        }

    monkeypatch.setattr(bmod, "_child", fake_child)
    rep = run_bench(tiny_model, "tiny", pr, backends=[Backend.VULKAN])
    assert {r.backend: r.outcome for r in rep.results}[Backend.VULKAN] is Outcome.FELL_BACK
    assert rep.pick is Backend.CPU


def test_parse_llama_bench():
    out = json.dumps(
        [
            {"n_prompt": 512, "n_gen": 0, "avg_ts": 210.5},
            {"n_prompt": 0, "n_gen": 128, "avg_ts": 18.25},
        ]
    )
    assert parse_llama_bench(out) == (210.5, 18.25)
    assert parse_llama_bench("not json") == (None, None)


def test_llama_bench_retries_rocm_with_override(tmp_path):
    from siftar.accel.probe import GpuInfo

    rocm = tmp_path / "rocm"
    rocm.mkdir()
    exe = rocm / "llama-bench"
    exe.write_text(
        "#!/bin/sh\n"
        '[ -z "$HSA_OVERRIDE_GFX_VERSION" ] && exit 1\n'
        'echo \'[{"n_prompt":512,"n_gen":0,"avg_ts":300},\'\n'
        'echo \'{"n_prompt":0,"n_gen":128,"avg_ts":20}]\'\n'
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    pr = Probe(gpus=[GpuInfo(gfx="gfx1103")])
    res = bmod.run_llama_bench(tmp_path / "m.gguf", {"rocm": rocm, "vulkan": tmp_path / "x"}, pr)
    by = {r.build: r for r in res}
    assert by["rocm"].outcome is Outcome.OK and by["rocm"].hsa_override == "11.0.0"
    assert by["rocm"].gen_tps == 20
    assert by["vulkan"].outcome is Outcome.UNAVAILABLE


def test_the_model_runtime_reports_nothing(tiny_model, tmp_path):
    """Its telemetry is on by default. It first makes itself a device id in the
    home folder, so an empty one says that it is off."""
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "PYTHONPATH", "LD_LIBRARY_PATH")}
    code = (
        "import sys; from pathlib import Path; from siftar.accel import Backend;"
        "from siftar.accel.onnx import open_session;"
        "open_session(Path(sys.argv[1]), Backend.CPU)"
    )
    subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, str(tiny_model)],
        env={**env, "HOME": str(home), "TMPDIR": str(home)},
        check=True,
        timeout=120,
    )
    assert not list(home.rglob("*"))


def test_every_image_switches_the_reports_off_too():
    root = Path(__file__).parents[1]
    for f in (root / "Dockerfile", *(root / "docker").glob("*.Dockerfile")):
        assert "ORT_DISABLE_TELEMETRY=1" in f.read_text(), f.name
