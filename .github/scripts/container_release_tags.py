import re
import sys
from pathlib import Path

VERSION_PATTERN = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
COMMIT_PATTERN = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


def release_tags(
    tag: str, commit: str, prerelease: bool
) -> tuple[list[str], list[str]]:
    version = tag.removeprefix("v")
    match = VERSION_PATTERN.fullmatch(version)
    if not match or not COMMIT_PATTERN.fullmatch(commit):
        raise ValueError("Release requires a semantic version tag and full commit hash")
    prerelease_identifiers = (match.group(1) or "").split(".")
    if any(
        identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0")
        for identifier in prerelease_identifiers
    ):
        raise ValueError("Numeric prerelease identifiers cannot contain leading zeros")
    if prerelease != (match.group(1) is not None):
        raise ValueError("GitHub prerelease status must match the semantic version")

    immutable_tags = [version, f"sha-{commit}"]
    tags = immutable_tags.copy()
    if not prerelease:
        tags.append("latest")
    return tags, immutable_tags


def main() -> None:
    if len(sys.argv) != 5:
        raise SystemExit(
            "usage: container_release_tags.py TAG COMMIT PRERELEASE GITHUB_OUTPUT"
        )
    tag, commit, prerelease_value, output_path = sys.argv[1:]
    if prerelease_value not in {"true", "false"}:
        raise SystemExit("PRERELEASE must be true or false")
    try:
        tags, immutable_tags = release_tags(tag, commit, prerelease_value == "true")
    except ValueError as error:
        raise SystemExit(str(error)) from error

    docker_tags = "\n".join(
        f"ghcr.io/thef4tdaddy/comicforge-suite:{image_tag}" for image_tag in tags
    )
    immutable_docker_tags = "\n".join(
        f"ghcr.io/thef4tdaddy/comicforge-suite:{image_tag}"
        for image_tag in immutable_tags
    )
    mutable_tags = [t for t in tags if t not in immutable_tags]
    mutable_docker_tags = "\n".join(
        f"ghcr.io/thef4tdaddy/comicforge-suite:{image_tag}"
        for image_tag in mutable_tags
    )

    with Path(output_path).open("a", encoding="utf-8") as output:
        output.write(f"immutable_tags<<EOF\n{'\n'.join(immutable_tags)}\nEOF\n")
        output.write(f"tags<<EOF\n{docker_tags}\nEOF\n")
        output.write(f"immutable_docker_tags<<EOF\n{immutable_docker_tags}\nEOF\n")
        output.write(f"mutable_docker_tags<<EOF\n{mutable_docker_tags}\nEOF\n")


if __name__ == "__main__":
    main()
