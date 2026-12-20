# syntax=docker/dockerfile:1
# Siftar with Vulkan acceleration (AMD, Intel and most GPUs through Mesa).
#   ONNX models: onnxruntime + the WebGPU plugin (Dawn on Vulkan)
#   GGUF models: llama.cpp's Vulkan build, from the upstream image
# Build: docker build -f docker/vulkan.Dockerfile -t siftar:vulkan .
# Pinned by digest (the multi-arch index), so a rebuild gets the same llama.cpp.
ARG LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp:full-vulkan@sha256:69764df15e8b92821da621cda2a9b88ab448837725a33f552345571002437d07
FROM ${LLAMA_IMAGE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg mesa-vulkan-drivers libvulkan1 \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /opt/llama && ln -s /app /opt/llama/vulkan

WORKDIR /src
COPY requirements/vulkan.lock pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python3 -m venv /opt/siftar/venv \
 && /opt/siftar/venv/bin/pip install --no-cache-dir --require-hashes -r vulkan.lock \
 && /opt/siftar/venv/bin/pip install --no-cache-dir --no-deps . \
 && rm -rf /src

RUN (getent passwd 1000 >/dev/null || useradd --uid 1000 --user-group --no-create-home siftar)
ENV PATH=/opt/siftar/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SIFTAR_CONFIG=/etc/siftar/siftar.toml
WORKDIR /
USER 1000:1000
ENTRYPOINT ["python", "-m", "siftar"]
CMD ["accel", "probe"]
