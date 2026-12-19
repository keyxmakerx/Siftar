# syntax=docker/dockerfile:1
# Sifter with ROCm acceleration (AMD GPUs). Experimental: large image.
#   ONNX models: onnxruntime-migraphx (needs the MIGraphX runtime)
#   GGUF models: llama.cpp's HIP build, from the upstream image
# GPUs that the installed ROCm does not list (such as gfx1103, the Radeon 780M)
# are tried with HSA_OVERRIDE_GFX_VERSION by the speed test; see docs/hardware.md.
# Build: docker build -f docker/rocm.Dockerfile -t sifter:rocm .
ARG LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp:full-rocm
FROM ${LLAMA_IMAGE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg migraphx \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /opt/llama && ln -s /app /opt/llama/rocm

WORKDIR /src
COPY requirements/rocm.lock pyproject.toml README.md LICENSE ./
COPY src ./src
# onnxruntime-migraphx provides the onnxruntime module in place of the CPU wheel.
RUN python3 -m venv /opt/sifter/venv \
 && /opt/sifter/venv/bin/pip install --no-cache-dir --require-hashes -r rocm.lock \
 && /opt/sifter/venv/bin/pip install --no-cache-dir --no-deps . \
 && rm -rf /src

RUN (getent passwd 1000 >/dev/null || useradd --uid 1000 --user-group --no-create-home sifter)
ENV PATH=/opt/sifter/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SIFTER_CONFIG=/etc/sifter/sifter.toml
WORKDIR /
USER 1000:1000
ENTRYPOINT ["python", "-m", "sifter"]
CMD ["accel", "probe"]
