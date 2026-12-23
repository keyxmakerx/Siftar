# syntax=docker/dockerfile:1
# Siftar with Vulkan acceleration (AMD, Intel and most GPUs through Mesa).
#   ONNX models: onnxruntime + the WebGPU plugin (Dawn on Vulkan)
#   GGUF models: llama.cpp's Vulkan build, from the upstream image
# Build: docker build -f docker/vulkan.Dockerfile -t siftar:vulkan .
# Pinned by digest (the multi-arch index), so a rebuild gets the same llama.cpp.
ARG LLAMA_IMAGE=ghcr.io/ggml-org/llama.cpp:full-vulkan@sha256:69764df15e8b92821da621cda2a9b88ab448837725a33f552345571002437d07

# whisper.cpp's whisper-cli, for writing down speech in videos (speech/).
# Built from one pinned upstream commit; the build fails if the checkout is
# anything else. CPU only, portable (no -march=native), static, no OpenMP.
# Built on the same base as the image below, so it links the same C library.
FROM ${LLAMA_IMAGE} AS whisper
ARG WHISPER_COMMIT=c331e9ca30b539cb5104150cabd654b6d6cd011c
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates cmake g++ make \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --filter=blob:none https://github.com/ggml-org/whisper.cpp /whisper \
 && cd /whisper \
 && git checkout --detach "$WHISPER_COMMIT" \
 && test "$(git rev-parse HEAD)" = "$WHISPER_COMMIT" \
 && cmake -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++ \
      -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF \
      -DGGML_OPENMP=OFF -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_SERVER=OFF -DWHISPER_SDL2=OFF \
      "-DCMAKE_EXE_LINKER_FLAGS=-static-libstdc++ -static-libgcc" \
 && cmake --build build --target whisper-cli -j"$(nproc)" \
 && install -D -m 0555 build/bin/whisper-cli /out/whisper-cli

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

COPY --from=whisper /out/whisper-cli /opt/whisper/whisper-cli
RUN (getent passwd 1000 >/dev/null || useradd --uid 1000 --user-group --no-create-home siftar)
ENV PATH=/opt/siftar/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 ORT_DISABLE_TELEMETRY=1 \
    SIFTAR_CONFIG=/etc/siftar/siftar.toml
WORKDIR /
USER 1000:1000
ENTRYPOINT ["python", "-m", "siftar"]
CMD ["accel", "probe"]
