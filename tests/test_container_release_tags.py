import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
SCRIPTS = REPO_ROOT / ".github" / "scripts"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
VALIDATE_ACTION = (
    REPO_ROOT / ".github" / "actions" / "validate-container" / "action.yml"
)


def _load_script(name: str):
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


container_release_tags = _load_script("container_release_tags")
oci_digest = _load_script("oci_digest")
publish_oci_tags = _load_script("publish_oci_tags")


def _write_blob(blobs_dir: Path, payload: bytes) -> dict:
    digest_hex = hashlib.sha256(payload).hexdigest()
    (blobs_dir / digest_hex).write_bytes(payload)
    return {"digest": f"sha256:{digest_hex}", "size": len(payload)}


def _write_full_oci_layout(
    layout_dir: Path,
    platforms: list[tuple[str, str]],
    *,
    include_attestation: bool = True,
    tamper_target: str | None = None,
) -> tuple[str, dict[str, dict[str, str]]]:
    layout_dir.mkdir(parents=True, exist_ok=True)
    blobs_dir = layout_dir / "blobs" / "sha256"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    (layout_dir / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8"
    )

    index_manifests: list[dict] = []
    expected_platforms: dict[str, dict[str, str]] = {}

    for os_name, arch in platforms:
        layer_desc = _write_blob(blobs_dir, f"layer-{os_name}-{arch}".encode())
        config_desc = _write_blob(
            blobs_dir, json.dumps({"os": os_name, "architecture": arch}).encode()
        )
        manifest_bytes = json.dumps(
            {
                "schemaVersion": 2,
                "config": config_desc,
                "layers": [layer_desc],
            }
        ).encode()
        manifest_desc = _write_blob(blobs_dir, manifest_bytes)
        manifest_desc["platform"] = {"os": os_name, "architecture": arch}
        index_manifests.append(manifest_desc)
        expected_platforms[f"{os_name}/{arch}"] = {
            "manifest_digest": manifest_desc["digest"],
            "config_digest": config_desc["digest"],
        }

        if tamper_target == "layer" and arch == "arm64":
            (blobs_dir / layer_desc["digest"].removeprefix("sha256:")).write_bytes(
                b"corrupt"
            )
        elif tamper_target == "config" and arch == "amd64":
            (blobs_dir / config_desc["digest"].removeprefix("sha256:")).unlink()
        elif tamper_target == "manifest" and arch == "arm64":
            (blobs_dir / manifest_desc["digest"].removeprefix("sha256:")).write_bytes(
                b"{}"
            )

    if include_attestation:
        index_manifests.append(
            {
                "digest": "sha256:" + "0" * 64,
                "size": 0,
                "platform": {"os": "unknown", "architecture": "unknown"},
            }
        )

    index_bytes = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": index_manifests,
        }
    ).encode()
    index_desc = _write_blob(blobs_dir, index_bytes)
    if tamper_target == "index":
        (blobs_dir / index_desc["digest"].removeprefix("sha256:")).write_bytes(
            index_bytes + b" "
        )

    (layout_dir / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [index_desc]}),
        encoding="utf-8",
    )
    return index_desc["digest"], expected_platforms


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


def test_oci_digest_verifies_all_blobs_and_returns_platform_digests(
    tmp_path: Path,
) -> None:
    expected_digest, expected_platforms = _write_full_oci_layout(
        tmp_path / "oci", [("linux", "amd64"), ("linux", "arm64")]
    )

    digest, platforms = oci_digest.inspect_oci_layout(tmp_path / "oci")

    assert digest == expected_digest
    assert platforms == expected_platforms


@pytest.mark.parametrize(
    ("platforms", "tamper_target", "error_match"),
    [
        ([("linux", "amd64")], None, "linux/arm64"),
        (
            [("linux", "amd64"), ("linux", "amd64"), ("linux", "arm64")],
            None,
            "Duplicate platform",
        ),
        ([("linux", "amd64"), ("linux", "arm64")], "index", "size mismatch"),
        ([("linux", "amd64"), ("linux", "arm64")], "manifest", "size mismatch"),
        (
            [("linux", "amd64"), ("linux", "arm64")],
            "config",
            "Missing linux/amd64 config blob",
        ),
        ([("linux", "amd64"), ("linux", "arm64")], "layer", "size mismatch"),
    ],
)
def test_oci_digest_rejects_missing_duplicate_or_corrupt_descriptors(
    tmp_path: Path,
    platforms: list[tuple[str, str]],
    tamper_target: str | None,
    error_match: str,
) -> None:
    _write_full_oci_layout(tmp_path / "oci", platforms, tamper_target=tamper_target)

    with pytest.raises(ValueError, match=error_match):
        oci_digest.inspect_oci_layout(tmp_path / "oci")


def test_publish_tags_pushes_immutable_before_mutable_and_recovers_matching_rerun(
    tmp_path: Path,
) -> None:
    expected = "sha256:" + "a" * 64
    registry: dict[str, str] = {"ghcr.io/o/r:1.0.0": expected}
    push_order: list[str] = []

    def fake_inspect(tag: str) -> str | None:
        return registry.get(tag)

    def fake_copy(_oci: Path, tag: str, _auth: Path) -> None:
        push_order.append(tag)
        registry[tag] = expected

    actions = publish_oci_tags.publish_tags(
        oci_dir=tmp_path,
        expected_digest=expected,
        immutable_tags=["ghcr.io/o/r:1.0.0", "ghcr.io/o/r:sha-123"],
        mutable_tags=["ghcr.io/o/r:latest"],
        authfile=tmp_path / "config.json",
        inspect_digest=fake_inspect,
        copy_oci=fake_copy,
    )

    assert actions == [
        "reused:ghcr.io/o/r:1.0.0",
        "pushed:ghcr.io/o/r:sha-123",
        "pushed:ghcr.io/o/r:latest",
    ]
    assert push_order == ["ghcr.io/o/r:sha-123", "ghcr.io/o/r:latest"]


def test_publish_tags_refuses_conflicting_immutable_digest_without_moving_mutable(
    tmp_path: Path,
) -> None:
    expected = "sha256:" + "a" * 64
    registry = {"ghcr.io/o/r:1.0.0": "sha256:" + "b" * 64}
    pushed: list[str] = []

    with pytest.raises(RuntimeError, match="Refusing to overwrite immutable tag"):
        publish_oci_tags.publish_tags(
            oci_dir=tmp_path,
            expected_digest=expected,
            immutable_tags=["ghcr.io/o/r:1.0.0"],
            mutable_tags=["ghcr.io/o/r:latest"],
            authfile=tmp_path / "config.json",
            inspect_digest=lambda t: registry.get(t),
            copy_oci=lambda _o, t, _a: pushed.append(t),
        )

    assert pushed == []


def test_publish_tags_fails_closed_on_post_push_digest_mismatch(tmp_path: Path) -> None:
    expected = "sha256:" + "a" * 64
    registry: dict[str, str] = {}
    pushed: list[str] = []

    def bad_copy(_o: Path, tag: str, _a: Path) -> None:
        pushed.append(tag)
        registry[tag] = "sha256:" + "f" * 64

    with pytest.raises(RuntimeError, match="Published digest mismatch"):
        publish_oci_tags.publish_tags(
            oci_dir=tmp_path,
            expected_digest=expected,
            immutable_tags=["ghcr.io/o/r:preview-sha-123"],
            mutable_tags=["ghcr.io/o/r:preview"],
            authfile=tmp_path / "config.json",
            inspect_digest=lambda t: registry.get(t),
            copy_oci=bad_copy,
        )

    assert pushed == ["ghcr.io/o/r:preview-sha-123"]


def test_shared_validate_action_scans_and_smokes_both_architectures_without_push() -> (
    None
):
    action = VALIDATE_ACTION.read_text(encoding="utf-8")

    assert "push: false" in action
    assert "outputs: type=oci,dest=/tmp/comicforge-oci.tar" in action
    assert "oci_digest.py" in action
    assert "--single-platform /tmp/comicforge-oci-amd64" in action
    assert "--single-platform /tmp/comicforge-oci-arm64" in action
    assert (
        "scan_oci_images.sh /tmp/comicforge-oci-amd64 /tmp/comicforge-oci-arm64"
        in action
    )
    assert "verify_container_image.sh comicforge:smoke-amd64 linux/amd64" in action
    assert "verify_container_image.sh comicforge:smoke-arm64 linux/arm64" in action


def test_pr_validation_builds_without_package_write_or_push() -> None:
    workflow = (WORKFLOWS / "container-validation.yml").read_text(encoding="utf-8")

    assert "pull_request:" in workflow
    assert "packages: write" not in workflow
    assert "uses: ./.github/actions/validate-container" in workflow


def test_preview_workflow_gates_checks_and_publishes_immutable_before_preview() -> None:
    workflow = (WORKFLOWS / "container-preview.yml").read_text(encoding="utf-8")

    assert "branches:\n      - develop" in workflow
    assert "uses: ./.github/workflows/backend.yml" in workflow
    assert "uses: ./.github/workflows/frontend.yml" in workflow
    assert "uses: ./.github/actions/validate-container" in workflow
    assert "publish_oci_tags.py" in workflow
    assert "preview-sha-${{ github.sha }}" in workflow
    assert ":latest" not in workflow
    assert "packages: write" in workflow


def test_release_workflow_serializes_stable_channel_and_gates_checks() -> None:
    workflow = (WORKFLOWS / "container-release.yml").read_text(encoding="utf-8")

    assert "release:" in workflow
    assert "- published" in workflow
    assert "group: container-release\n" in workflow
    assert "uses: ./.github/workflows/backend.yml" in workflow
    assert "uses: ./.github/workflows/frontend.yml" in workflow
    assert "uses: ./.github/actions/validate-container" in workflow
    assert "git merge-base --is-ancestor" in workflow
    assert "publish_oci_tags.py" in workflow


def test_backend_and_frontend_workflows_use_distinct_concurrency_and_verify_commit() -> (
    None
):
    backend = (WORKFLOWS / "backend.yml").read_text(encoding="utf-8")
    frontend = (WORKFLOWS / "frontend.yml").read_text(encoding="utf-8")

    assert "workflow_call:" in backend
    assert "workflow_call:" in frontend
    assert "group: ${{ github.workflow }}-backend-ci-" in backend
    assert "group: ${{ github.workflow }}-frontend-ci-" in frontend
    assert "git rev-parse HEAD" in backend
    assert "git rev-parse HEAD" in frontend


def test_compose_uses_same_image_for_preview_and_stable_tags() -> None:
    compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")

    assert "comicforge-suite:${COMICFORGE_TAG:-preview}" in compose


def test_all_container_workflows_use_sha256_compatible_checkout() -> None:
    for name in (
        "container-validation.yml",
        "container-preview.yml",
        "container-release.yml",
    ):
        workflow = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "GIT_DEFAULT_HASH=sha256" in workflow
        assert "ref: ${{ github.ref }}" in workflow
        assert "git rev-parse HEAD" in workflow


def test_container_build_uses_bind_mount_wheels_and_includes_frontend_and_conversion() -> (
    None
):
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "npm ci" in dockerfile
    assert "npm run build" in dockerfile
    assert "libarchive13" in dockerfile
    assert "comicforge-suite[conversion,optimize]" in dockerfile
    assert ".[conversion,optimize]" in dockerfile
    assert "comicforge.api.container:create_container_app" in dockerfile
    assert (
        "RUN --mount=type=bind,from=build,source=/wheels,target=/wheels" in dockerfile
    )
    assert "COPY --from=build /wheels /wheels" not in dockerfile


def test_dockerignore_excludes_dev_tests_vcs_and_recursive_secrets() -> None:
    dockerignore = (
        (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    )
    for required_pattern in (
        ".git",
        ".github",
        ".env",
        "**/.env",
        "**/.env.*",
        "**/*.pem",
        "**/*.key",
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


def test_scan_and_smoke_scripts_pin_trivy_and_check_503_readiness() -> None:
    scan_script = (SCRIPTS / "scan_oci_images.sh").read_text(encoding="utf-8")
    assert "sha256sum --check" in scan_script
    assert "--ignore-unfixed" in scan_script
    assert "--exit-code 1" in scan_script
    assert "--version" in scan_script

    smoke_script = (SCRIPTS / "verify_container_image.sh").read_text(encoding="utf-8")
    for expected in (
        "pytest",
        "ruff",
        "node",
        "npm",
        "libarchive",
        "plan_conversion",
        "optimize_archive",
        'PIL.features.check(\\"webp\\")',
        "/api/health/live",
        "/api/health/ready",
        "/api/settings",
        "/api/settings/export",
        "/config/core/admin-token",
        "--user",
        'test "$UNHEALTHY_CODE" = "503"',
    ):
        assert expected in smoke_script


def test_verify_single_platform_layout_checks_config_digest_and_blobs(
    tmp_path: Path,
) -> None:
    layout = tmp_path / "oci-amd64"
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    (layout / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8"
    )
    layer_desc = _write_blob(blobs, b"amd64-layer")
    config_desc = _write_blob(
        blobs, json.dumps({"os": "linux", "architecture": "amd64"}).encode()
    )
    manifest_bytes = json.dumps(
        {"schemaVersion": 2, "config": config_desc, "layers": [layer_desc]}
    ).encode()
    manifest_desc = _write_blob(blobs, manifest_bytes)
    (layout / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [manifest_desc]}),
        encoding="utf-8",
    )

    m_digest, c_digest = oci_digest.verify_single_platform_layout(
        layout, expected_config_digest=config_desc["digest"]
    )
    assert m_digest == manifest_desc["digest"]
    assert c_digest == config_desc["digest"]

    with pytest.raises(ValueError, match="config digest mismatch"):
        oci_digest.verify_single_platform_layout(
            layout, expected_config_digest="sha256:" + "9" * 64
        )


@pytest.mark.parametrize(
    ("stderr",),
    [
        ("ERROR: ghcr.io/o/r:1.0.0: not found",),
        ("manifest unknown: manifest unknown",),
        ("HTTP 404 Not Found",),
    ],
)
def test_parse_inspect_result_returns_none_only_on_confirmed_absence(
    stderr: str,
) -> None:
    assert (
        publish_oci_tags.parse_inspect_result("ghcr.io/o/r:1.0.0", 1, "", stderr)
        is None
    )


def test_parse_inspect_result_validates_digest_and_fails_closed_on_errors(
    tmp_path: Path,
) -> None:
    valid = "sha256:" + "a" * 64
    assert (
        publish_oci_tags.parse_inspect_result("ghcr.io/o/r:1.0.0", 0, valid + "\n", "")
        == valid
    )

    # Empty or malformed stdout on exit 0 must fail closed.
    with pytest.raises(RuntimeError, match="invalid digest"):
        publish_oci_tags.parse_inspect_result("ghcr.io/o/r:1.0.0", 0, "", "")

    # Auth, network, rate-limit, or unexpected errors must fail closed (never return None).
    for err_stderr in (
        "ERROR: unauthorized: authentication required",
        "ERROR: dial tcp: i/o timeout",
        "ERROR: 429 Too Many Requests",
        "ERROR: internal server error",
        "",
    ):
        with pytest.raises(RuntimeError, match="refusing to assume absent"):
            publish_oci_tags.parse_inspect_result(
                "ghcr.io/o/r:1.0.0", 1, "", err_stderr
            )

    # Confirm publish_tags aborts without touching mutable tags when inspect fails.
    pushed: list[str] = []

    def failing_inspect(tag: str) -> str | None:
        return publish_oci_tags.parse_inspect_result(
            tag, 1, "", "ERROR: unauthorized: authentication required"
        )

    with pytest.raises(RuntimeError, match="refusing to assume absent"):
        publish_oci_tags.publish_tags(
            oci_dir=tmp_path,
            expected_digest=valid,
            immutable_tags=["ghcr.io/o/r:1.0.0"],
            mutable_tags=["ghcr.io/o/r:latest"],
            authfile=tmp_path / "config.json",
            inspect_digest=failing_inspect,
            copy_oci=lambda _o, t, _a: pushed.append(t),
        )
    assert pushed == []


def test_container_logging_defaults_follow_published_channel() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    preview = (WORKFLOWS / "container-preview.yml").read_text(encoding="utf-8")
    release = (WORKFLOWS / "container-release.yml").read_text(encoding="utf-8")

    assert "ARG COMICFORGE_DEFAULT_LOG_LEVEL=INFO" in dockerfile
    assert "ENV COMICFORGE_LOG_LEVEL=${COMICFORGE_DEFAULT_LOG_LEVEL}" in dockerfile
    assert "COMICFORGE_DEFAULT_LOG_LEVEL=DEBUG" in preview
    assert "COMICFORGE_DEFAULT_LOG_LEVEL=INFO" in release
