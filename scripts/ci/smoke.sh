#!/usr/bin/env bash
# Smoke-test the built image through docker compose: endpoints, non-root user, no SPA
# fallback over API errors, a real database outage and recovery, and browser checks
# (Playwright + axe) for both outcomes. Local-only: no cloud resources.
set -euo pipefail

BASE="http://127.0.0.1:8000"
PLAYWRIGHT_IMAGE="mcr.microsoft.com/playwright:v1.66.0-noble@sha256:34fd38488e4367bb217f88795119f8f07eb2822ee8684d7f24d3430945319bbe"

fail() { echo "FAIL: $*"; docker compose logs api --tail 50 || true; exit 1; }

# The browser image must match the locked @playwright/test version (package.json pins it
# exactly). Dependabot can't update this image tag, so a mismatch fails here, clearly.
locked="$(grep -A1 '"node_modules/@playwright/test"' web/package-lock.json | sed -n 's/.*"version": "\(.*\)".*/\1/p')"
case "$PLAYWRIGHT_IMAGE" in
  *":v$locked-"*) ;;
  *) echo "FAIL: Playwright image does not match @playwright/test $locked; update PLAYWRIGHT_IMAGE"; exit 1 ;;
esac
code() { curl --silent --output /dev/null --write-out '%{http_code}' --max-time 10 "$BASE$1"; }

wait_for() {
  local path="$1" want="$2" tries="${3:-60}"
  for _ in $(seq 1 "$tries"); do
    [ "$(code "$path")" = "$want" ] && return 0
    sleep 2
  done
  fail "$path did not return $want"
}

playwright() {
  # pwd -W gives a Docker-usable path under Git Bash on Windows; plain pwd elsewhere.
  local web_dir
  web_dir="$(pwd -W 2>/dev/null || pwd)/web"
  MSYS_NO_PATHCONV=1 docker run --rm --network spa_default \
    -e SPA_BASE_URL=http://api:8000 -e SPA_EXPECT="$1" \
    -v "$web_dir:/src:ro" "$PLAYWRIGHT_IMAGE" \
    sh -c 'cp -r /src /w && cd /w && rm -rf node_modules && npm ci --no-audit --no-fund >/dev/null && npx playwright test'
}

# --no-build: run exactly the image that was built and scanned, never a rebuild. The api
# depends on the one-shot provision and migrate services, so they run first.
docker compose up --detach --no-build db api
scanned="$(docker image inspect --format '{{.Id}}' spa-api:local)"
running="$(docker inspect --format '{{.Image}}' "$(docker compose ps --quiet api)")"
[ "$scanned" = "$running" ] || fail "api container is not running the scanned image"
wait_for /ready 200

# Migrations ran as their own one-shot service, and both setup steps are safe to rerun
# on the existing volume.
[ "$(docker compose ps --all --format '{{.ExitCode}}' migrate)" = 0 ] || fail "migrate did not succeed"
docker compose run --rm --no-deps provision >/dev/null || fail "provision rerun failed"
docker compose run --rm --no-deps migrate >/dev/null || fail "migrate rerun failed"

# The API holds only its own identity and connects as the unprivileged spa_app. The
# sign-in settings are present but empty here, so sign-in is off. The idle limit isn't secret.
api_env="$(docker compose exec -T api env | cut -d= -f1 | grep '^SPA_' | sort | xargs)"
expected_env="SPA_DATABASE_PASSWORD SPA_DATABASE_URL SPA_ENTRA_ALLOWED_TENANTS"
expected_env="$expected_env SPA_ENTRA_API_CLIENT_ID SPA_ENTRA_SPA_CLIENT_ID SPA_PSEUDONYM_KEY"
expected_env="$expected_env SPA_SESSION_IDLE_MINUTES SPA_WEB_DIST_DIR SPA_WINDOW_STATE"
[ "$api_env" = "$expected_env" ] \
  || fail "api environment holds unexpected settings: $api_env"
identity="$(docker compose exec -T api python - <<'PY'
import asyncio

from sqlalchemy import text

from spa.db.engine import identity_engine
from spa.settings import Settings


async def main() -> None:
    # The same identity and auth path the API process uses.
    settings = Settings()
    url = settings.database_url.get_secret_value()
    async with identity_engine(url, settings.auth(), pool_size=1) as engine:
        async with engine.connect() as connection:
            row = (await connection.execute(text(
                "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles"
                " WHERE rolname = current_user"
            ))).one()
    print(*row)


asyncio.run(main())
PY
)"
[ "$identity" = "spa_app False False" ] || fail "api database identity is '$identity'"
echo "migrations ok; api connects as: $identity"

[ "$(code /health)" = 200 ] || fail "/health"
[ "$(code /openapi.json)" = 200 ] || fail "/openapi.json"
curl --silent --fail "$BASE/" | grep -q "<title>Supplier Payment Assurance</title>" || fail "UI not served"
[ "$(code /api/does-not-exist)" = 404 ] || fail "unknown path must stay 404"
# The image carries no test code, and the test launcher's routes don't exist in it.
docker run --rm --entrypoint sh spa-api:local -c '! test -e tests' || fail "image contains tests"
[ "$(code /__e2e/token)" = 404 ] || fail "/__e2e/token must be 404 in the product image"
# Sign-in isn't configured in this stack, so protected routes fail closed.
[ "$(code /api/v1/me)" = 503 ] || fail "/api/v1/me must be 503 without sign-in configured"
if curl --silent "$BASE/api/does-not-exist" | grep -qi "<!doctype html>"; then
  fail "SPA fallback served HTML over a 404"
fi
[ "$(docker compose exec -T api id -u)" != 0 ] || fail "container runs as root"
echo "endpoints ok; api uid=$(docker compose exec -T api id -u)"

playwright ready

docker compose stop db
wait_for /ready 503 15
[ "$(code /health)" = 200 ] || fail "/health must stay 200 during an outage"
playwright unavailable

docker compose start db
wait_for /ready 200
echo "outage and recovery ok"
