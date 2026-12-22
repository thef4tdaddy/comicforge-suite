"""Unit tests for .github/scripts/publish_oci_tags.py post-push verification retries."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "publish_oci_tags.py"
_SPEC = importlib.util.spec_from_file_location("publish_oci_tags", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def test_post_push_inspect_retries_transient_not_found(tmp_path: Path) -> None:
    """Brief GHCR propagation lag (None right after push) is retried until digest appears."""
    responses = iter([None, None, None, DIGEST_A, DIGEST_A])
    sleeps: list[float] = []
    copied: list[str] = []

    actions = _MOD.publish_tags(
        oci_dir=tmp_path,
        expected_digest=DIGEST_A,
        immutable_tags=["ghcr.io/example/app:preview-sha-123"],
        mutable_tags=["ghcr.io/example/app:preview"],
        authfile=tmp_path / "config.json",
        inspect_digest=lambda _tag: next(responses),
        copy_oci=lambda _oci, tag, _auth: copied.append(tag),
        verify_attempts=4,
        verify_initial_delay=1.0,
        sleep=sleeps.append,
    )

    assert actions == [
        "pushed:ghcr.io/example/app:preview-sha-123",
        "pushed:ghcr.io/example/app:preview",
    ]
    assert copied == [
        "ghcr.io/example/app:preview-sha-123",
        "ghcr.io/example/app:preview",
    ]
    assert sleeps == [1.0, 2.0]


def test_post_push_inspect_fails_closed_immediately_on_mismatched_digest(tmp_path: Path) -> None:
    """An actual digest mismatch fails closed immediately without retrying."""
    responses = iter([None, DIGEST_B])
    sleeps: list[float] = []

    with pytest.raises(RuntimeError, match="Published digest mismatch"):
        _MOD.publish_tags(
            oci_dir=tmp_path,
            expected_digest=DIGEST_A,
            immutable_tags=["ghcr.io/example/app:preview-sha-123"],
            mutable_tags=["ghcr.io/example/app:preview"],
            authfile=tmp_path / "config.json",
            inspect_digest=lambda _tag: next(responses),
            copy_oci=lambda _oci, _tag, _auth: None,
            verify_attempts=5,
            verify_initial_delay=1.0,
            sleep=sleeps.append,
        )

    assert sleeps == []
