# syntax=docker/dockerfile:1
# Every base image is pinned by digest; Dependabot proposes updates for review.

# --- Web UI build (Node 22) ---
FROM node:22-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/index.html web/vite.config.ts web/dev-api.ts web/tsconfig.json web/tsconfig.app.json web/tsconfig.node.json ./
COPY web/src ./src
RUN npx tsc -p tsconfig.app.json --noEmit && npx vite build

# --- uv binary (pinned) ---
FROM ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 AS uv

# --- Runtime (Python 3.12) ---
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=uv /uv /usr/local/bin/uv

# Targeted OS fixes the base digest doesn't have yet (Trivy, fixable HIGH: CVE-2026-124851 in
# libzstd1; CVE-2026-107494 and CVE-2026-124709 in OpenSSL; CVE-2026-136270 in glibc).
# Not version-pinned: Debian's security archive drops superseded patch versions, so an exact
# pin would break the build. The Trivy gate verifies the result. Remove each when Dependabot moves
# the base to a digest that already includes its fix.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends --only-upgrade libzstd1 libssl3t64 openssl openssl-provider-legacy libc6 libc-bin login.defs passwd \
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
