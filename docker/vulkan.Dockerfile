# syntax=docker/dockerfile:1
# Sifter with Vulkan acceleration (AMD, Intel and most GPUs through Mesa).
#   ONNX models: onnxruntime + the WebGPU plugin (Dawn on Vulkan)
#   GGUF models: llama.cpp's Vulkan build, from the upstream image
# Build: docker build -f docker/vulkan.Dockerfile -t sifter:vulkan .
ARG LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp:full-vulkan
FROM ${LLAMA_IMAGE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg mesa-vulkan-drivers libvulkan1 \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /opt/llama && ln -s /app /opt/llama/vulkan

WORKDIR /src
COPY requirements/vulkan.lock pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python3 -m venv /opt/sifter/venv \
 && /opt/sifter/venv/bin/pip install --no-cache-dir --require-hashes -r vulkan.lock \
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
