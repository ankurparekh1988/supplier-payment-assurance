# syntax=docker/dockerfile:1
# Every base image is pinned by digest; Dependabot proposes updates for review.

# --- Web UI build (Node 22) ---
FROM node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/index.html web/vite.config.ts web/tsconfig.json web/tsconfig.app.json web/tsconfig.node.json ./
COPY web/src ./src
RUN npx tsc -p tsconfig.app.json --noEmit && npx vite build

# --- uv binary (pinned) ---
FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

# --- Runtime (Python 3.12) ---
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS runtime
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=uv /uv /usr/local/bin/uv

# Targeted OS fixes the base digest doesn't have yet (Trivy, fixable HIGH: CVE-2026-124851 in
# libzstd1; CVE-2026-107494 and CVE-2026-124709 in OpenSSL).
# Not version-pinned: Debian's security archive drops superseded patch versions, so an exact
# pin would break the build. The Trivy gate verifies the result. Remove each when Dependabot moves
# the base to a digest that already includes its fix.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends --only-upgrade libzstd1 libssl3t64 openssl openssl-provider-legacy \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app

# Dependencies first (cached), then the project, both strictly from the lockfile.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev && rm /usr/local/bin/uv

COPY --from=web /web/dist ./web-dist

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin spa
USER 10001

ENV PATH=/app/.venv/bin:$PATH \
    SPA_WEB_DIST_DIR=/app/web-dist
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
CMD ["uvicorn", "--factory", "spa.main:build_app", "--host", "0.0.0.0", "--port", "8000"]
