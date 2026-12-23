# syntax=docker/dockerfile:1
# Siftar, CPU image. GPU variants: docker/vulkan.Dockerfile, docker/rocm.Dockerfile.
# whisper.cpp's whisper-cli, for writing down speech in videos (speech/).
# Built from one pinned upstream commit; the build fails if the checkout is
# anything else. CPU only, portable (no -march=native), static, no OpenMP.
FROM python:3.12-slim AS whisper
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

FROM python:3.12-slim AS build
WORKDIR /src
COPY requirements/cpu.lock ./
RUN pip install --no-cache-dir --require-hashes -r cpu.lock --target /deps
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps . --target /app

FROM python:3.12-slim
LABEL org.opencontainers.image.title="siftar" \
      org.opencontainers.image.description="Offline tagging, sorting and archiving for Immich" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
# ffmpeg reads a few frames from each video, and the sound for speech (no
# network protocols are used).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin siftar
# The work volume (compose.yaml) takes this folder's owner when Docker first
# creates it, so the fetcher can leave hand-off files there.
RUN install -d -o 1000 -g 1000 -m 0755 /work
COPY --from=build /deps /opt/siftar/deps
COPY --from=build /app /opt/siftar/app
COPY --from=whisper /out/whisper-cli /opt/whisper/whisper-cli
ENV PYTHONPATH=/opt/siftar/app:/opt/siftar/deps \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ORT_DISABLE_TELEMETRY=1 \
    SIFTAR_CONFIG=/etc/siftar/siftar.toml
USER 1000:1000
VOLUME ["/data"]
ENTRYPOINT ["python", "-m", "siftar"]
CMD ["status"]
