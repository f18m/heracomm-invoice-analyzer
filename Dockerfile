# hera: `hera serve`, the self-hosted web application (web UI + daily sync).
# Build: docker build -t hera .   Run: see compose.yaml (users) and compose.dev.yaml (development).

FROM python:3.13-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
# the version setuptools-scm would read from git, which is not in the build context
# (.github/workflows/docker.yml passes the tag-based one)
ARG VERSION=0+docker
ENV SETUPTOOLS_SCM_PRETEND_VERSION_FOR_HERACOMM_INVOICE_ANALYZER=$VERSION
WORKDIR /app
# dependencies first, so code changes reuse this layer
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-editable --no-dev --extra server
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable --no-dev --extra server

FROM python:3.13-slim
# tzdata: TZ (e.g. Europe/Rome) sets the local time of the daily sync
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home --shell /usr/sbin/nologin hera \
    && mkdir -p /data /inbox \
    && chown hera:hera /data
COPY --from=builder /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    HERA_DATA_DIR=/data \
    HERA_HOST=0.0.0.0 \
    HERA_PORT=8080
USER hera
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=1m --timeout=5s --start-period=30s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]
CMD ["hera", "serve"]
