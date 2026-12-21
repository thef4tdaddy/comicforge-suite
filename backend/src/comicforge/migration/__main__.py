"""Operator CLI for offline preview, transactional import, and verification (#80, #93)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore
from comicforge.migration.importer import (
    LegacyLibraryMapping,
    LegacyMigrationImporter,
    format_verification_summary,
)


def _parse_env_file(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Unsupported env file: {path}")
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def _add_mapping_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--state-dir", type=Path, required=True)
    subparser.add_argument("--state-file", type=Path, required=True)
    subparser.add_argument("--library-id", required=True)
    subparser.add_argument("--library-root", type=Path, required=True)
    subparser.add_argument("--kapowarr-root", default=None)
    subparser.add_argument("--kavita-root", default=None)
    subparser.add_argument("--kapowarr-url", default="")
    subparser.add_argument("--kavita-url", default="")
    subparser.add_argument("--kapowarr-identity", default=None)
    subparser.add_argument("--kavita-identity", default=None)
    subparser.add_argument("--env-file", type=Path, default=None)
    subparser.add_argument("--discord-state", type=Path, default=None)
    subparser.add_argument("--history-file", type=Path, default=None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m comicforge.migration",
        description="Offline preview, transactional import, and verification of legacy state.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_prev = sub.add_parser("preview", help="Read-only redacted preview of copied legacy files.")
    p_prev.add_argument("--state-file", type=Path, required=True)
    p_prev.add_argument("--env-file", type=Path, default=None)
    p_prev.add_argument("--discord-state", type=Path, default=None)
    p_prev.add_argument("--history-file", type=Path, default=None)

    p_apply = sub.add_parser(
        "apply", help="Offline transactional import into ComicForge state directory."
    )
    _add_mapping_args(p_apply)
    p_apply.add_argument(
        "--confirm",
        action="store_true",
        required=True,
        help="Confirm offline import into the target ComicForge state directory.",
    )

    p_verify = sub.add_parser(
        "verify", help="Verify actual persisted ComicForge state against copied legacy files."
    )
    _add_mapping_args(p_verify)

    p_resolve = sub.add_parser(
        "resolve",
        help="Record explicit operator review resolution for an incomplete legacy migration.",
    )
    p_resolve.add_argument("--state-dir", type=Path, required=True)
    p_resolve.add_argument("--import-id", required=True)
    p_resolve.add_argument("--note", required=True)

    args = parser.parse_args(argv)

    if args.command == "resolve":
        jobs = JobStore(args.state_dir)
        settings = SettingsStore(jobs)
        importer = LegacyMigrationImporter(jobs, settings)
        importer.record_reviewed_resolution(args.import_id, args.note)
        print(json.dumps({"import_id": args.import_id, "resolved": True}, indent=2, sort_keys=True))
        return 0

    env = _parse_env_file(args.env_file)

    if args.command == "preview":
        # Preview never touches or creates a ComicForge state directory.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            jobs = JobStore(Path(tmp))
            settings = SettingsStore(jobs)
            importer = LegacyMigrationImporter(jobs, settings)
            report = importer.preview(
                args.state_file,
                env,
                discord_state_file=args.discord_state,
                history_file=args.history_file,
            )
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    jobs = JobStore(args.state_dir)
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)
    mapping = LegacyLibraryMapping(
        library_id=args.library_id,
        comicforge_root=args.library_root,
        kapowarr_root=args.kapowarr_root,
        kavita_root=args.kavita_root,
        kapowarr_url=args.kapowarr_url,
        kavita_url=args.kavita_url,
        kapowarr_confirmed_identity=args.kapowarr_identity,
        kavita_confirmed_identity=args.kavita_identity,
    )

    if args.command == "verify":
        ver = importer.verify_import(
            args.state_file,
            env,
            mapping,
            discord_state_file=args.discord_state,
            history_file=args.history_file,
        )
        print(json.dumps(asdict(ver), indent=2, sort_keys=True))
        print(format_verification_summary(ver), file=sys.stderr)
        return 0 if ver.overall_status == "verified" else 2

    result = importer.import_legacy(
        args.state_file,
        env,
        mapping,
        discord_state_file=args.discord_state,
        history_file=args.history_file,
    )
    print(json.dumps(asdict(result), indent=2, sort_keys=True))
    print(format_verification_summary(result.verification), file=sys.stderr)
    return 0 if result.verification.overall_status == "verified" else 2


if __name__ == "__main__":
    sys.exit(main())
