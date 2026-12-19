"""Hardware acceleration: probing, ONNX sessions, llama.cpp and the speed test.

Three backends, always with the CPU as the fallback:

* ``cpu``: onnxruntime on the processor. Always works.
* ``vulkan``: onnxruntime's WebGPU plugin (Dawn on Vulkan) for ONNX models,
  and llama.cpp's Vulkan build for GGUF models. Needs only the Mesa driver.
* ``rocm``: onnxruntime's MIGraphX provider and llama.cpp's HIP build. On GPUs
  the installed ROCm does not list (such as gfx1103, the Radeon 780M),
  ``HSA_OVERRIDE_GFX_VERSION`` makes ROCm treat it as a close relative.

A GPU backend is only used after the speed test shows it gives the same
results as the CPU on the same inputs.
"""

import enum


class Backend(enum.StrEnum):
    CPU = "cpu"
    VULKAN = "vulkan"
    ROCM = "rocm"
