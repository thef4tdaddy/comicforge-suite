#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 IMAGE_REF" >&2
  exit 1
fi

IMAGE="$1"
WORK_DIR="$(mktemp -d)"
DEFAULT_CONTAINER="comicforge-smoke-default-$$"
CUSTOM_CONTAINER="comicforge-smoke-custom-$$"
DEFAULT_PORT=18000
CUSTOM_PORT=18001

cleanup() {
  local status=$?
  if [ "$status" -ne 0 ]; then
    echo "=== Smoke test failed; container logs ===" >&2
    docker logs "$DEFAULT_CONTAINER" 2>&1 || true
    docker logs "$CUSTOM_CONTAINER" 2>&1 || true
  fi
  docker rm --force "$DEFAULT_CONTAINER" >/dev/null 2>&1 || true
  docker rm --force "$CUSTOM_CONTAINER" >/dev/null 2>&1 || true
  rm -rf "$WORK_DIR" || true
  exit "$status"
}
trap cleanup EXIT

echo "=== Recording runtime image size ==="
IMAGE_SIZE_BYTES="$(docker image inspect --format '{{.Size}}' "$IMAGE")"
IMAGE_SIZE_MIB="$(python3 -c "print(f'{int(${IMAGE_SIZE_BYTES}) / (1024 * 1024):.1f}')")"
echo "Runtime image size (${IMAGE}): ${IMAGE_SIZE_MIB} MiB (${IMAGE_SIZE_BYTES} bytes)"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "### Runtime Container Validation"
    echo "- Image: \`${IMAGE}\`"
    echo "- Uncompressed size (linux/amd64): **${IMAGE_SIZE_MIB} MiB** (\`${IMAGE_SIZE_BYTES}\` bytes)"
  } >> "$GITHUB_STEP_SUMMARY"
fi

echo "=== Verifying runtime-only composition and excluded tooling ==="
docker run --rm --entrypoint /bin/sh "$IMAGE" -eu -c '
  test "$(id -u)" = "10001"
  test "$(id -g)" = "10001"
  test -s /app/frontend/index.html

  for forbidden_cmd in node npm npx git pytest ruff eslint prettier vitest; do
    if command -v "$forbidden_cmd" >/dev/null 2>&1; then
      echo "Forbidden command present in runtime image: $forbidden_cmd" >&2
      exit 1
    fi
  done

  for forbidden_path in \
    /app/.git \
    /app/.github \
    /app/tests \
    /app/backend \
    /app/frontend/node_modules \
    /wheels \
    /app/coverage.xml \
    /app/.pytest_cache \
    /app/.ruff_cache; do
    if [ -e "$forbidden_path" ]; then
      echo "Forbidden path present in runtime image: $forbidden_path" >&2
      exit 1
    fi
  done

  python -c "
import importlib.util
import comicforge
import fastapi
import libarchive
import pydantic
import uvicorn
from comicforge.modules.optimize.cbr import plan_conversion

assert plan_conversion is not None
for forbidden_pkg in (\"pytest\", \"pytest_cov\", \"coverage\", \"ruff\", \"httpx\"):
    if importlib.util.find_spec(forbidden_pkg) is not None:
        raise SystemExit(f\"Forbidden dev Python package present: {forbidden_pkg}\")
print(\"Runtime Python environment verified.\")
"
'

echo "=== Starting isolated container with default UID/GID (10001:10001) ==="
mkdir -p "$WORK_DIR/config-default" "$WORK_DIR/library"
chmod 0777 "$WORK_DIR/config-default"
chmod 0755 "$WORK_DIR/library"

docker run --detach --name "$DEFAULT_CONTAINER" \
  --publish "127.0.0.1:${DEFAULT_PORT}:8000" \
  --volume "$WORK_DIR/config-default:/config" \
  --volume "$WORK_DIR/library:/library:ro" \
  "$IMAGE" >/dev/null

wait_for_live() {
  local port="$1"
  for _ in $(seq 1 30); do
    if curl --fail --silent "http://127.0.0.1:${port}/api/health/live" \
        | grep --fixed-strings --quiet '"status":"ok"'; then
      return 0
    fi
    sleep 1
  done
  echo "Container failed to pass /api/health/live on port ${port}" >&2
  return 1
}

wait_for_live "$DEFAULT_PORT"

echo "=== Checking health, readiness, version, and static UI ==="
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/api/health/live" \
  | grep --fixed-strings --quiet '"status":"ok"'
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/api/health/ready" \
  | grep --fixed-strings --quiet '"ready":true'
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/api/health" \
  | grep --fixed-strings --quiet '"status":"ok"'
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/api/version" \
  | grep --fixed-strings --quiet '"name":"ComicForge"'
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/" \
  | grep --fixed-strings --quiet "ComicForge"
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/settings" \
  | grep --fixed-strings --quiet "ComicForge"

NOT_FOUND_CODE="$(curl --silent --output /dev/null --write-out '%{http_code}' \
  "http://127.0.0.1:${DEFAULT_PORT}/api/nonexistent-smoke-route")"
test "$NOT_FOUND_CODE" = "404"

echo "=== Checking authenticated API behavior ==="
UNAUTH_CODE="$(curl --silent --output /dev/null --write-out '%{http_code}' \
  "http://127.0.0.1:${DEFAULT_PORT}/api/settings")"
test "$UNAUTH_CODE" = "401"

ADMIN_TOKEN="$(docker exec "$DEFAULT_CONTAINER" cat /config/core/admin-token)"
test -n "$ADMIN_TOKEN"

curl --fail --silent \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://127.0.0.1:${DEFAULT_PORT}/api/settings" \
  | grep --fixed-strings --quiet '"revision"'

curl --fail --silent \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  "http://127.0.0.1:${DEFAULT_PORT}/api/settings/export" \
  | grep --fixed-strings --quiet '"schema_version":1'

echo "=== Waiting for Docker HEALTHCHECK ==="
for _ in $(seq 1 30); do
  if [ "$(docker inspect --format '{{.State.Health.Status}}' "$DEFAULT_CONTAINER")" = "healthy" ]; then
    break
  fi
  sleep 2
done
test "$(docker inspect --format '{{.State.Health.Status}}' "$DEFAULT_CONTAINER")" = "healthy"

echo "=== Verifying custom UID/GID and volume compatibility ==="
CUSTOM_UID="$(id -u)"
CUSTOM_GID="$(id -g)"
mkdir -p "$WORK_DIR/config-custom"
chmod 0700 "$WORK_DIR/config-custom"

docker run --detach --name "$CUSTOM_CONTAINER" \
  --user "${CUSTOM_UID}:${CUSTOM_GID}" \
  --publish "127.0.0.1:${CUSTOM_PORT}:8000" \
  --volume "$WORK_DIR/config-custom:/config" \
  --volume "$WORK_DIR/library:/library:ro" \
  "$IMAGE" >/dev/null

wait_for_live "$CUSTOM_PORT"
test "$(docker exec "$CUSTOM_CONTAINER" id -u)" = "$CUSTOM_UID"
test "$(docker exec "$CUSTOM_CONTAINER" id -g)" = "$CUSTOM_GID"

curl --fail --silent "http://127.0.0.1:${CUSTOM_PORT}/api/health/ready" \
  | grep --fixed-strings --quiet '"ready":true'

CUSTOM_UNAUTH_CODE="$(curl --silent --output /dev/null --write-out '%{http_code}' \
  "http://127.0.0.1:${CUSTOM_PORT}/api/settings")"
test "$CUSTOM_UNAUTH_CODE" = "401"

CUSTOM_TOKEN="$(docker exec "$CUSTOM_CONTAINER" cat /config/core/admin-token)"
test -n "$CUSTOM_TOKEN"

curl --fail --silent \
  -H "Authorization: Bearer ${CUSTOM_TOKEN}" \
  "http://127.0.0.1:${CUSTOM_PORT}/api/settings" \
  | grep --fixed-strings --quiet '"revision"'

echo "=== All container runtime smoke checks passed ==="
