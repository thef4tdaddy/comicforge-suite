"""Inspect a BuildKit OCI layout directory and verify multi-arch platforms and digest."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

DIGEST_PATTERN = re.compile(r"^sha256:([0-9a-f]{64})$")
DEFAULT_PLATFORMS = {("linux", "amd64"), ("linux", "arm64")}


def inspect_oci_layout(
    layout_dir: Path,
    required_platforms: set[tuple[str, str]] | None = None,
) -> tuple[str, list[str]]:
    expected = DEFAULT_PLATFORMS if required_platforms is None else required_platforms

    oci_layout_path = layout_dir / "oci-layout"
    if not oci_layout_path.is_file():
        raise ValueError(f"Missing oci-layout file in {layout_dir}")
    oci_layout = json.loads(oci_layout_path.read_text(encoding="utf-8"))
    if oci_layout.get("imageLayoutVersion") != "1.0.0":
        raise ValueError(
            f"Unsupported OCI layout version: {oci_layout.get('imageLayoutVersion')}"
        )

    index_path = layout_dir / "index.json"
    if not index_path.is_file():
        raise ValueError(f"Missing index.json in {layout_dir}")
    root_index = json.loads(index_path.read_text(encoding="utf-8"))
    manifests = root_index.get("manifests")
    if not isinstance(manifests, list) or not manifests:
        raise ValueError("OCI index.json contains no manifests")

    entry = manifests[0]
    digest = entry.get("digest", "")
    match = DIGEST_PATTERN.fullmatch(digest)
    if not match:
        raise ValueError(f"Invalid OCI manifest digest: {digest!r}")

    hex_digest = match.group(1)
    blob_path = layout_dir / "blobs" / "sha256" / hex_digest
    if not blob_path.is_file():
        raise ValueError(f"Missing OCI index blob: {blob_path}")

    blob_bytes = blob_path.read_bytes()
    actual_digest = f"sha256:{hashlib.sha256(blob_bytes).hexdigest()}"
    if actual_digest != digest:
        raise ValueError(
            f"OCI index blob digest mismatch: expected {digest}, got {actual_digest}"
        )

    index_doc = json.loads(blob_bytes.decode("utf-8"))
    found_platforms: set[tuple[str, str]] = set()
    for manifest in index_doc.get("manifests", []):
        platform = manifest.get("platform") or {}
        os_name = platform.get("os")
        arch = platform.get("architecture")
        if os_name and arch and os_name != "unknown" and arch != "unknown":
            found_platforms.add((os_name, arch))

    missing = sorted(
        f"{os_name}/{arch}" for os_name, arch in (expected - found_platforms)
    )
    if missing:
        raise ValueError(
            f"Missing required platforms in OCI layout: {', '.join(missing)}"
        )

    return digest, sorted(f"{os_name}/{arch}" for os_name, arch in found_platforms)


def main() -> None:
    if len(sys.argv) not in (2, 3):
        raise SystemExit("usage: oci_digest.py LAYOUT_DIR [GITHUB_OUTPUT]")

    layout_dir = Path(sys.argv[1])
    output_path = Path(sys.argv[2]) if len(sys.argv) == 3 else None

    try:
        digest, platforms = inspect_oci_layout(layout_dir)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise SystemExit(str(error)) from error

    print(f"Verified OCI image index digest: {digest}")
    print(f"Verified platforms: {', '.join(platforms)}")

    if output_path is not None:
        with output_path.open("a", encoding="utf-8") as output:
            output.write(f"digest={digest}\n")
            output.write(f"platforms={','.join(platforms)}\n")


if __name__ == "__main__":
    main()
