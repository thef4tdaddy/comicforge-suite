#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "usage: $0 OCI_ARCHIVE_PATH [OCI_ARCHIVE_PATH ...]" >&2
  exit 1
fi

TRIVY_VERSION="0.77.0"
TRIVY_TARBALL="trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz"
TRIVY_SHA256="c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6"
TRIVY_URL="https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/${TRIVY_TARBALL}"

WORK_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$WORK_DIR" || true
}
trap cleanup EXIT

echo "=== Downloading and verifying pinned Trivy v${TRIVY_VERSION} ==="
curl --fail --silent --show-error --location "$TRIVY_URL" --output "$WORK_DIR/$TRIVY_TARBALL"
echo "${TRIVY_SHA256}  ${WORK_DIR}/${TRIVY_TARBALL}" | sha256sum --check -
tar -xzf "$WORK_DIR/$TRIVY_TARBALL" -C "$WORK_DIR" trivy
TRIVY_BIN="$WORK_DIR/trivy"
chmod +x "$TRIVY_BIN"

echo "=== Confirming Trivy binary execution ==="
"$TRIVY_BIN" --version

for archive in "$@"; do
  test -s "$archive"
  echo "=== [Informational] Scanning all HIGH/CRITICAL findings (including unfixed): ${archive} ==="
  "$TRIVY_BIN" image \
    --input "$archive" \
    --format table \
    --vuln-type os,library \
    --severity CRITICAL,HIGH \
    --exit-code 0

  echo "=== [Fail-closed gate] Scanning fixable HIGH/CRITICAL findings: ${archive} ==="
  "$TRIVY_BIN" image \
    --input "$archive" \
    --format table \
    --vuln-type os,library \
    --severity CRITICAL,HIGH \
    --ignore-unfixed \
    --exit-code 1
done

echo "=== All OCI platform image vulnerability scans passed ==="
