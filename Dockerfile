# syntax=docker/dockerfile:1
# Siftar, CPU image. GPU variants: docker/vulkan.Dockerfile, docker/rocm.Dockerfile.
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
# ffmpeg reads a few frames from each video (no network protocols are used).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin siftar
COPY --from=build /deps /opt/siftar/deps
COPY --from=build /app /opt/siftar/app
ENV PYTHONPATH=/opt/siftar/app:/opt/siftar/deps \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SIFTAR_CONFIG=/etc/siftar/siftar.toml
USER 1000:1000
VOLUME ["/data"]
ENTRYPOINT ["python", "-m", "siftar"]
CMD ["status"]
