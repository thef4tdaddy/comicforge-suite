"""Read-only inventory of a copied Kapowarr-tagger state file and config.

This is a preflight report, not the importer. No completion records, external
refreshes, or legacy destructive preferences are replayed here.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

MAX_STATE_BYTES = 32 * 1024**2
RUNTIME_NUMBERS = {
    "SETTLE_SECONDS": ("settle_seconds", 0, 86400),
    "POLL_SECONDS": ("poll_seconds", 60, 86400),
    "RECONCILE_SECONDS": ("reconcile_seconds", 60, 604800),
}
CREDENTIALS = (
    "KAPOWARR_API_KEY",
    "KAVITA_API_KEY",
    "COMICVINE_API_KEY",
    "DISCORD_WEBHOOK_URL",
    "WEBHOOK_TOKEN",
)


def _read_state(path: Path) -> tuple[dict[str, Any], str]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STATE_BYTES:
            raise ValueError("Unsupported legacy state file")
        raw = stream.read(MAX_STATE_BYTES + 1)
        after = os.fstat(stream.fileno())
        if len(raw) > MAX_STATE_BYTES or (
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("Legacy state file changed or exceeds limit")
    try:
        state = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("Invalid legacy state JSON") from None
    if not isinstance(state, dict):
        raise ValueError("Invalid legacy state object")
    return state, hashlib.sha256(raw).hexdigest()


def preview_legacy(state_file: Path, environment: Mapping[str, str]) -> dict[str, Any]:
    state, digest = _read_state(state_file)
    files = state.get("files", {})
    folders = state.get("pending_folders", [])
    refreshes = state.get("pending_refresh", [])
    old_scan = state.get("pending_scan", False)
    if (
        not isinstance(files, dict)
        or any(not isinstance(value, dict) for value in files.values())
        or not isinstance(folders, list)
        or any(not isinstance(folder, str) or not folder for folder in folders)
        or not isinstance(refreshes, list)
        or any(type(value) is not int or value <= 0 for value in refreshes)
        or type(old_scan) is not bool
    ):
        raise ValueError("Unsupported legacy state shape; preserve copy for review")

    settings: dict[str, int] = {}
    invalid: list[str] = []
    for name, (target, minimum, maximum) in RUNTIME_NUMBERS.items():
        if name not in environment:
            continue
        try:
            value = int(environment[name])
            if not minimum <= value <= maximum:
                raise ValueError
            settings[target] = value
        except (ValueError, TypeError):
            invalid.append(name)

    # Deliberately return only presence, not private paths, URLs or credentials.
    return {
        "schema_version": 1,
        "state_sha256": digest,
        "observed_files_to_revalidate": len(files),
        "legacy_done_records_not_trusted": sum("done" in value for value in files.values()),
        "pending_folder_requests": len(folders),
        "pending_refresh_requests": len(refreshes),
        "legacy_pending_scan_needs_expansion": old_scan,
        "proposed_numeric_settings": settings,
        "invalid_numeric_settings": invalid,
        "requires_manual_mapping": [
            name
            for name in (
                "COMICS_ROOT",
                "KAVITA_COMICS_ROOT",
                "VOLUME_IDS",
                "KAPOWARR_URL",
                "KAVITA_URL",
            )
            if environment.get(name)
        ],
        "credential_names_present": [
            name for name in CREDENTIALS if environment.get(name) or environment.get(name + "_FILE")
        ],
        "destructive_preferences_not_imported": [
            name
            for name in (
                "MODE",
                "CONVERT_CBR",
                "CLEANUP_MODE",
                "CLEANUP_DAYS",
                "CLEANUP_MAX_DELETIONS",
                "CLEANUP_INTERVAL_SECONDS",
                "KEEP_READING_LIST_ID",
            )
            if name in environment
        ],
        "ready_for_import": False,
    }
