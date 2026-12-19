# syntax=docker/dockerfile:1
# Sifter, CPU image. GPU variants (vulkan, rocm) build on this in a later phase.
FROM python:3.12-slim AS build
WORKDIR /src
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock --target /deps
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps . --target /app

FROM python:3.12-slim
LABEL org.opencontainers.image.title="sifter" \
      org.opencontainers.image.description="Offline tagging, sorting and archiving for Immich" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin sifter
COPY --from=build /deps /opt/sifter/deps
COPY --from=build /app /opt/sifter/app
ENV PYTHONPATH=/opt/sifter/app:/opt/sifter/deps \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SIFTER_CONFIG=/etc/sifter/sifter.toml
USER 1000:1000
VOLUME ["/data"]
ENTRYPOINT ["python", "-m", "sifter"]
CMD ["status"]
