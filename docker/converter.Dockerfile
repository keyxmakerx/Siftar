# syntax=docker/dockerfile:1
# Siftar's converter: turns a model published only as safetensors (such as
# Hydra) into ONNX, once, on your machine. It is never part of the runtime
# images: it carries torch (CPU only) and is used for a few minutes.
#
# Run it with no network, a read-only root, the models folder read-only and one
# folder to write to (compose.yaml; docs/models.md). As a service it waits for
# "Add" on the Models page ("converter"); by hand:
#   docker compose run --rm converter convert hydra-3.5
FROM python:3.12-slim AS build
WORKDIR /src
COPY requirements/cpu.in requirements/converter.in requirements/converter.lock ./requirements/
RUN pip install --no-cache-dir --require-hashes -r requirements/converter.lock --target /deps
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps . --target /app

FROM python:3.12-slim
LABEL org.opencontainers.image.title="siftar-converter" \
      org.opencontainers.image.description="One-time safetensors to ONNX converter for Siftar (no network)" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin siftar
# The converter's work volume (compose.yaml) takes this folder's owner when
# Docker first creates it, so both the fetcher and the converter can write it.
RUN install -d -o 1000 -g 1000 -m 0755 /work
COPY --from=build /deps /opt/siftar/deps
COPY --from=build /app /opt/siftar/app
ENV PYTHONPATH=/opt/siftar/app:/opt/siftar/deps \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ORT_DISABLE_TELEMETRY=1 \
    OMP_NUM_THREADS=4
USER 1000:1000
ENTRYPOINT ["python", "-m", "siftar"]
CMD ["convert", "--help"]
