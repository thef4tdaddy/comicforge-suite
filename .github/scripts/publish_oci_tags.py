"""Publish an already-validated multi-arch OCI layout to GHCR with digest guarantees.

Ordering and safety rules:
1. All immutable tags (commit/version) are published and verified BEFORE any mutable
   channel tag (preview/latest) is moved.
2. If an immutable tag already exists with the EXACT same expected_digest, treat it as
   an idempotent rerun recovery (skip re-push and continue).
3. If an immutable tag already exists with a DIFFERENT digest, fail closed immediately
   without moving any mutable channel tags.
4. Every pushed tag is re-inspected in the registry to verify its manifest digest matches
   expected_digest byte-for-byte.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
NOT_FOUND_MARKERS = (
    "manifest unknown",
    "name unknown",
    "not found",
    "404 not found",
)


def parse_inspect_result(
    tag: str, returncode: int, stdout: str, stderr: str
) -> str | None:
    """Return verified digest if present, None ONLY on confirmed absence, else fail closed."""
    if returncode == 0:
        digest = stdout.strip()
        if not DIGEST_RE.fullmatch(digest):
            raise RuntimeError(
                f"Registry inspect for {tag} returned invalid digest: {digest!r}"
            )
        return digest
    lowered = stderr.lower()
    if any(marker in lowered for marker in NOT_FOUND_MARKERS):
        return None
    detail = (
        stderr.strip().splitlines()[-1] if stderr.strip() else f"exit code {returncode}"
    )
    raise RuntimeError(
        f"Registry inspect failed for {tag} (refusing to assume absent): {detail}"
    )


def _default_inspect_digest(tag: str) -> str | None:
    proc = subprocess.run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            tag,
            "--format",
            "{{.Manifest.Digest}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return parse_inspect_result(tag, proc.returncode, proc.stdout, proc.stderr)


def _default_copy_oci(oci_dir: Path, tag: str, authfile: Path) -> None:
    subprocess.run(
        [
            "skopeo",
            "copy",
            "--all",
            "--preserve-digests",
            "--dest-authfile",
            str(authfile),
            f"oci:{oci_dir}",
            f"docker://{tag}",
        ],
        check=True,
    )


def _verify_published_digest(
    tag: str,
    expected_digest: str,
    inspect_digest: Callable[[str], str | None],
    *,
    attempts: int = 5,
    initial_delay: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Re-inspect a newly pushed tag, retrying briefly on transient registry propagation lag."""
    delay = initial_delay
    verified: str | None = None
    for attempt in range(attempts):
        verified = inspect_digest(tag)
        if verified == expected_digest:
            return
        if verified is not None:
            # Fail closed immediately on any actual digest mismatch.
            break
        if attempt + 1 < attempts:
            sleep(delay)
            delay *= 2
    raise RuntimeError(
        f"Published digest mismatch for {tag}: got {verified!r}, expected {expected_digest}"
    )


def publish_tags(
    *,
    oci_dir: Path,
    expected_digest: str,
    immutable_tags: list[str],
    mutable_tags: list[str],
    authfile: Path,
    inspect_digest: Callable[[str], str | None] = _default_inspect_digest,
    copy_oci: Callable[[Path, str, Path], None] = _default_copy_oci,
    verify_attempts: int = 5,
    verify_initial_delay: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    published_actions: list[str] = []

    # Phase 1: Immutable tags first (never overwrite a different digest; allow exact-digest rerun).
    for tag in immutable_tags:
        existing = inspect_digest(tag)
        if existing is not None:
            if existing == expected_digest:
                published_actions.append(f"reused:{tag}")
                continue
            raise RuntimeError(
                f"Refusing to overwrite immutable tag {tag}: "
                f"registry has {existing}, expected {expected_digest}"
            )
        copy_oci(oci_dir, tag, authfile)
        _verify_published_digest(
            tag,
            expected_digest,
            inspect_digest,
            attempts=verify_attempts,
            initial_delay=verify_initial_delay,
            sleep=sleep,
        )
        published_actions.append(f"pushed:{tag}")

    # Phase 2: Mutable channel tags (preview / latest) only after all immutable tags succeeded.
    for tag in mutable_tags:
        copy_oci(oci_dir, tag, authfile)
        _verify_published_digest(
            tag,
            expected_digest,
            inspect_digest,
            attempts=verify_attempts,
            initial_delay=verify_initial_delay,
            sleep=sleep,
        )
        published_actions.append(f"pushed:{tag}")

    return published_actions


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oci-dir", type=Path, required=True)
    parser.add_argument("--expected-digest", required=True)
    parser.add_argument(
        "--authfile",
        type=Path,
        default=Path(os.path.expanduser("~/.docker/config.json")),
    )
    parser.add_argument("--immutable-tag", action="append", default=[])
    parser.add_argument("--mutable-tag", action="append", default=[])
    args = parser.parse_args()

    immutable = [t.strip() for t in args.immutable_tag if t.strip()]
    mutable = [t.strip() for t in args.mutable_tag if t.strip()]
    if not immutable and not mutable:
        raise SystemExit("At least one tag must be specified")

    try:
        actions = publish_tags(
            oci_dir=args.oci_dir,
            expected_digest=args.expected_digest,
            immutable_tags=immutable,
            mutable_tags=mutable,
            authfile=args.authfile,
        )
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from exc

    for action in actions:
        print(action)


if __name__ == "__main__":
    main()
