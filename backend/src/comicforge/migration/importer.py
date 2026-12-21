"""Self-verifying, transactional, recoverable legacy Kapowarr-tagger importer (#70, #80, #93)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from comicforge.core.jobs import JobStore
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.settings import (
    Integration,
    Library,
    RetentionSettings,
    RuntimeSettings,
    SettingsConflict,
    SettingsStore,
)
from comicforge.integrations.delivery import ExternalDeliveryService
from comicforge.migration.legacy import CREDENTIALS, MAX_STATE_BYTES, RUNTIME_NUMBERS
from comicforge.modules.audit.retention import RetentionService

_SCHEMA_VERSION = 2
_KNOWN_ENV_KEYS = frozenset(
    {
        "SETTLE_SECONDS",
        "POLL_SECONDS",
        "RECONCILE_SECONDS",
        "COMICS_ROOT",
        "KAVITA_COMICS_ROOT",
        "VOLUME_IDS",
        "KAPOWARR_URL",
        "KAVITA_URL",
        "KAPOWARR_API_KEY",
        "KAPOWARR_API_KEY_FILE",
        "KAVITA_API_KEY",
        "KAVITA_API_KEY_FILE",
        "COMICVINE_API_KEY",
        "COMICVINE_API_KEY_FILE",
        "DISCORD_WEBHOOK_URL",
        "DISCORD_WEBHOOK_URL_FILE",
        "WEBHOOK_TOKEN",
        "WEBHOOK_TOKEN_FILE",
        "MODE",
        "CONVERT_CBR",
        "REMOVE_CBR_SOURCE",
        "CLEANUP_MODE",
        "CLEANUP_DAYS",
        "CLEANUP_MAX_DELETIONS",
        "CLEANUP_INTERVAL_SECONDS",
        "KEEP_READING_LIST_ID",
    }
)
ROLLBACK_LIMITATIONS = (
    "Metadata rollback restores only ComicInfo.xml bytes, never original compressed archive bytes "
    "or removed CBR sources. Imported reading history preserves original JSON session records for "
    "local export and exact-match completion restoration, without synthesizing Kavita session "
    "timelines, bookmarks, or ratings."
)
EXTERNAL_ARTIFACTS_NOTE = (
    "Original legacy JSON source files, metadata backup files, and journal artifacts remain "
    "untouched on disk outside ComicForge's SQLite state."
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _non_negative_int(value: Any) -> int | None:
    if value is None:
        return 0
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _optional_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if type(value) in (int, float):
        return float(value)
    return None


def _read_regular_json(path: Path) -> tuple[Any, str]:
    """Read a regular non-symlink JSON file ONCE, checking size and concurrent modification."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_STATE_BYTES:
            raise ValueError(f"Unsupported or oversized legacy file: {path.name}")
        raw = stream.read(MAX_STATE_BYTES + 1)
        after = os.fstat(stream.fileno())
        if len(raw) > MAX_STATE_BYTES or (
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError(f"Legacy file changed or exceeds limit: {path.name}")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError(f"Invalid JSON in legacy file: {path.name}") from None
    return data, hashlib.sha256(raw).hexdigest()


def _parse_history_artifact(
    data: Any,
) -> tuple[str | None, list[dict[str, Any]], int, list[tuple[str | None, Any]], int, int]:
    """Parse real legacy historical-log.json object shape (or legacy list fixture).

    Real kapowarr-tagger retention.py writes an object with keys:
      schema, scope, candidates, records, restorations (dict),
      and optionally notification_outbox (dict) and pending_scan_libraries (list).
    """
    if isinstance(data, dict):
        schema = data.get("schema")
        if schema is not None and schema != 1:
            raise ValueError("Unsupported legacy historical-log schema")
        scope = data.get("scope") if isinstance(data.get("scope"), str) else None
        records = data.get("records", [])
        candidates = data.get("candidates", {})
        raw_restorations = data.get("restorations", {})
        outbox = data.get("notification_outbox", {})
        pending_scan_libs = data.get("pending_scan_libraries", [])
        if (
            not isinstance(records, list)
            or any(not isinstance(r, dict) for r in records)
            or not isinstance(candidates, dict)
            or not isinstance(raw_restorations, (dict, list))
            or not isinstance(outbox, dict)
            or not isinstance(pending_scan_libs, list)
        ):
            raise ValueError("Invalid legacy historical-log.json object shape")
        if isinstance(raw_restorations, dict):
            restorations: list[tuple[str | None, Any]] = [
                (k, v) for k, v in raw_restorations.items()
            ]
        else:
            restorations = [(None, v) for v in raw_restorations]
        return (
            scope,
            records,
            len(candidates),
            restorations,
            len(outbox),
            len(pending_scan_libs),
        )
    if isinstance(data, list) and all(isinstance(r, dict) for r in data):
        return None, data, 0, [], 0, 0
    raise ValueError("Invalid legacy historical-log.json")


def _extract_history_record(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize a legacy historical-log record safely; supports nested retention.py objects."""
    sha = entry.get("sha256") or entry.get("file_sha256")
    cv_vol = entry.get("comicvine_volume_id")
    cv_iss = entry.get("comicvine_issue_id")
    kap_issue = entry.get("kapowarr_issue") if isinstance(entry.get("kapowarr_issue"), dict) else {}
    issue_num = (
        kap_issue.get("issue_number") if "issue_number" in kap_issue else entry.get("issue_number")
    )
    sessions = entry.get("series_reading_history")
    if sessions is None:
        sessions = entry.get("sessions", [])

    # Extract Kavita series ID from flat field or nested retention.py `series: {"id": ...}`.
    if "kavita_series_id" in entry:
        kav_series = _non_negative_int(entry.get("kavita_series_id"))
    elif "series" in entry and entry["series"] is not None:
        if not isinstance(entry["series"], dict):
            return None
        kav_series = _non_negative_int(entry["series"].get("id"))
    else:
        kav_series = 0

    # Extract Kavita chapter ID from flat field or nested retention.py `chapter: {"id": ...}`.
    if "kavita_chapter_id" in entry:
        kav_chapter = _non_negative_int(entry.get("kavita_chapter_id"))
    elif "chapter" in entry and entry["chapter"] is not None:
        if not isinstance(entry["chapter"], dict):
            return None
        kav_chapter = _non_negative_int(entry["chapter"].get("id"))
    else:
        kav_chapter = 0

    # Extract file path without stringifying nested `file: {"id": ..., "filepath": ...}` dicts.
    if isinstance(entry.get("relative_path"), str):
        rel_path = entry["relative_path"]
    elif "file" in entry and entry["file"] is not None:
        raw_file = entry["file"]
        if isinstance(raw_file, str):
            rel_path = raw_file
        elif isinstance(raw_file, dict):
            fp = raw_file.get("filepath")
            if fp is None:
                fp = raw_file.get("filePath")
            if fp is None:
                rel_path = ""
            elif isinstance(fp, str):
                rel_path = fp
            else:
                return None
        else:
            return None
    else:
        rel_path = ""

    if (
        not isinstance(sha, str)
        or not sha
        or type(cv_vol) is not int
        or cv_vol <= 0
        or type(cv_iss) is not int
        or cv_iss <= 0
        or issue_num is None
        or not isinstance(sessions, list)
        or kav_series is None
        or kav_chapter is None
    ):
        return None
    if "deleted_at" in entry and entry["deleted_at"] is not None:
        if _optional_timestamp(entry["deleted_at"]) is None:
            return None
    if "restored_at" in entry and entry["restored_at"] is not None:
        if _optional_timestamp(entry["restored_at"]) is None:
            return None
    try:
        sessions_json = _canonical_json(sessions)
        raw_json = _canonical_json(dict(entry))
    except (TypeError, ValueError):
        return None
    return {
        "file_sha256": sha,
        "comicvine_volume_id": cv_vol,
        "comicvine_issue_id": cv_iss,
        "issue_number": str(issue_num),
        "relative_path": rel_path,
        "kavita_series_id": kav_series,
        "kavita_chapter_id": kav_chapter,
        "sessions": sessions,
        "sessions_json": sessions_json,
        "deleted_at": _optional_timestamp(entry.get("deleted_at")),
        "restored_at": _optional_timestamp(entry.get("restored_at")),
        "exported_at": _optional_timestamp(entry.get("exported_at")),
        "raw_json": raw_json,
        "raw_sha256": _sha256_bytes(raw_json.encode("utf-8")),
    }


def _extract_restoration_record(rest_key: str | None, entry: Any) -> dict[str, Any] | None:
    """Validate and canonicalize a legacy restoration record (dict entry or list item)."""
    if rest_key is not None:
        if not isinstance(rest_key, str) or not rest_key or not isinstance(entry, dict):
            return None
        payload: Any = {"key": rest_key, "value": entry}
    else:
        if not isinstance(entry, dict) or not entry:
            return None
        payload = entry
    try:
        raw_json = _canonical_json(payload)
    except (TypeError, ValueError):
        return None
    return {
        "raw_json": raw_json,
        "raw_sha256": _sha256_bytes(raw_json.encode("utf-8")),
    }


def _extract_discord_events(
    discord_state: dict[str, Any] | None,
) -> tuple[dict[str, str], int]:
    if discord_state is None:
        return {}, 0
    events = discord_state.get("events")
    if events is None:
        return {}, 0
    if not isinstance(events, dict):
        return {}, 1
    valid: dict[str, str] = {}
    malformed = 0
    for key, value in events.items():
        if isinstance(key, str) and key and isinstance(value, str):
            valid[key] = value
        else:
            malformed += 1
    return valid, malformed


def has_incomplete_migration(db: sqlite3.Connection) -> bool:
    """Return True if any legacy migration audit row is incomplete and unresolved."""
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_migration_audit'"
    ).fetchone()
    if exists is None:
        return False
    cols = {row[1] for row in db.execute("PRAGMA table_info(legacy_migration_audit)").fetchall()}
    if "verification_status" not in cols:
        return False
    row = db.execute(
        """SELECT 1 FROM legacy_migration_audit
        WHERE verification_status != 'verified' AND resolved_at IS NULL LIMIT 1"""
    ).fetchone()
    return row is not None


@dataclass(frozen=True)
class _LoadedBundle:
    state: dict[str, Any]
    discord_state: dict[str, Any] | None
    history_scope: str | None
    history_records: list[dict[str, Any]]
    history_candidates_count: int
    history_restorations: list[tuple[str | None, Any]]
    history_outbox_count: int
    history_pending_scan_libraries_count: int
    source_hashes: dict[str, str]
    proposed_numeric_settings: dict[str, int]
    invalid_numeric_settings: list[str]
    unsupported_fields: list[str]


@dataclass(frozen=True)
class LegacyLibraryMapping:
    """Explicit reviewed path mapping supplied by the operator before import."""

    library_id: str
    comicforge_root: Path
    kapowarr_root: str | None = None
    kavita_root: str | None = None
    kapowarr_url: str = ""
    kavita_url: str = ""
    kapowarr_confirmed_identity: str | None = None
    kavita_confirmed_identity: str | None = None


@dataclass(frozen=True)
class LegacyVerificationReport:
    """Redacted, machine-readable verification report comparing source and persisted state."""

    overall_status: str  # verified | incomplete | failed
    source_counts: dict[str, int]
    destination_counts: dict[str, int]
    history: dict[str, int]
    restorations: dict[str, int]
    discord: dict[str, int]
    held_for_review: dict[str, int]
    external_artifacts_note: str = EXTERNAL_ARTIFACTS_NOTE


@dataclass(frozen=True)
class LegacyImportResult:
    import_id: str
    already_imported: bool
    source_hashes: dict[str, str]
    settings_revision: int
    unverified_done_held: int
    pending_refreshes_held_for_review: int
    pending_folders_held_for_review: int
    history_records_imported: int
    history_candidates_held_for_review: int
    discord_state_imported: bool
    unsupported_fields: tuple[str, ...]
    review_items: tuple[str, ...]
    verification: LegacyVerificationReport
    backup_path: str | None = None
    backup_verified: bool = False
    rollback_limitations: str = ROLLBACK_LIMITATIONS


def _rows_match(existing: sqlite3.Row, expected: Mapping[str, Any], scope: str) -> bool:
    existing_sessions = existing["sessions_json"]
    try:
        existing_sessions_canonical = _canonical_json(json.loads(existing_sessions))
    except (TypeError, ValueError):
        return False
    return (
        existing["account_scope"] == scope
        and existing["comicvine_volume_id"] == expected["comicvine_volume_id"]
        and existing["comicvine_issue_id"] == expected["comicvine_issue_id"]
        and existing["issue_number"] == expected["issue_number"]
        and existing["file_sha256"] == expected["file_sha256"]
        and existing["relative_path"] == expected["relative_path"]
        and existing["kavita_series_id"] == expected["kavita_series_id"]
        and existing["kavita_chapter_id"] == expected["kavita_chapter_id"]
        and existing_sessions_canonical == expected["sessions_json"]
        and existing["deleted_at"] == expected["deleted_at"]
        and existing["restored_at"] == expected["restored_at"]
    )


class LegacyMigrationImporter:
    """Single-read, transactional, self-verifying, recoverable legacy Kapowarr-tagger importer."""

    def __init__(self, jobs: JobStore, settings: SettingsStore) -> None:
        self.jobs = jobs
        self.settings = settings
        self.deliveries = ExternalDeliveryService(jobs, settings)
        self.retention = RetentionService(jobs, settings)
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS legacy_migration_schema (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                version INTEGER NOT NULL
            )""")
            row = db.execute("SELECT version FROM legacy_migration_schema").fetchone()
            if row is None:
                db.execute("INSERT INTO legacy_migration_schema VALUES (1,?)", (_SCHEMA_VERSION,))
                self._create_tables(db)
            elif row[0] == 1:
                self._create_tables(db)
                self._migrate_audit_columns(db)
                db.execute(
                    "UPDATE legacy_migration_schema SET version=? WHERE singleton=1",
                    (_SCHEMA_VERSION,),
                )
            elif row[0] == _SCHEMA_VERSION:
                self._create_tables(db)
                self._migrate_audit_columns(db)
            else:
                raise ValueError("Unsupported legacy migration schema")

    @staticmethod
    def _create_tables(db: sqlite3.Connection) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS legacy_migration_audit (
            import_id TEXT PRIMARY KEY,
            source_bundle_hash TEXT NOT NULL DEFAULT '',
            imported_at REAL NOT NULL,
            source_hashes_json TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            verification_status TEXT NOT NULL DEFAULT 'incomplete',
            resolved_at REAL,
            resolution_note TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS legacy_history_archive (
            id TEXT PRIMARY KEY,
            import_id TEXT NOT NULL,
            account_scope TEXT NOT NULL,
            record_index INTEGER NOT NULL,
            raw_sha256 TEXT NOT NULL,
            raw_json TEXT NOT NULL,
            archived_at REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS legacy_restorations_archive (
            id TEXT PRIMARY KEY,
            import_id TEXT NOT NULL,
            account_scope TEXT NOT NULL,
            restoration_index INTEGER NOT NULL,
            raw_sha256 TEXT NOT NULL,
            raw_json TEXT NOT NULL,
            archived_at REAL NOT NULL
        )""")

    @staticmethod
    def _migrate_audit_columns(db: sqlite3.Connection) -> None:
        cols = {
            row[1] for row in db.execute("PRAGMA table_info(legacy_migration_audit)").fetchall()
        }
        if "source_bundle_hash" not in cols:
            db.execute(
                """ALTER TABLE legacy_migration_audit
                ADD COLUMN source_bundle_hash TEXT NOT NULL DEFAULT ''"""
            )
        if "verification_status" not in cols:
            db.execute(
                """ALTER TABLE legacy_migration_audit
                ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'incomplete'"""
            )
        if "resolved_at" not in cols:
            db.execute("ALTER TABLE legacy_migration_audit ADD COLUMN resolved_at REAL")
        if "resolution_note" not in cols:
            db.execute("ALTER TABLE legacy_migration_audit ADD COLUMN resolution_note TEXT")

    def _backup_target_state(self, import_id: str) -> tuple[str | None, bool]:
        """Create a verified pre-import backup of existing target SQLite DB and Discord state."""
        backup_root = self.jobs.directory / "migration-backups"
        backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup_root.chmod(0o700)
        stamp = int(self.jobs.clock())
        target_dir = backup_root / f"{stamp}-{import_id[:12]}"
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        # Consistent SQLite backup via online backup API.
        db_backup = target_dir / self.jobs.path.name
        with sqlite3.connect(self.jobs.path) as src_db, sqlite3.connect(db_backup) as dst_db:
            src_db.backup(dst_db)
        if not db_backup.is_file() or db_backup.stat().st_size == 0:
            raise OSError("Target SQLite backup verification failed")

        manifest: dict[str, Any] = {
            "import_id": import_id,
            "created": stamp,
            "files": {self.jobs.path.name: _sha256_file(db_backup)},
        }

        discord_path = self.jobs.directory / "discord-state.json"
        if discord_path.is_file() and not discord_path.is_symlink():
            disc_backup = target_dir / "discord-state.json"
            shutil.copyfile(discord_path, disc_backup)
            if _sha256_file(disc_backup) != _sha256_file(discord_path):
                raise OSError("Target discord-state.json backup verification failed")
            manifest["files"]["discord-state.json"] = _sha256_file(disc_backup)

        manifest_path = target_dir / "backup-manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        return str(target_dir), True

    def _load_bundle(
        self,
        state_file: Path,
        environment: Mapping[str, str],
        *,
        discord_state_file: Path | None = None,
        history_file: Path | None = None,
    ) -> _LoadedBundle:
        state, state_hash = _read_regular_json(state_file)
        if not isinstance(state, dict):
            raise ValueError("Invalid legacy state object")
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

        hashes: dict[str, str] = {"state": state_hash}

        discord_state: dict[str, Any] | None = None
        if discord_state_file is not None:
            disc_data, disc_hash = _read_regular_json(discord_state_file)
            if not isinstance(disc_data, dict):
                raise ValueError("Invalid legacy discord-state.json")
            discord_state = disc_data
            hashes["discord_state"] = disc_hash

        history_scope: str | None = None
        history_records: list[dict[str, Any]] = []
        history_candidates_count = 0
        history_restorations: list[tuple[str | None, Any]] = []
        history_outbox_count = 0
        history_pending_scan_libraries_count = 0
        if history_file is not None:
            hist_data, hist_hash = _read_regular_json(history_file)
            (
                history_scope,
                history_records,
                history_candidates_count,
                history_restorations,
                history_outbox_count,
                history_pending_scan_libraries_count,
            ) = _parse_history_artifact(hist_data)
            hashes["history"] = hist_hash

        proposed_numeric: dict[str, int] = {}
        invalid_numeric: list[str] = []
        for name, (target, minimum, maximum) in RUNTIME_NUMBERS.items():
            if name not in environment:
                continue
            try:
                value = int(environment[name])
                if not minimum <= value <= maximum:
                    raise ValueError
                proposed_numeric[target] = value
            except (ValueError, TypeError):
                invalid_numeric.append(name)

        unsupported = sorted(key for key in environment if key not in _KNOWN_ENV_KEYS)
        return _LoadedBundle(
            state=state,
            discord_state=discord_state,
            history_scope=history_scope,
            history_records=history_records,
            history_candidates_count=history_candidates_count,
            history_restorations=history_restorations,
            history_outbox_count=history_outbox_count,
            history_pending_scan_libraries_count=history_pending_scan_libraries_count,
            source_hashes=hashes,
            proposed_numeric_settings=proposed_numeric,
            invalid_numeric_settings=invalid_numeric,
            unsupported_fields=unsupported,
        )

    @staticmethod
    def _effective_scope(bundle: _LoadedBundle, mapping: LegacyLibraryMapping) -> str:
        fallback_scope = (
            f"legacy-unscoped:{mapping.kavita_url}:{mapping.kavita_confirmed_identity or ''}"
        )
        return bundle.history_scope or hashlib.sha256(fallback_scope.encode()).hexdigest()

    def preview(
        self,
        state_file: Path,
        environment: Mapping[str, str],
        *,
        discord_state_file: Path | None = None,
        history_file: Path | None = None,
    ) -> dict[str, Any]:
        """Read-only, redacted preview of counts, unsupported fields, and exact source hashes."""
        bundle = self._load_bundle(
            state_file,
            environment,
            discord_state_file=discord_state_file,
            history_file=history_file,
        )
        files = bundle.state.get("files", {})
        valid_discord, malformed_discord = _extract_discord_events(bundle.discord_state)

        valid_history = 0
        malformed_history = 0
        sessions_found = 0
        for raw_entry in bundle.history_records:
            parsed = _extract_history_record(raw_entry)
            if parsed is None:
                malformed_history += 1
            else:
                valid_history += 1
                sessions_found += len(parsed["sessions"])

        valid_restorations = 0
        malformed_restorations = 0
        for rest_key, raw_rest in bundle.history_restorations:
            if _extract_restoration_record(rest_key, raw_rest) is None:
                malformed_restorations += 1
            else:
                valid_restorations += 1

        return {
            "schema_version": 2,
            "state_sha256": bundle.source_hashes["state"],
            "source_hashes": bundle.source_hashes,
            "observed_files_to_revalidate": len(files),
            "legacy_done_records_not_trusted": sum("done" in value for value in files.values()),
            "pending_folder_requests": len(bundle.state.get("pending_folders", [])),
            "pending_refresh_requests": len(bundle.state.get("pending_refresh", [])),
            "legacy_pending_scan_needs_expansion": bundle.state.get("pending_scan", False),
            "proposed_numeric_settings": bundle.proposed_numeric_settings,
            "invalid_numeric_settings": bundle.invalid_numeric_settings,
            "credential_names_present": [
                name
                for name in CREDENTIALS
                if environment.get(name) or environment.get(name + "_FILE")
            ],
            "destructive_preferences_not_imported": [
                name
                for name in (
                    "MODE",
                    "CONVERT_CBR",
                    "REMOVE_CBR_SOURCE",
                    "CLEANUP_MODE",
                    "CLEANUP_DAYS",
                    "CLEANUP_MAX_DELETIONS",
                    "CLEANUP_INTERVAL_SECONDS",
                    "KEEP_READING_LIST_ID",
                )
                if name in environment
            ],
            "discord_dedupe_entries": len(valid_discord),
            "discord_dedupe_malformed": malformed_discord,
            "history_records_found": len(bundle.history_records),
            "history_records_valid": valid_history,
            "history_records_malformed": malformed_history,
            "reading_sessions_found": sessions_found,
            "history_candidates_found": bundle.history_candidates_count,
            "history_restorations_found": len(bundle.history_restorations),
            "history_restorations_valid": valid_restorations,
            "history_restorations_malformed": malformed_restorations,
            "history_notification_outbox_found": bundle.history_outbox_count,
            "history_pending_scan_libraries_found": bundle.history_pending_scan_libraries_count,
            "unsupported_fields": bundle.unsupported_fields,
            "external_artifacts_note": EXTERNAL_ARTIFACTS_NOTE,
            "rollback_limitations": ROLLBACK_LIMITATIONS,
        }

    def _write_discord_state(
        self,
        valid_discord: dict[str, str],
        *,
        _fail_discord_write: bool = False,
    ) -> bool:
        if _fail_discord_write:
            raise OSError("Simulated Discord dedupe write failure")
        notifier = DiscordNotifier(self.jobs.directory)
        with notifier._state_transaction():
            merged = dict(notifier.state)
            events = (
                dict(merged.get("events", {})) if isinstance(merged.get("events"), dict) else {}
            )
            events.update(valid_discord)
            merged["events"] = events
            notifier._save_state(merged)
        return True

    def _verify_bundle(
        self,
        bundle: _LoadedBundle,
        mapping: LegacyLibraryMapping,
        import_id: str,
        *,
        history_inserted: int = 0,
        history_exact_existing: int = 0,
        history_dup_in_source: int = 0,
        history_conflicting_in_apply: int = 0,
        restorations_inserted: int = 0,
        restorations_exact_existing: int = 0,
        restorations_conflicting_in_apply: int = 0,
    ) -> LegacyVerificationReport:
        """Verify actual persisted SQLite rows and Discord dedupe file against source bundle."""
        scope = self._effective_scope(bundle, mapping)
        valid_discord, malformed_discord = _extract_discord_events(bundle.discord_state)

        hist_verified = 0
        hist_missing = 0
        hist_conflicting = history_conflicting_in_apply
        hist_malformed = 0
        sessions_found = 0
        seen_rec_ids: dict[str, str] = {}

        rest_verified = 0
        rest_missing = 0
        rest_conflicting = restorations_conflicting_in_apply
        rest_malformed = 0

        with self.jobs._connect() as db:
            for idx, raw_entry in enumerate(bundle.history_records):
                parsed = _extract_history_record(raw_entry)
                if parsed is None:
                    hist_malformed += 1
                    continue
                sessions_found += len(parsed["sessions"])
                rec_id = hashlib.sha256(
                    f"{scope}:{parsed['comicvine_volume_id']}:{parsed['comicvine_issue_id']}:{parsed['file_sha256']}".encode()
                ).hexdigest()
                arch_id = hashlib.sha256(f"{import_id}:hist:{idx}".encode()).hexdigest()

                if rec_id in seen_rec_ids:
                    if seen_rec_ids[rec_id] != parsed["raw_sha256"]:
                        # Count on standalone verify if not already counted during apply.
                        if history_conflicting_in_apply == 0:
                            hist_conflicting += 1
                    continue
                seen_rec_ids[rec_id] = parsed["raw_sha256"]

                row = db.execute("SELECT * FROM retention_history WHERE id=?", (rec_id,)).fetchone()
                arch_row = db.execute(
                    "SELECT raw_sha256, raw_json FROM legacy_history_archive WHERE id=?",
                    (arch_id,),
                ).fetchone()
                if row is None or arch_row is None:
                    hist_missing += 1
                elif (
                    not _rows_match(row, parsed, scope)
                    or arch_row["raw_sha256"] != parsed["raw_sha256"]
                    or arch_row["raw_json"] != parsed["raw_json"]
                ):
                    if history_conflicting_in_apply == 0:
                        hist_conflicting += 1
                else:
                    hist_verified += 1

            for idx, (rest_key, raw_rest) in enumerate(bundle.history_restorations):
                parsed_r = _extract_restoration_record(rest_key, raw_rest)
                if parsed_r is None:
                    rest_malformed += 1
                    continue
                rest_id = hashlib.sha256(f"{import_id}:rest:{idx}".encode()).hexdigest()
                r_row = db.execute(
                    "SELECT raw_sha256, raw_json FROM legacy_restorations_archive WHERE id=?",
                    (rest_id,),
                ).fetchone()
                if r_row is None:
                    rest_missing += 1
                elif (
                    r_row["raw_sha256"] != parsed_r["raw_sha256"]
                    or r_row["raw_json"] != parsed_r["raw_json"]
                ):
                    if restorations_conflicting_in_apply == 0:
                        rest_conflicting += 1
                else:
                    rest_verified += 1

            dest_hist_count = db.execute("SELECT COUNT(*) FROM retention_history").fetchone()[0]
            dest_arch_count = db.execute("SELECT COUNT(*) FROM legacy_history_archive").fetchone()[
                0
            ]
            dest_rest_count = db.execute(
                "SELECT COUNT(*) FROM legacy_restorations_archive"
            ).fetchone()[0]
            dest_deliv_count = db.execute(
                "SELECT COUNT(*) FROM external_deliveries WHERE state='review'"
            ).fetchone()[0]

        # Verify actual persisted Discord dedupe file on disk.
        disc_verified = 0
        disc_missing = 0
        disc_conflicting = 0
        persisted_events: dict[str, Any] = {}
        discord_path = self.jobs.directory / "discord-state.json"
        if discord_path.is_file() and not discord_path.is_symlink():
            try:
                loaded_disc = json.loads(discord_path.read_text(encoding="utf-8"))
                if isinstance(loaded_disc, dict) and isinstance(loaded_disc.get("events"), dict):
                    persisted_events = loaded_disc["events"]
            except (OSError, ValueError):
                persisted_events = {}
        for k, v in valid_discord.items():
            if k not in persisted_events:
                disc_missing += 1
            elif persisted_events[k] != v:
                disc_conflicting += 1
            else:
                disc_verified += 1

        all_clean = (
            hist_missing == 0
            and hist_conflicting == 0
            and hist_malformed == 0
            and rest_missing == 0
            and rest_conflicting == 0
            and rest_malformed == 0
            and disc_missing == 0
            and disc_conflicting == 0
            and malformed_discord == 0
        )
        overall_status = "verified" if all_clean else "incomplete"

        files = bundle.state.get("files", {})
        return LegacyVerificationReport(
            overall_status=overall_status,
            source_counts={
                "history_records": len(bundle.history_records),
                "reading_sessions": sessions_found,
                "restorations": len(bundle.history_restorations),
                "candidates_held_for_review": bundle.history_candidates_count,
                "notification_outbox_held_for_review": bundle.history_outbox_count,
                "pending_scan_libraries_held_for_review": (
                    bundle.history_pending_scan_libraries_count
                ),
                "pending_refreshes": len(bundle.state.get("pending_refresh", [])),
                "pending_folders": len(bundle.state.get("pending_folders", [])),
                "discord_dedupe_entries": len(valid_discord),
                "malformed_history": hist_malformed,
                "malformed_restorations": rest_malformed,
                "malformed_discord": malformed_discord,
            },
            destination_counts={
                "history_rows": dest_hist_count,
                "history_archive_rows": dest_arch_count,
                "restoration_archive_rows": dest_rest_count,
                "review_deliveries": dest_deliv_count,
                "discord_dedupe_entries": len(persisted_events),
            },
            history={
                "inserted": history_inserted,
                "exact_existing": history_exact_existing,
                "duplicate_in_source": history_dup_in_source,
                "conflicting": hist_conflicting,
                "malformed": hist_malformed,
                "missing": hist_missing,
                "verified": hist_verified,
            },
            restorations={
                "inserted": restorations_inserted,
                "exact_existing": restorations_exact_existing,
                "conflicting": rest_conflicting,
                "malformed": rest_malformed,
                "missing": rest_missing,
                "verified": rest_verified,
            },
            discord={
                "expected": len(valid_discord),
                "verified": disc_verified,
                "missing": disc_missing,
                "conflicting": disc_conflicting,
                "malformed": malformed_discord,
            },
            held_for_review={
                "unverified_done": sum("done" in v for v in files.values()),
                "candidates": bundle.history_candidates_count,
                "notification_outbox": bundle.history_outbox_count,
                "pending_scan_libraries": bundle.history_pending_scan_libraries_count,
                "pending_refreshes": len(bundle.state.get("pending_refresh", [])),
                "pending_folders": len(bundle.state.get("pending_folders", [])),
                "pending_scan": 1 if bundle.state.get("pending_scan", False) else 0,
            },
        )

    def verify_import(
        self,
        state_file: Path,
        environment: Mapping[str, str],
        mapping: LegacyLibraryMapping,
        *,
        discord_state_file: Path | None = None,
        history_file: Path | None = None,
    ) -> LegacyVerificationReport:
        """Independently verify actual persisted state against a legacy source bundle."""
        bundle = self._load_bundle(
            state_file,
            environment,
            discord_state_file=discord_state_file,
            history_file=history_file,
        )
        import_id = self._compute_import_id(bundle, mapping)
        return self._verify_bundle(bundle, mapping, import_id)

    def record_reviewed_resolution(self, import_id: str, note: str) -> None:
        """Record operator review resolution to unblock retention after incomplete import."""
        if not isinstance(note, str) or not note.strip():
            raise ValueError("Resolution note is required")
        now = self.jobs.clock()
        with self.jobs._connect() as db:
            cur = db.execute(
                """UPDATE legacy_migration_audit
                SET resolved_at=?, resolution_note=?
                WHERE import_id=?""",
                (now, note.strip()[:500], import_id),
            )
            if cur.rowcount == 0:
                raise KeyError(import_id)

    @staticmethod
    def _compute_import_id(bundle: _LoadedBundle, mapping: LegacyLibraryMapping) -> str:
        reviewed_scope = {
            "source_hashes": dict(bundle.source_hashes),
            "library_id": mapping.library_id,
            "comicforge_root": str(mapping.comicforge_root),
            "kapowarr_root": mapping.kapowarr_root,
            "kavita_root": mapping.kavita_root,
            "kapowarr_url": mapping.kapowarr_url,
            "kavita_url": mapping.kavita_url,
            "kapowarr_identity": mapping.kapowarr_confirmed_identity,
            "kavita_identity": mapping.kavita_confirmed_identity,
            "numeric": bundle.proposed_numeric_settings,
        }
        return hashlib.sha256(_canonical_json(reviewed_scope).encode("utf-8")).hexdigest()

    def import_legacy(
        self,
        state_file: Path,
        environment: Mapping[str, str],
        mapping: LegacyLibraryMapping,
        *,
        discord_state_file: Path | None = None,
        history_file: Path | None = None,
        expected_revision: int | None = None,
        _fail_before_commit: bool = False,
        _fail_discord_write: bool = False,
    ) -> LegacyImportResult:
        """Single-read, transactional, self-verifying, recoverable legacy import."""
        bundle = self._load_bundle(
            state_file,
            environment,
            discord_state_file=discord_state_file,
            history_file=history_file,
        )
        source_hashes = dict(bundle.source_hashes)
        bundle_hash = hashlib.sha256(_canonical_json(source_hashes).encode("utf-8")).hexdigest()
        import_id = self._compute_import_id(bundle, mapping)

        # Validate library root path BEFORE entering SQLite transaction.
        raw_root = Path(mapping.comicforge_root)
        if not raw_root.is_absolute() or raw_root.is_symlink():
            raise ValueError("Library root must be an absolute non-symlink directory")
        resolved_root = raw_root.resolve(strict=True)
        if not resolved_root.is_dir() or resolved_root == Path(resolved_root.anchor):
            raise ValueError("Invalid library root directory")

        now = self.jobs.clock()
        valid_discord, malformed_discord = _extract_discord_events(bundle.discord_state)
        review_items: list[str] = []
        files = bundle.state.get("files", {})
        unverified_done = sum("done" in value for value in files.values())
        if unverified_done:
            review_items.append(
                f"{unverified_done} legacy completion records held unverified for revalidation"
            )
        if bundle.history_candidates_count:
            review_items.append(
                f"{bundle.history_candidates_count} legacy retention countdowns held for review"
            )
        if bundle.history_outbox_count:
            review_items.append(
                f"{bundle.history_outbox_count} legacy retention notification outbox entries "
                "held for review"
            )
        if bundle.history_pending_scan_libraries_count:
            review_items.append(
                f"{bundle.history_pending_scan_libraries_count} legacy pending Kavita library "
                "scans held for review"
            )
        if bundle.state.get("pending_scan", False):
            review_items.append("legacy_pending_scan_requires_manual_reconcile")
        if malformed_discord:
            review_items.append(f"{malformed_discord} malformed discord dedupe entries skipped")

        # Check if this exact bundle+mapping was already imported; if so, repair & re-verify!
        with self.jobs._connect() as db:
            existing = db.execute(
                "SELECT summary_json FROM legacy_migration_audit WHERE import_id=?", (import_id,)
            ).fetchone()
        if existing is not None:
            saved = json.loads(existing["summary_json"])
            # Repair incomplete Discord dedupe write if needed.
            if bundle.discord_state is not None:
                pre_ver = self._verify_bundle(bundle, mapping, import_id)
                if pre_ver.discord["missing"] > 0:
                    self._write_discord_state(
                        valid_discord, _fail_discord_write=_fail_discord_write
                    )
            verification = self._verify_bundle(
                bundle,
                mapping,
                import_id,
                history_inserted=saved.get("history_inserted", 0),
                history_exact_existing=saved.get("history_exact_existing", 0),
                history_dup_in_source=saved.get("history_dup_in_source", 0),
                history_conflicting_in_apply=saved.get("history_conflicting", 0),
                restorations_inserted=saved.get("restorations_inserted", 0),
                restorations_exact_existing=saved.get("restorations_exact_existing", 0),
                restorations_conflicting_in_apply=saved.get("restorations_conflicting", 0),
            )
            with self.jobs._connect() as db:
                db.execute(
                    "UPDATE legacy_migration_audit SET verification_status=? WHERE import_id=?",
                    (verification.overall_status, import_id),
                )
            discord_ok = (
                bundle.discord_state is not None
                and verification.discord["missing"] == 0
                and verification.discord["conflicting"] == 0
            )
            return LegacyImportResult(
                import_id=import_id,
                already_imported=True,
                source_hashes=source_hashes,
                settings_revision=saved["settings_revision"],
                unverified_done_held=saved["unverified_done_held"],
                pending_refreshes_held_for_review=saved["pending_refreshes_held_for_review"],
                pending_folders_held_for_review=saved["pending_folders_held_for_review"],
                history_records_imported=saved["history_records_imported"],
                history_candidates_held_for_review=saved["history_candidates_held_for_review"],
                discord_state_imported=discord_ok,
                unsupported_fields=tuple(saved["unsupported_fields"]),
                review_items=tuple(saved["review_items"]),
                verification=verification,
                backup_path=saved.get("backup_path"),
                backup_verified=bool(saved.get("backup_verified", False)),
            )

        # Back up existing target state BEFORE mutating SQLite or Discord dedupe state!
        backup_path, backup_verified = self._backup_target_state(import_id)

        history_inserted = 0
        history_exact_existing = 0
        history_dup_in_source = 0
        history_conflicting = 0
        restorations_inserted = 0
        restorations_exact_existing = 0
        restorations_conflicting = 0

        # Single atomic SQLite transaction: settings + libraries + deliveries + history + archives!
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            conflict = db.execute(
                "SELECT import_id FROM legacy_migration_audit WHERE source_bundle_hash=?",
                (bundle_hash,),
            ).fetchone()
            if conflict is not None:
                raise SettingsConflict(
                    "Conflicting legacy reimport: bundle already imported with different mapping"
                )

            row = db.execute("SELECT revision, data FROM settings WHERE singleton=1").fetchone()
            current_revision = row["revision"]
            if expected_revision is not None and current_revision != expected_revision:
                raise SettingsConflict("Settings revision changed before legacy import")

            cfg = RuntimeSettings.model_validate_json(row["data"])
            existing_libs = {
                r["id"]: Path(r["root"])
                for r in db.execute("SELECT id, root FROM libraries").fetchall()
            }
            if (
                mapping.library_id in existing_libs
                and existing_libs[mapping.library_id] != resolved_root
            ):
                raise SettingsConflict("Existing library root cannot be remapped during import")

            libraries = [lib for lib in cfg.libraries if lib.id != mapping.library_id]
            libraries.append(
                Library(
                    id=mapping.library_id,
                    root=str(resolved_root),
                    kapowarr_root=mapping.kapowarr_root,
                    kavita_root=mapping.kavita_root,
                )
            )
            numeric = bundle.proposed_numeric_settings
            updated_cfg = cfg.model_copy(
                update={
                    "libraries": libraries,
                    "settle_seconds": numeric.get("settle_seconds", cfg.settle_seconds),
                    "poll_seconds": numeric.get("poll_seconds", cfg.poll_seconds),
                    "reconcile_seconds": numeric.get("reconcile_seconds", cfg.reconcile_seconds),
                    "processing_mode": "preview",
                    "remove_cbr_source": False,
                    "retention": RetentionSettings(
                        mode="off",
                        minimum_age_days=cfg.retention.minimum_age_days,
                    ),
                    "kapowarr": Integration(
                        url=mapping.kapowarr_url or cfg.kapowarr.url,
                        enabled=bool(mapping.kapowarr_url or cfg.kapowarr.url),
                        confirmed_identity=mapping.kapowarr_confirmed_identity,
                    ),
                    "kavita": Integration(
                        url=mapping.kavita_url or cfg.kavita.url,
                        enabled=bool(mapping.kavita_url or cfg.kavita.url),
                        confirmed_identity=mapping.kavita_confirmed_identity,
                    ),
                }
            )
            validated_cfg = RuntimeSettings.model_validate(updated_cfg.model_dump())
            new_revision = current_revision + 1
            db.execute(
                "INSERT OR IGNORE INTO libraries(id, root) VALUES (?,?)",
                (mapping.library_id, str(resolved_root)),
            )
            db.execute(
                "UPDATE settings SET revision=?, data=? WHERE singleton=1",
                (new_revision, validated_cfg.model_dump_json()),
            )

            refreshes_held = 0
            for volume_id in bundle.state.get("pending_refresh", []):
                del_id = hashlib.sha256(
                    f"legacy:{import_id}:kapowarr:{volume_id}".encode()
                ).hexdigest()
                db.execute(
                    """INSERT OR IGNORE INTO external_deliveries (
                        id, adapter, library_id, target_key, job_id, endpoint_url,
                        confirmed_identity, settings_revision, state, attempts,
                        max_attempts, next_attempt_at, last_error, created, updated, accepted_at
                    ) VALUES (?,?,?,?,NULL,?,?,?,'review',0,5,?,'legacy_import_review',?,?,NULL)""",
                    (
                        del_id,
                        "kapowarr_refresh",
                        mapping.library_id,
                        str(volume_id),
                        validated_cfg.kapowarr.url or "http://unconfigured.invalid",
                        mapping.kapowarr_confirmed_identity,
                        new_revision,
                        now,
                        now,
                        now,
                    ),
                )
                refreshes_held += 1

            folders_held = 0
            for folder in bundle.state.get("pending_folders", []):
                del_id = hashlib.sha256(f"legacy:{import_id}:kavita:{folder}".encode()).hexdigest()
                db.execute(
                    """INSERT OR IGNORE INTO external_deliveries (
                        id, adapter, library_id, target_key, job_id, endpoint_url,
                        confirmed_identity, settings_revision, state, attempts,
                        max_attempts, next_attempt_at, last_error, created, updated, accepted_at
                    ) VALUES (?,?,?,?,NULL,?,?,?,'review',0,5,?,'legacy_import_review',?,?,NULL)""",
                    (
                        del_id,
                        "kavita_scan",
                        mapping.library_id,
                        folder,
                        validated_cfg.kavita.url or "http://unconfigured.invalid",
                        mapping.kavita_confirmed_identity,
                        new_revision,
                        now,
                        now,
                        now,
                    ),
                )
                folders_held += 1

            scope = self._effective_scope(bundle, mapping)
            seen_in_source: dict[str, dict[str, Any]] = {}
            for idx, raw_entry in enumerate(bundle.history_records):
                parsed = _extract_history_record(raw_entry)
                if parsed is None:
                    review_items.append(f"history_entry_{idx}_malformed_held_for_review")
                    continue
                rec_id = hashlib.sha256(
                    f"{scope}:{parsed['comicvine_volume_id']}:{parsed['comicvine_issue_id']}:{parsed['file_sha256']}".encode()
                ).hexdigest()
                arch_id = hashlib.sha256(f"{import_id}:hist:{idx}".encode()).hexdigest()

                if rec_id in seen_in_source:
                    prev = seen_in_source[rec_id]
                    if prev["raw_sha256"] == parsed["raw_sha256"]:
                        history_dup_in_source += 1
                    else:
                        history_conflicting += 1
                        review_items.append(f"history_entry_{idx}_conflicting_in_source")
                    continue
                seen_in_source[rec_id] = parsed

                existing_row = db.execute(
                    "SELECT * FROM retention_history WHERE id=?", (rec_id,)
                ).fetchone()
                if existing_row is not None:
                    if _rows_match(existing_row, parsed, scope):
                        history_exact_existing += 1
                    else:
                        history_conflicting += 1
                        review_items.append(f"history_entry_{idx}_conflicts_with_existing_row")
                        continue
                else:
                    exported_ts = (
                        parsed["exported_at"] if parsed["exported_at"] is not None else now
                    )
                    db.execute(
                        """INSERT INTO retention_history (
                            id, account_scope, comicvine_volume_id, comicvine_issue_id,
                            issue_number, file_sha256, library_id, relative_path,
                            kavita_series_id, kavita_chapter_id, sessions_json, exported_at,
                            deleted_at, restored_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            rec_id,
                            scope,
                            parsed["comicvine_volume_id"],
                            parsed["comicvine_issue_id"],
                            parsed["issue_number"],
                            parsed["file_sha256"],
                            mapping.library_id,
                            parsed["relative_path"],
                            parsed["kavita_series_id"],
                            parsed["kavita_chapter_id"],
                            parsed["sessions_json"],
                            exported_ts,
                            parsed["deleted_at"],
                            parsed["restored_at"],
                        ),
                    )
                    history_inserted += 1

                # Preserve complete original legacy record losslessly (all fields & timestamps).
                db.execute(
                    """INSERT OR IGNORE INTO legacy_history_archive VALUES (?,?,?,?,?,?,?)""",
                    (
                        arch_id,
                        import_id,
                        scope,
                        idx,
                        parsed["raw_sha256"],
                        parsed["raw_json"],
                        now,
                    ),
                )

            # Preserve legacy restoration records losslessly without synthesizing Kavita sessions.
            for idx, (rest_key, raw_rest) in enumerate(bundle.history_restorations):
                parsed_r = _extract_restoration_record(rest_key, raw_rest)
                if parsed_r is None:
                    review_items.append(f"restoration_entry_{idx}_malformed_held_for_review")
                    continue
                rest_id = hashlib.sha256(f"{import_id}:rest:{idx}".encode()).hexdigest()
                existing_rest = db.execute(
                    "SELECT raw_sha256, raw_json FROM legacy_restorations_archive WHERE id=?",
                    (rest_id,),
                ).fetchone()
                if existing_rest is not None:
                    if (
                        existing_rest["raw_sha256"] == parsed_r["raw_sha256"]
                        and existing_rest["raw_json"] == parsed_r["raw_json"]
                    ):
                        restorations_exact_existing += 1
                    else:
                        restorations_conflicting += 1
                        review_items.append(f"restoration_entry_{idx}_conflicting")
                else:
                    db.execute(
                        """INSERT INTO legacy_restorations_archive VALUES (?,?,?,?,?,?,?)""",
                        (
                            rest_id,
                            import_id,
                            scope,
                            idx,
                            parsed_r["raw_sha256"],
                            parsed_r["raw_json"],
                            now,
                        ),
                    )
                    restorations_inserted += 1

            if _fail_before_commit:
                raise RuntimeError("Simulated mid-transaction failure")

            summary = {
                "settings_revision": new_revision,
                "unverified_done_held": unverified_done,
                "pending_refreshes_held_for_review": refreshes_held,
                "pending_folders_held_for_review": folders_held,
                "history_records_imported": history_inserted,
                "history_inserted": history_inserted,
                "history_exact_existing": history_exact_existing,
                "history_dup_in_source": history_dup_in_source,
                "history_conflicting": history_conflicting,
                "restorations_inserted": restorations_inserted,
                "restorations_exact_existing": restorations_exact_existing,
                "restorations_conflicting": restorations_conflicting,
                "history_candidates_held_for_review": bundle.history_candidates_count,
                "discord_state_imported": False,
                "unsupported_fields": bundle.unsupported_fields,
                "review_items": review_items,
                "backup_path": backup_path,
                "backup_verified": backup_verified,
            }
            initial_status = "pending_discord" if bundle.discord_state is not None else "incomplete"
            db.execute(
                """INSERT INTO legacy_migration_audit (
                    import_id, source_bundle_hash, imported_at, source_hashes_json,
                    summary_json, verification_status, resolved_at, resolution_note
                ) VALUES (?,?,?,?,?,?,NULL,NULL)""",
                (
                    import_id,
                    bundle_hash,
                    now,
                    json.dumps(source_hashes, sort_keys=True),
                    json.dumps(summary),
                    initial_status,
                ),
            )

        # Write external Discord dedupe file atomically AFTER SQLite commit.
        # Failure leaves audit status='pending_discord' so identical retry repairs & verifies!
        discord_imported = False
        if bundle.discord_state is not None:
            discord_imported = self._write_discord_state(
                valid_discord, _fail_discord_write=_fail_discord_write
            )

        # Verify actual persisted destination rows + Discord dedupe file before declaring status.
        verification = self._verify_bundle(
            bundle,
            mapping,
            import_id,
            history_inserted=history_inserted,
            history_exact_existing=history_exact_existing,
            history_dup_in_source=history_dup_in_source,
            history_conflicting_in_apply=history_conflicting,
            restorations_inserted=restorations_inserted,
            restorations_exact_existing=restorations_exact_existing,
            restorations_conflicting_in_apply=restorations_conflicting,
        )
        discord_ok = (
            discord_imported
            and verification.discord["missing"] == 0
            and verification.discord["conflicting"] == 0
        )
        with self.jobs._connect() as db:
            summary["discord_state_imported"] = discord_ok
            db.execute(
                """UPDATE legacy_migration_audit
                SET verification_status=?, summary_json=?
                WHERE import_id=?""",
                (verification.overall_status, json.dumps(summary), import_id),
            )

        return LegacyImportResult(
            import_id=import_id,
            already_imported=False,
            source_hashes=source_hashes,
            settings_revision=new_revision,
            unverified_done_held=unverified_done,
            pending_refreshes_held_for_review=refreshes_held,
            pending_folders_held_for_review=folders_held,
            history_records_imported=history_inserted,
            history_candidates_held_for_review=bundle.history_candidates_count,
            discord_state_imported=discord_ok,
            unsupported_fields=tuple(bundle.unsupported_fields),
            review_items=tuple(review_items),
            verification=verification,
            backup_path=backup_path,
            backup_verified=backup_verified,
        )


def format_verification_summary(report: LegacyVerificationReport) -> str:
    """Concise, redacted operator-readable summary (no secrets or private reading rows)."""
    h = report.history
    r = report.restorations
    d = report.discord
    held = report.held_for_review
    return (
        f"Migration verification: {report.overall_status.upper()}\n"
        f"  History: source={report.source_counts['history_records']} "
        f"(sessions={report.source_counts['reading_sessions']}) | "
        f"verified={h['verified']} inserted={h['inserted']} exact_existing={h['exact_existing']} "
        f"dup={h['duplicate_in_source']} conflicting={h['conflicting']} "
        f"malformed={h['malformed']} missing={h['missing']}\n"
        f"  Restorations: source={report.source_counts['restorations']} | "
        f"verified={r['verified']} inserted={r['inserted']} "
        f"conflicting={r['conflicting']} malformed={r['malformed']} missing={r['missing']}\n"
        f"  Discord dedupe: expected={d['expected']} verified={d['verified']} "
        f"missing={d['missing']} conflicting={d['conflicting']} malformed={d['malformed']}\n"
        f"  Held for review: done={held['unverified_done']} candidates={held['candidates']} "
        f"outbox={held['notification_outbox']} scan_libs={held['pending_scan_libraries']} "
        f"refreshes={held['pending_refreshes']} folders={held['pending_folders']} "
        f"pending_scan={held['pending_scan']}"
    )


def result_to_dict(result: LegacyImportResult) -> dict[str, Any]:
    return asdict(result)
