#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ] || [ "$#" -gt 4 ]; then
  echo "usage: $0 IMAGE_REF PLATFORM [EXPECTED_CONFIG_DIGEST] [OCI_PLATFORM_DIR]" >&2
  exit 1
fi

IMAGE="$1"
PLATFORM="$2"
EXPECTED_CONFIG="${3:-}"
OCI_PLATFORM_DIR="${4:-}"
ARCH_LABEL="${PLATFORM//\//-}"
WORK_DIR="$(mktemp -d)"
DEFAULT_CONTAINER="comicforge-smoke-${ARCH_LABEL}-default-$$"
CUSTOM_CONTAINER="comicforge-smoke-${ARCH_LABEL}-custom-$$"
UNHEALTHY_CONTAINER="comicforge-smoke-${ARCH_LABEL}-unhealthy-$$"
DEFAULT_PORT=18000
CUSTOM_PORT=18001
UNHEALTHY_PORT=18002

cleanup() {
  local status=$?
  if [ "$status" -ne 0 ]; then
    echo "=== Smoke test failed (${PLATFORM}); container logs ===" >&2
    docker logs "$DEFAULT_CONTAINER" 2>&1 || true
    docker logs "$CUSTOM_CONTAINER" 2>&1 || true
    docker logs "$UNHEALTHY_CONTAINER" 2>&1 || true
  fi
  docker rm --force "$DEFAULT_CONTAINER" >/dev/null 2>&1 || true
  docker rm --force "$CUSTOM_CONTAINER" >/dev/null 2>&1 || true
  docker rm --force "$UNHEALTHY_CONTAINER" >/dev/null 2>&1 || true
  rm -rf "$WORK_DIR" >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

echo "=== Verifying loaded image identity and size (${PLATFORM}) ==="
LOADED_CONFIG="$(docker image inspect --format '{{.Id}}' "$IMAGE")"
if [ -n "$EXPECTED_CONFIG" ]; then
  if [ "$LOADED_CONFIG" != "$EXPECTED_CONFIG" ]; then
    if [ -n "$OCI_PLATFORM_DIR" ]; then
      LOADED_LAYERS="$(docker image inspect --format '{{json .RootFS.Layers}}' "$IMAGE")"
      python3 - "$OCI_PLATFORM_DIR" "$EXPECTED_CONFIG" "$LOADED_LAYERS" <<'PY'
import json
import sys
from pathlib import Path

oci_dir = Path(sys.argv[1])
expected_config = sys.argv[2]
loaded_layers = json.loads(sys.argv[3])
config_hex = expected_config.removeprefix("sha256:")
config_data = json.loads((oci_dir / "blobs" / "sha256" / config_hex).read_text(encoding="utf-8"))
expected_layers = config_data.get("rootfs", {}).get("diff_ids", [])
if not expected_layers or loaded_layers != expected_layers:
    raise SystemExit(
        f"Loaded image layers mismatch OCI config {expected_config}: "
        f"loaded={loaded_layers!r} expected={expected_layers!r}"
    )
PY
    else
      echo "Loaded image ID ${LOADED_CONFIG} != expected config ${EXPECTED_CONFIG}" >&2
      exit 1
    fi
  fi
fi

IMAGE_SIZE_BYTES="$(docker image inspect --format '{{.Size}}' "$IMAGE")"
IMAGE_SIZE_MIB="$(python3 -c "print(f'{int(${IMAGE_SIZE_BYTES}) / (1024 * 1024):.1f}')")"
echo "Runtime image (${PLATFORM}): ${IMAGE_SIZE_MIB} MiB (${IMAGE_SIZE_BYTES} bytes), config=${LOADED_CONFIG}"

# Verify no /wheels layer was committed in image history.
if docker history --no-trunc --format '{{.CreatedBy}}' "$IMAGE" \
    | grep --fixed-strings --quiet 'COPY /wheels /wheels'; then
  echo "Forbidden /wheels COPY layer present in runtime image history" >&2
  exit 1
fi

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "- **${PLATFORM}** (\`${IMAGE}\`): **${IMAGE_SIZE_MIB} MiB** (\`${IMAGE_SIZE_BYTES}\` bytes), config \`${LOADED_CONFIG}\`"
  } >> "$GITHUB_STEP_SUMMARY"
fi

echo "=== Verifying runtime-only composition and excluded tooling (${PLATFORM}) ==="
docker run --rm --platform "$PLATFORM" --entrypoint /bin/sh "$IMAGE" -eu -c '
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
import PIL
import PIL.features
import pydantic
import uvicorn
from comicforge.modules.optimize.cbr import plan_conversion
from comicforge.modules.optimize.images import optimize_archive

assert plan_conversion is not None
assert optimize_archive is not None
assert PIL.features.check(\"webp\"), \"Pillow WebP support missing\"
for forbidden_pkg in (\"pytest\", \"pytest_cov\", \"coverage\", \"ruff\", \"httpx\"):
    if importlib.util.find_spec(forbidden_pkg) is not None:
        raise SystemExit(f\"Forbidden dev Python package present: {forbidden_pkg}\")
print(\"Runtime Python environment verified.\")
"
'

echo "=== Starting isolated container with default UID/GID 10001:10001 (${PLATFORM}) ==="
mkdir -p "$WORK_DIR/config-default" "$WORK_DIR/library"
chmod 0777 "$WORK_DIR/config-default"
chmod 0755 "$WORK_DIR/library"

docker run --detach --platform "$PLATFORM" --name "$DEFAULT_CONTAINER" \
  --publish "127.0.0.1:${DEFAULT_PORT}:8000" \
  --volume "$WORK_DIR/config-default:/config" \
  --volume "$WORK_DIR/library:/library:ro" \
  "$IMAGE" >/dev/null

wait_for_live() {
  local port="$1"
  for _ in $(seq 1 45); do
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

echo "=== Checking health/readiness contract, version, and static UI (${PLATFORM}) ==="
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/api/health/live" \
  | grep --fixed-strings --quiet '"status":"ok"'

# Readiness must be HTTP 200 with ready:true (status may be ok or degraded when idle/unconfigured).
READY_BODY="$(curl --fail --silent --write-out '\n%{http_code}' "http://127.0.0.1:${DEFAULT_PORT}/api/health/ready")"
READY_CODE="$(echo "$READY_BODY" | tail -n1)"
test "$READY_CODE" = "200"
echo "$READY_BODY" | grep --fixed-strings --quiet '"ready":true'

HEALTH_CODE="$(curl --silent --output /dev/null --write-out '%{http_code}' "http://127.0.0.1:${DEFAULT_PORT}/api/health")"
test "$HEALTH_CODE" = "200"

curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/api/version" \
  | grep --fixed-strings --quiet '"name":"ComicForge"'
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/" \
  | grep --fixed-strings --quiet "ComicForge"
curl --fail --silent "http://127.0.0.1:${DEFAULT_PORT}/settings" \
  | grep --fixed-strings --quiet "ComicForge"

NOT_FOUND_CODE="$(curl --silent --output /dev/null --write-out '%{http_code}' \
  "http://127.0.0.1:${DEFAULT_PORT}/api/nonexistent-smoke-route")"
test "$NOT_FOUND_CODE" = "404"

echo "=== Checking authenticated API behavior (${PLATFORM}) ==="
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

echo "=== Waiting for Docker HEALTHCHECK (${PLATFORM}) ==="
for _ in $(seq 1 30); do
  if [ "$(docker inspect --format '{{.State.Health.Status}}' "$DEFAULT_CONTAINER")" = "healthy" ]; then
    break
  fi
  sleep 2
done
test "$(docker inspect --format '{{.State.Health.Status}}' "$DEFAULT_CONTAINER")" = "healthy"

echo "=== Verifying custom UID/GID and volume compatibility (${PLATFORM}) ==="
CUSTOM_UID="$(id -u)"
CUSTOM_GID="$(id -g)"
mkdir -p "$WORK_DIR/config-custom"
chmod 0700 "$WORK_DIR/config-custom"

docker run --detach --platform "$PLATFORM" --name "$CUSTOM_CONTAINER" \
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

echo "=== Verifying readiness returns HTTP 503 when state storage is unavailable (${PLATFORM}) ==="
mkdir -p "$WORK_DIR/config-unhealthy"
chmod 0777 "$WORK_DIR/config-unhealthy"
docker run --detach --platform "$PLATFORM" --name "$UNHEALTHY_CONTAINER" \
  --publish "127.0.0.1:${UNHEALTHY_PORT}:8000" \
  --volume "$WORK_DIR/config-unhealthy:/config" \
  --volume "$WORK_DIR/library:/library:ro" \
  "$IMAGE" >/dev/null

wait_for_live "$UNHEALTHY_PORT"
docker exec "$UNHEALTHY_CONTAINER" sh -eu -c 'rm -f /config/core/core.sqlite3* && mkdir /config/core/core.sqlite3'
UNHEALTHY_CODE="$(curl --silent --output /dev/null --write-out '%{http_code}' \
  "http://127.0.0.1:${UNHEALTHY_PORT}/api/health/ready")"
test "$UNHEALTHY_CODE" = "503"

echo "=== All container runtime smoke checks passed (${PLATFORM}) ==="
