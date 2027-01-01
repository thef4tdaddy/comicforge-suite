FROM node:24-bookworm-slim AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
COPY assets/ /build/assets/
RUN npm run build

FROM python:3.13-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7 AS build

WORKDIR /build
COPY backend/pyproject.toml ./pyproject.toml
COPY backend/src ./src
RUN python -m pip wheel --no-cache-dir --wheel-dir /wheels ".[conversion,optimize]"

FROM python:3.13-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7 AS runtime

LABEL org.opencontainers.image.title="ComicForge" \
      org.opencontainers.image.description="Self-hosted, filesystem-first digital comic library management suite" \
      org.opencontainers.image.source="https://github.com/thef4tdaddy/comicforge-suite" \
      org.opencontainers.image.licenses="PolyForm-Noncommercial-1.0.0"

ARG COMICFORGE_DEFAULT_LOG_LEVEL=INFO
ARG COMICFORGE_BUILD_REVISION
ARG COMICFORGE_BUILD_CHANNEL=local
ENV COMICFORGE_LOG_LEVEL=${COMICFORGE_DEFAULT_LOG_LEVEL} \
    PYTHONDONTWRITEBYTECODE=1 \
    COMICFORGE_BUILD_REVISION=${COMICFORGE_BUILD_REVISION} \
    COMICFORGE_BUILD_CHANNEL=${COMICFORGE_BUILD_CHANNEL} \
    PYTHONUNBUFFERED=1 \
    COMICFORGE_STATE_DIR=/config/core

RUN apt-get update \
    && apt-get install -y --no-install-recommends libarchive13 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 comicforge \
    && useradd --uid 10001 --gid comicforge --home-dir /config \
        --no-create-home --shell /usr/sbin/nologin comicforge \
    && mkdir -p /config \
    && chown comicforge:comicforge /config

WORKDIR /app
RUN --mount=type=bind,from=build,source=/wheels,target=/wheels \
    python -m pip install --no-cache-dir --no-index --find-links=/wheels "comicforge-suite[conversion,optimize]" \
    && python -m pip uninstall -y pip setuptools \
    && rm -rf /usr/local/lib/python3.13/site-packages/pip* \
              /usr/local/lib/python3.13/site-packages/setuptools* \
              /usr/local/bin/pip*
COPY --from=frontend-build /build/frontend/build /app/frontend

USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health/live', timeout=3)"]

CMD ["uvicorn", "comicforge.api.container:create_container_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
