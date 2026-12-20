import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "container_release_tags.py"
WORKFLOWS = SCRIPT.parents[1] / "workflows"
SPEC = importlib.util.spec_from_file_location("container_release_tags", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
container_release_tags = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(container_release_tags)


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


def test_pr_validation_builds_without_package_write_or_push() -> None:
    workflow = (WORKFLOWS / "container-validation.yml").read_text()

    assert "pull_request:" in workflow
    assert "packages: write" not in workflow
    assert "push: false" in workflow


def test_preview_workflow_only_publishes_preview_channel_tags() -> None:
    workflow = (WORKFLOWS / "container-preview.yml").read_text()

    assert "branches:\n      - develop" in workflow
    assert "ghcr.io/${{ github.repository }}:preview\n" in workflow
    assert "preview-sha-${{ github.sha }}" in workflow
    assert ":latest" not in workflow
    assert "packages: write" in workflow


def test_release_workflow_requires_published_release_reachable_from_main() -> None:
    workflow = (WORKFLOWS / "container-release.yml").read_text()

    assert "release:" in workflow
    assert "- published" in workflow
    assert "git merge-base --is-ancestor" in workflow
    assert "steps.release.outputs.tags" in workflow


def test_compose_uses_same_image_for_preview_and_stable_tags() -> None:
    compose = (SCRIPT.parents[2] / "compose.yaml").read_text()

    assert "comicforge-suite:${COMICFORGE_TAG:-preview}" in compose


def test_all_container_workflows_use_sha256_compatible_checkout() -> None:
    for name in ("container-validation.yml", "container-preview.yml", "container-release.yml"):
        workflow = (WORKFLOWS / name).read_text()
        assert "GIT_DEFAULT_HASH=sha256" in workflow
        assert "ref: ${{ github.ref }}" in workflow
        assert 'git rev-parse HEAD' in workflow


def test_container_build_includes_frontend_and_conversion() -> None:
    dockerfile = (SCRIPT.parents[2] / "Dockerfile").read_text()
    assert "npm ci" in dockerfile
    assert "npm run build" in dockerfile
    assert "libarchive13" in dockerfile
    assert "comicforge-suite[conversion]" in dockerfile
    assert "comicforge.api.container:create_container_app" in dockerfile


def test_container_logging_defaults_follow_published_channel() -> None:
    dockerfile = (SCRIPT.parents[2] / "Dockerfile").read_text()
    preview = (WORKFLOWS / "container-preview.yml").read_text()
    release = (WORKFLOWS / "container-release.yml").read_text()

    assert "ARG COMICFORGE_DEFAULT_LOG_LEVEL=INFO" in dockerfile
    assert "ENV COMICFORGE_LOG_LEVEL=${COMICFORGE_DEFAULT_LOG_LEVEL}" in dockerfile
    assert "COMICFORGE_DEFAULT_LOG_LEVEL=DEBUG" in preview
    assert "COMICFORGE_DEFAULT_LOG_LEVEL=INFO" in release
