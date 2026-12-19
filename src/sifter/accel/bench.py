"""The speed test: run each backend, compare it with the CPU, pick the best.

Every backend runs in a child process with a time limit (see ``worker``). The
CPU always runs first and is the reference. A GPU result counts only when it
used the GPU (no silent fallback) and its outputs agree with the CPU's. On
ROCm, if the plain attempt fails and the GPU is one ROCm may not list, a second
attempt sets ``HSA_OVERRIDE_GFX_VERSION``.

The report holds timings, memory and agreement only. Inputs are synthetic
tensors or public test images, never library content.
"""

from __future__ import annotations

import enum
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .. import safelog
from ..safelog import Event, Ref
from . import Backend
from .agree import max_abs_diff, topk_agreement
from .probe import Probe

BENCH_RESULT = Event("bench.result")
BENCH_PICK = Event("bench.pick")

AGREEMENT_MIN = 0.99
CHILD_TIMEOUT_S = 600


class Outcome(enum.StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"
    FELL_BACK = "fell_back"
    FAILED = "failed"
    TIMEOUT = "timeout"
    MISMATCH = "mismatch"


@dataclass
class Result:
    backend: Backend
    outcome: Outcome
    hsa_override: str | None = None
    median_ms: float | None = None
    p95_ms: float | None = None
    load_ms: float | None = None
    peak_rss_mb: int | None = None
    agreement: float | None = None
    max_abs_diff: float | None = None
    error: str | None = None


@dataclass
class Report:
    model: str
    results: list[Result] = field(default_factory=list)
    pick: Backend = Backend.CPU

    def as_dict(self) -> dict[str, object]:
        return {
            "model": self.model,
            "pick": self.pick.value,
            "results": [
                {k: (v.value if isinstance(v, enum.Enum) else v) for k, v in asdict(r).items()}
                for r in self.results
            ],
        }


def override_attempts(probe: Probe, setting: str) -> list[str | None]:
    """Which HSA_OVERRIDE_GFX_VERSION values to try for ROCm, in order."""
    if setting == "off":
        return [None]
    if setting == "auto":
        ov = probe.suggested_override()
        return [None, ov] if ov else [None]
    return [setting]


def _child(req: dict, env: dict[str, str], timeout: float) -> dict:
    proc = subprocess.run(  # noqa: S603 - fixed interpreter and module
        [sys.executable, "-m", "sifter.accel.worker"],
        input=json.dumps(req),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        return {"error": "NoOutput" if proc.returncode == 0 else f"Exit{abs(proc.returncode)}"}
    return json.loads(lines[-1])


def run_bench(
    model_path: Path,
    model_name: str,
    probe: Probe,
    *,
    backends: list[Backend] | None = None,
    runs: int = 5,
    threads: int = 4,
    hsa_override: str = "auto",
    timeout_s: float = CHILD_TIMEOUT_S,
) -> Report:
    """Run the speed test for one ONNX model."""
    import numpy as np

    wanted = backends or [Backend.CPU, Backend.VULKAN, Backend.ROCM]
    if Backend.CPU not in wanted:
        wanted = [Backend.CPU, *wanted]
    avail = probe.available()
    rep = Report(model=model_name)
    base_env = {k: v for k, v in os.environ.items() if k != "HSA_OVERRIDE_GFX_VERSION"}
    with tempfile.TemporaryDirectory(prefix="sifter-bench-") as tmp:
        ref_path = Path(tmp) / "cpu.npy"
        for backend in wanted:
            if not avail.get(backend, False):
                rep.results.append(Result(backend, Outcome.UNAVAILABLE))
                continue
            attempts = override_attempts(probe, hsa_override) if backend is Backend.ROCM else [None]
            res = Result(backend, Outcome.FAILED)
            for ov in attempts:
                out = Path(tmp) / f"{backend.value}.npy"
                env = dict(base_env)
                if ov:
                    env["HSA_OVERRIDE_GFX_VERSION"] = ov
                req = {
                    "model": str(model_path),
                    "backend": backend.value,
                    "runs": runs,
                    "threads": threads,
                    "seed": 0,
                    "out": str(out),
                }
                try:
                    got = _child(req, env, timeout_s)
                except subprocess.TimeoutExpired:
                    res = Result(backend, Outcome.TIMEOUT, hsa_override=ov)
                    continue
                if "error" in got:
                    res = Result(backend, Outcome.FAILED, hsa_override=ov, error=str(got["error"]))
                    continue
                res = Result(
                    backend,
                    Outcome.OK,
                    hsa_override=ov,
                    median_ms=got["median_ms"],
                    p95_ms=got["p95_ms"],
                    load_ms=got["load_ms"],
                    peak_rss_mb=got["peak_rss_mb"],
                )
                if backend is not Backend.CPU and got.get("fell_back"):
                    res.outcome = Outcome.FELL_BACK
                elif backend is Backend.CPU:
                    out.replace(ref_path)
                elif ref_path.exists():
                    a, b = np.load(ref_path), np.load(out)
                    res.agreement = round(topk_agreement(a, b), 4)
                    res.max_abs_diff = round(max_abs_diff(a, b), 6)
                    if res.agreement < AGREEMENT_MIN:
                        res.outcome = Outcome.MISMATCH
                break
            rep.results.append(res)
            safelog.emit(
                BENCH_RESULT,
                model=Ref(model_name),
                backend=backend,
                outcome=res.outcome,
                median_ms=res.median_ms,
                agreement=res.agreement,
            )
    ok = [r for r in rep.results if r.outcome is Outcome.OK and r.median_ms is not None]
    if ok:
        rep.pick = min(ok, key=lambda r: r.median_ms or float("inf")).backend
    safelog.emit(BENCH_PICK, model=Ref(model_name), backend=rep.pick)
    return rep


# -- llama.cpp (GGUF) -----------------------------------------------------------


@dataclass
class LlamaResult:
    build: str
    outcome: Outcome
    hsa_override: str | None = None
    prompt_tps: float | None = None  # tokens per second reading the prompt
    gen_tps: float | None = None  # tokens per second writing
    error: str | None = None


def parse_llama_bench(stdout: str) -> tuple[float | None, float | None]:
    """Read prompt and generation speed from ``llama-bench -o json``."""
    try:
        rows = json.loads(stdout)
    except ValueError:
        return None, None
    pp = tg = None
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        ts = r.get("avg_ts")
        if r.get("n_prompt", 0) and not r.get("n_gen", 0):
            pp = float(ts) if ts is not None else None
        elif r.get("n_gen", 0) and not r.get("n_prompt", 0):
            tg = float(ts) if ts is not None else None
    return pp, tg


def run_llama_bench(
    gguf: Path,
    builds: dict[str, Path],
    probe: Probe,
    *,
    hsa_override: str = "auto",
    timeout_s: float = CHILD_TIMEOUT_S,
) -> list[LlamaResult]:
    """Run llama-bench from each installed llama.cpp build (cpu, vulkan, rocm)."""
    out: list[LlamaResult] = []
    base_env = {k: v for k, v in os.environ.items() if k != "HSA_OVERRIDE_GFX_VERSION"}
    for name, folder in builds.items():
        exe = folder / "llama-bench"
        if not exe.is_file():
            out.append(LlamaResult(name, Outcome.UNAVAILABLE))
            continue
        attempts = override_attempts(probe, hsa_override) if name == "rocm" else [None]
        ngl = "0" if name == "cpu" else "99"
        res = LlamaResult(name, Outcome.FAILED)
        for ov in attempts:
            env = dict(base_env)
            if ov:
                env["HSA_OVERRIDE_GFX_VERSION"] = ov
            cmd = [
                str(exe),
                "-m",
                str(gguf),
                "-ngl",
                ngl,
                "-p",
                "512",
                "-n",
                "128",
                "-r",
                "2",
                "-o",
                "json",
            ]
            try:
                proc = subprocess.run(  # noqa: S603 - operator-installed binary
                    cmd, capture_output=True, text=True, timeout=timeout_s, env=env, check=False
                )
            except subprocess.TimeoutExpired:
                res = LlamaResult(name, Outcome.TIMEOUT, hsa_override=ov)
                continue
            pp, tg = parse_llama_bench(proc.stdout)
            if proc.returncode != 0 or tg is None:
                res = LlamaResult(
                    name, Outcome.FAILED, hsa_override=ov, error=f"Exit{abs(proc.returncode)}"
                )
                continue
            res = LlamaResult(name, Outcome.OK, hsa_override=ov, prompt_tps=pp, gen_tps=tg)
            break
        out.append(res)
    return out
