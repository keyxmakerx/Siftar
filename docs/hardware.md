# Hardware acceleration

Siftar runs everything on the CPU by default. A GPU is used only after the
speed test shows it gives the same results as the CPU on the same inputs, and
the CPU is always the fallback if a GPU fails at run time.

| Backend | ONNX models (taggers, detectors) | GGUF models (captioner) | Needs |
|---|---|---|---|
| `cpu` | onnxruntime | llama.cpp, CPU | nothing |
| `vulkan` | onnxruntime + WebGPU plugin (Dawn on Vulkan) | llama.cpp, Vulkan | `/dev/dri`, Mesa RADV |
| `rocm` | onnxruntime-migraphx | llama.cpp, HIP | `/dev/dri`, `/dev/kfd`, ROCm runtime |

Each backend has its own image: `siftar:latest` (CPU), `siftar:vulkan` and
`siftar:rocm`. See `compose.gpu.yaml`.

## AMD integrated graphics (Radeon 780M and similar)

The Radeon 780M (Ryzen 7 8700G, 8840U and others) is `gfx1103`. ROCm lists it
only in recent releases, and some ROCm builds still lack kernels for it. The
usual workaround is `HSA_OVERRIDE_GFX_VERSION=11.0.0`, which makes ROCm run the
`gfx1100` kernels on it. With `[accel] hsa_override = "auto"` the speed test
tries ROCm as is first, then with the override, and records which one worked.

Vulkan needs no override and no ROCm install, so it is the simpler path.

An integrated GPU has no memory of its own. It uses a fixed slice of system
RAM set in the BIOS (often called "UMA frame buffer size"), plus more on demand
("GTT"). `siftar accel probe` reports both. Large models load faster and more
reliably with a bigger fixed slice; 8 to 16 GB is a good start on a machine
with plenty of RAM.

## Running the speed test

```sh
siftar accel probe                         # what this machine can run
siftar models fetch my-tagger@1.0.0
siftar accel bench my-tagger@1.0.0 --save  # time each backend, remember the pick
```

Each backend runs in its own process with a time limit, so a GPU driver that
hangs or crashes can't take Siftar down. The report holds timings, memory use
and agreement with the CPU, nothing else:

```json
{
  "model": "my-tagger",
  "pick": "vulkan",
  "results": [
    {"backend": "cpu", "outcome": "ok", "median_ms": 0.0},
    {"backend": "vulkan", "outcome": "ok", "median_ms": 0.0, "agreement": 1.0},
    {"backend": "rocm", "outcome": "ok", "hsa_override": "11.0.0", "median_ms": 0.0, "agreement": 1.0}
  ]
}
```

Outcomes: `ok`, `unavailable` (not installed or no device), `fell_back` (the
GPU was not actually used), `failed`, `timeout`, `mismatch` (results differ
from the CPU by more than 1% of top labels; never picked).

For GGUF models, the speed test runs `llama-bench` from each llama.cpp build in
`[accel] llama_cpp` and reports prompt and generation speed in tokens per
second.

## Status

The probe, the session fallback, the speed test and its CPU path are tested in
CI. The Vulkan and ROCm paths can only be checked on real hardware; please
share the output of `siftar accel bench` (it holds no library data) when
reporting results.
