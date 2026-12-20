import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
SCRIPTS = REPO_ROOT / ".github" / "scripts"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _load_script(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


container_release_tags = _load_script("container_release_tags")
oci_digest = _load_script("oci_digest")


def _write_oci_layout(
    layout_dir: Path,
    manifests: list[dict],
    *,
    tamper_digest: bool = False,
) -> str:
    layout_dir.mkdir(parents=True, exist_ok=True)
    blobs_dir = layout_dir / "blobs" / "sha256"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    (layout_dir / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8"
    )
    index_blob = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": manifests,
        }
    ).encode("utf-8")
    digest_hex = hashlib.sha256(index_blob).hexdigest()
    (blobs_dir / digest_hex).write_bytes(index_blob)
    if tamper_digest:
        (blobs_dir / digest_hex).write_bytes(index_blob + b" ")
    digest = f"sha256:{digest_hex}"
    (layout_dir / "index.json").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.index.v1+json",
                        "digest": digest,
                        "size": len(index_blob),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return digest


def test_stable_release_tags_include_latest_and_immutable_tags() -> None:
    tags, immutable = container_release_tags.release_tags(
        "v1.2.3", "a" * 40, prerelease=False
    )

    assert tags == ["1.2.3", f"sha-{'a' * 40}", "latest"]
    assert immutable == ["1.2.3", f"sha-{'a' * 40}"]


def test_prerelease_does_not_advance_latest() -> None:
    tags, immutable = container_release_tags.release_tags(
        "v1.2.3-rc.1", "b" * 40, prerelease=True
    )

    assert tags == ["1.2.3-rc.1", f"sha-{'b' * 40}"]
    assert immutable == tags


@pytest.mark.parametrize(
    ("tag", "commit", "prerelease"),
    [
        ("nightly", "c" * 40, False),
        ("v1.2", "c" * 40, False),
        ("v1.2.3-rc.1", "c" * 40, False),
        ("v1.2.3-01", "c" * 40, True),
        ("v1.2.3+build.1", "c" * 40, False),
        ("v1.2.3", "c" * 40, True),
        ("v1.2.3", "short", False),
    ],
)
def test_invalid_release_metadata_is_rejected(
    tag: str, commit: str, prerelease: bool
) -> None:
    with pytest.raises(ValueError):
        container_release_tags.release_tags(tag, commit, prerelease)


def test_oci_digest_verifies_multiarch_layout_and_ignores_attestations(
    tmp_path: Path,
) -> None:
    expected_digest = _write_oci_layout(
        tmp_path / "oci",
        [
            {"platform": {"os": "linux", "architecture": "amd64"}},
            {"platform": {"os": "linux", "architecture": "arm64"}},
            {"platform": {"os": "unknown", "architecture": "unknown"}},
        ],
    )

    digest, platforms = oci_digest.inspect_oci_layout(tmp_path / "oci")

    assert digest == expected_digest
    assert platforms == ["linux/amd64", "linux/arm64"]


def test_oci_digest_rejects_missing_platform(tmp_path: Path) -> None:
    _write_oci_layout(
        tmp_path / "oci",
        [{"platform": {"os": "linux", "architecture": "amd64"}}],
    )

    with pytest.raises(ValueError, match="linux/arm64"):
        oci_digest.inspect_oci_layout(tmp_path / "oci")


def test_oci_digest_rejects_tampered_index_blob(tmp_path: Path) -> None:
    _write_oci_layout(
        tmp_path / "oci",
        [
            {"platform": {"os": "linux", "architecture": "amd64"}},
            {"platform": {"os": "linux", "architecture": "arm64"}},
        ],
        tamper_digest=True,
    )

    with pytest.raises(ValueError, match="digest mismatch"):
        oci_digest.inspect_oci_layout(tmp_path / "oci")


def test_pr_validation_builds_without_package_write_or_push() -> None:
    workflow = (WORKFLOWS / "container-validation.yml").read_text(encoding="utf-8")

    assert "pull_request:" in workflow
    assert "packages: write" not in workflow
    assert "push: false" in workflow
    assert "outputs: type=oci,dest=/tmp/comicforge-oci.tar" in workflow
    assert ".github/scripts/verify_container_image.sh" in workflow
    assert "aquasecurity/trivy-action@" in workflow


def test_preview_workflow_only_publishes_preview_channel_tags() -> None:
    workflow = (WORKFLOWS / "container-preview.yml").read_text(encoding="utf-8")

    assert "branches:\n      - develop" in workflow
    assert "uses: ./.github/workflows/backend.yml" in workflow
    assert "uses: ./.github/workflows/frontend.yml" in workflow
    assert "ghcr.io/${{ github.repository }}:preview\n" in workflow
    assert "preview-sha-${{ github.sha }}" in workflow
    assert ":latest" not in workflow
    assert "packages: write" in workflow
    assert "--preserve-digests" in workflow
    assert "push: true" not in workflow


def test_release_workflow_requires_published_release_reachable_from_main() -> None:
    workflow = (WORKFLOWS / "container-release.yml").read_text(encoding="utf-8")

    assert "release:" in workflow
    assert "- published" in workflow
    assert "uses: ./.github/workflows/backend.yml" in workflow
    assert "uses: ./.github/workflows/frontend.yml" in workflow
    assert "git merge-base --is-ancestor" in workflow
    assert "steps.release.outputs.tags" in workflow
    assert "--preserve-digests" in workflow
    assert "push: true" not in workflow


def test_backend_and_frontend_workflows_support_reusable_gate_calls() -> None:
    for name in ("backend.yml", "frontend.yml"):
        workflow = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "workflow_call:" in workflow


def test_compose_uses_same_image_for_preview_and_stable_tags() -> None:
    compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")

    assert "comicforge-suite:${COMICFORGE_TAG:-preview}" in compose


def test_all_container_workflows_use_sha256_compatible_checkout_and_gate_checks() -> (
    None
):
    for name in (
        "container-validation.yml",
        "container-preview.yml",
        "container-release.yml",
    ):
        workflow = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "GIT_DEFAULT_HASH=sha256" in workflow
        assert "ref: ${{ github.ref }}" in workflow
        assert "git rev-parse HEAD" in workflow
        assert "oci_digest.py" in workflow
        assert "verify_container_image.sh" in workflow
        assert "aquasecurity/trivy-action@" in workflow
        assert 'exit-code: "1"' in workflow


def test_container_build_includes_frontend_and_conversion() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "npm ci" in dockerfile
    assert "npm run build" in dockerfile
    assert "libarchive13" in dockerfile
    assert "comicforge-suite[conversion]" in dockerfile
    assert "comicforge.api.container:create_container_app" in dockerfile
    assert "AS frontend-build" in dockerfile
    assert "AS build" in dockerfile
    assert "AS runtime" in dockerfile


def test_dockerignore_excludes_dev_tests_vcs_and_secrets() -> None:
    dockerignore = (
        (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    )
    for required_pattern in (
        ".git",
        ".github",
        ".env",
        "**/.venv",
        "**/.pytest_cache",
        "**/.ruff_cache",
        "**/coverage.xml",
        "tests",
        "backend/tests",
        "frontend/node_modules",
        "frontend/src/**/*.test.*",
    ):
        assert required_pattern in dockerignore


def test_smoke_script_verifies_exclusions_health_auth_and_uid_compatibility() -> None:
    script = (SCRIPTS / "verify_container_image.sh").read_text(encoding="utf-8")
    for expected in (
        "pytest",
        "ruff",
        "node",
        "npm",
        "/api/health/live",
        "/api/health/ready",
        "/api/settings",
        "/api/settings/export",
        "/config/core/admin-token",
        "--user",
    ):
        assert expected in script
