"""One speed-test run in its own process.

A GPU driver can hang or crash the process that loads it, so every backend is
tried in a child process with a time limit. The child reads a JSON request on
stdin, writes outputs to a .npy file (no pickle) and prints a JSON result of
timings and counts on stdout.

Request: {"model": path, "backend": "cpu", "runs": 5, "seed": 0, "batch": 1,
          "threads": 4, "out": path}
"""

from __future__ import annotations

import json
import resource
import statistics
import sys
import time
from pathlib import Path

from . import Backend
from .onnx import open_session

_DTYPES = {
    "tensor(float)": "float32",
    "tensor(float16)": "float16",
    "tensor(uint8)": "uint8",
    "tensor(int64)": "int64",
    "tensor(int32)": "int32",
}


def _inputs(session, seed: int, batch: int):  # noqa: ANN001, ANN202
    """Deterministic synthetic inputs shaped like the model's inputs."""
    import numpy as np

    rng = np.random.default_rng(seed)
    feeds = {}
    for inp in session.get_inputs():
        shape = [
            d if isinstance(d, int) and d > 0 else (batch if i == 0 else 1)
            for i, d in enumerate(inp.shape)
        ]
        dtype = _DTYPES.get(inp.type, "float32")
        if dtype.startswith("float"):
            feeds[inp.name] = rng.random(shape, dtype=np.float32).astype(dtype)
        else:
            feeds[inp.name] = rng.integers(0, 255, shape).astype(dtype)
    return feeds


def run(req: dict) -> dict:
    import numpy as np

    backend = Backend(req["backend"])
    t0 = time.perf_counter()
    opened = open_session(Path(req["model"]), backend, threads=int(req.get("threads", 4)))
    load_ms = (time.perf_counter() - t0) * 1000
    feeds = _inputs(opened.session, int(req.get("seed", 0)), int(req.get("batch", 1)))
    out = opened.session.run(None, feeds)  # warm-up, also the compared output
    times = []
    for _ in range(int(req.get("runs", 5))):
        t = time.perf_counter()
        opened.session.run(None, feeds)
        times.append((time.perf_counter() - t) * 1000)
    np.save(req["out"], np.asarray(out[0], dtype=np.float32), allow_pickle=False)
    times.sort()
    return {
        "backend": opened.backend.value,
        "fell_back": opened.fell_back,
        "load_ms": round(load_ms, 1),
        "median_ms": round(statistics.median(times), 2),
        "p95_ms": round(times[min(len(times) - 1, int(len(times) * 0.95))], 2),
        "peak_rss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
    }


def main() -> int:
    req = json.loads(sys.stdin.read())
    try:
        res = run(req)
    except Exception as exc:  # noqa: BLE001 - reported as a type name only
        res = {"error": type(exc).__name__}
    sys.stdout.write(json.dumps(res) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
