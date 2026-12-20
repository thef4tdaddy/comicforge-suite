"""Inspect a BuildKit OCI layout directory and verify multi-arch descriptors, blobs, and digests."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

DIGEST_PATTERN = re.compile(r"^sha256:([0-9a-f]{64})$")
DEFAULT_PLATFORMS = {("linux", "amd64"), ("linux", "arm64")}


def _verify_blob(layout_dir: Path, descriptor: dict[str, Any], label: str) -> bytes:
    digest = descriptor.get("digest", "")
    match = DIGEST_PATTERN.fullmatch(digest)
    if not match:
        raise ValueError(f"Invalid {label} digest: {digest!r}")
    blob_path = layout_dir / "blobs" / "sha256" / match.group(1)
    if not blob_path.is_file():
        raise ValueError(f"Missing {label} blob: {blob_path}")
    blob_bytes = blob_path.read_bytes()
    expected_size = descriptor.get("size")
    if expected_size is not None and (
        type(expected_size) is not int or expected_size != len(blob_bytes)
    ):
        raise ValueError(
            f"{label} size mismatch for {digest}: expected {expected_size}, got {len(blob_bytes)}"
        )
    actual_digest = f"sha256:{hashlib.sha256(blob_bytes).hexdigest()}"
    if actual_digest != digest:
        raise ValueError(
            f"{label} digest mismatch: expected {digest}, got {actual_digest}"
        )
    return blob_bytes


def inspect_oci_layout(
    layout_dir: Path,
    required_platforms: set[tuple[str, str]] | None = None,
) -> tuple[str, dict[str, dict[str, str]]]:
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
    index_bytes = _verify_blob(layout_dir, entry, "OCI index")
    index_digest = entry["digest"]
    index_doc = json.loads(index_bytes.decode("utf-8"))

    platform_manifests: dict[str, dict[str, str]] = {}
    for descriptor in index_doc.get("manifests", []):
        if not isinstance(descriptor, dict):
            raise TypeError("Invalid manifest descriptor in OCI index")
        platform = descriptor.get("platform") or {}
        os_name = platform.get("os")
        arch = platform.get("architecture")
        if not os_name or not arch or os_name == "unknown" or arch == "unknown":
            continue
        plat_key = f"{os_name}/{arch}"
        if plat_key in platform_manifests:
            raise ValueError(f"Duplicate platform manifest in OCI index: {plat_key}")

        manifest_bytes = _verify_blob(layout_dir, descriptor, f"{plat_key} manifest")
        manifest_doc = json.loads(manifest_bytes.decode("utf-8"))

        config_desc = manifest_doc.get("config")
        if not isinstance(config_desc, dict):
            raise TypeError(f"Missing config descriptor in {plat_key} manifest")
        _verify_blob(layout_dir, config_desc, f"{plat_key} config")

        layers = manifest_doc.get("layers")
        if not isinstance(layers, list) or not layers:
            raise ValueError(f"Missing layers in {plat_key} manifest")
        for idx, layer_desc in enumerate(layers):
            if not isinstance(layer_desc, dict):
                raise TypeError(
                    f"Invalid layer descriptor #{idx} in {plat_key} manifest"
                )
            _verify_blob(layout_dir, layer_desc, f"{plat_key} layer[{idx}]")

        platform_manifests[plat_key] = {
            "manifest_digest": descriptor["digest"],
            "config_digest": config_desc["digest"],
        }

    found_pairs = {tuple(key.split("/", 1)) for key in platform_manifests}
    missing = sorted(f"{os_name}/{arch}" for os_name, arch in (expected - found_pairs))
    if missing:
        raise ValueError(
            f"Missing required platforms in OCI layout: {', '.join(missing)}"
        )

    return index_digest, platform_manifests


def verify_single_platform_layout(
    layout_dir: Path,
    *,
    expected_config_digest: str,
) -> tuple[str, str]:
    """Verify a single-platform OCI layout directory and confirm its config digest matches."""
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
    if not isinstance(manifests, list) or len(manifests) != 1:
        raise ValueError(f"Expected exactly 1 manifest in {layout_dir}/index.json")

    entry = manifests[0]
    manifest_bytes = _verify_blob(layout_dir, entry, "platform manifest")
    manifest_doc = json.loads(manifest_bytes.decode("utf-8"))

    config_desc = manifest_doc.get("config")
    if not isinstance(config_desc, dict):
        raise TypeError(f"Missing config descriptor in {layout_dir}")
    _verify_blob(layout_dir, config_desc, "platform config")
    if config_desc["digest"] != expected_config_digest:
        raise ValueError(
            f"Platform config digest mismatch in {layout_dir}: "
            f"got {config_desc['digest']}, expected {expected_config_digest}"
        )

    layers = manifest_doc.get("layers")
    if not isinstance(layers, list) or not layers:
        raise ValueError(f"Missing layers in {layout_dir}")
    for idx, layer_desc in enumerate(layers):
        if not isinstance(layer_desc, dict):
            raise TypeError(f"Invalid layer descriptor #{idx} in {layout_dir}")
        _verify_blob(layout_dir, layer_desc, f"platform layer[{idx}]")

    return entry["digest"], config_desc["digest"]


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == "--single-platform":
        layout_dir = Path(sys.argv[2])
        expected_config = sys.argv[3]
        try:
            manifest_digest, config_digest = verify_single_platform_layout(
                layout_dir, expected_config_digest=expected_config
            )
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise SystemExit(str(error)) from error
        print(
            f"Verified single-platform OCI layout {layout_dir}: "
            f"manifest={manifest_digest} config={config_digest}"
        )
        return

    if len(sys.argv) not in (2, 3):
        raise SystemExit(
            "usage: oci_digest.py LAYOUT_DIR [GITHUB_OUTPUT] | "
            "oci_digest.py --single-platform LAYOUT_DIR EXPECTED_CONFIG_DIGEST"
        )

    layout_dir = Path(sys.argv[1])
    output_path = Path(sys.argv[2]) if len(sys.argv) == 3 else None

    try:
        digest, platform_manifests = inspect_oci_layout(layout_dir)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise SystemExit(str(error)) from error

    platforms = sorted(platform_manifests)
    print(f"Verified OCI image index digest: {digest}")
    print(f"Verified platforms: {', '.join(platforms)}")
    for plat in platforms:
        info = platform_manifests[plat]
        print(
            f"  {plat}: manifest={info['manifest_digest']} config={info['config_digest']}"
        )

    if output_path is not None:
        with output_path.open("a", encoding="utf-8") as output:
            output.write(f"digest={digest}\n")
            output.write(f"platforms={','.join(platforms)}\n")
            if "linux/amd64" in platform_manifests:
                output.write(
                    f"amd64_manifest_digest={platform_manifests['linux/amd64']['manifest_digest']}\n"
                )
                output.write(
                    f"amd64_config_digest={platform_manifests['linux/amd64']['config_digest']}\n"
                )
            if "linux/arm64" in platform_manifests:
                output.write(
                    f"arm64_manifest_digest={platform_manifests['linux/arm64']['manifest_digest']}\n"
                )
                output.write(
                    f"arm64_config_digest={platform_manifests['linux/arm64']['config_digest']}\n"
                )


if __name__ == "__main__":
    main()
