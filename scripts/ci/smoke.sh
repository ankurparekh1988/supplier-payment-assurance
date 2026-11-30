#!/usr/bin/env bash
# Smoke-test the built image through docker compose: endpoints, non-root user, no SPA
# fallback over API errors, a real database outage and recovery, and browser checks
# (Playwright + axe) for both outcomes. Local-only: no cloud resources.
set -euo pipefail

BASE="http://127.0.0.1:8000"
PLAYWRIGHT_IMAGE="mcr.microsoft.com/playwright:v1.65.1-noble@sha256:1507cbfc550a63a6b7396791ca4f00df17beb56342d2447b3f106c306f525579"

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

# --no-build: run exactly the image that was built and scanned, never a rebuild.
docker compose up --detach --no-build db api
scanned="$(docker image inspect --format '{{.Id}}' spa-api:local)"
running="$(docker inspect --format '{{.Image}}' "$(docker compose ps --quiet api)")"
[ "$scanned" = "$running" ] || fail "api container is not running the scanned image"
wait_for /ready 200

[ "$(code /health)" = 200 ] || fail "/health"
[ "$(code /openapi.json)" = 200 ] || fail "/openapi.json"
curl --silent --fail "$BASE/" | grep -q "<title>Supplier Payment Assurance</title>" || fail "UI not served"
[ "$(code /api/does-not-exist)" = 404 ] || fail "unknown path must stay 404"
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
