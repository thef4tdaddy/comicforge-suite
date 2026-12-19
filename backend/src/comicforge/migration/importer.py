"""Transactional, single-read, fail-closed legacy Kapowarr-tagger importer (#70, #80)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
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

_SCHEMA_VERSION = 1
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


def _parse_history_artifact(data: Any) -> tuple[str | None, list[dict[str, Any]], int, int]:
    """Parse real legacy historical-log.json object shape (or legacy list fixture).

    Real retention.py writes an object with keys:
      schema, scope, candidates, records, restorations
    """
    if isinstance(data, dict):
        schema = data.get("schema")
        if schema is not None and schema != 1:
            raise ValueError("Unsupported legacy historical-log schema")
        scope = data.get("scope") if isinstance(data.get("scope"), str) else None
        records = data.get("records", [])
        candidates = data.get("candidates", {})
        restorations = data.get("restorations", [])
        if (
            not isinstance(records, list)
            or any(not isinstance(r, dict) for r in records)
            or not isinstance(candidates, dict)
            or not isinstance(restorations, list)
        ):
            raise ValueError("Invalid legacy historical-log.json object shape")
        return scope, records, len(candidates), len(restorations)
    if isinstance(data, list) and all(isinstance(r, dict) for r in data):
        return None, data, 0, 0
    raise ValueError("Invalid legacy historical-log.json")


def _extract_history_record(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize a legacy historical-log record (supporting real retention.py field names)."""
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
    if (
        not isinstance(sha, str)
        or not sha
        or type(cv_vol) is not int
        or cv_vol <= 0
        or type(cv_iss) is not int
        or cv_iss <= 0
        or issue_num is None
        or not isinstance(sessions, list)
    ):
        return None
    return {
        "file_sha256": sha,
        "comicvine_volume_id": cv_vol,
        "comicvine_issue_id": cv_iss,
        "issue_number": str(issue_num),
        "relative_path": str(entry.get("relative_path") or entry.get("file") or ""),
        "kavita_series_id": int(entry.get("kavita_series_id") or 0),
        "kavita_chapter_id": int(entry.get("kavita_chapter_id") or 0),
        "sessions": sessions,
        "deleted_at": entry.get("deleted_at")
        if isinstance(entry.get("deleted_at"), (int, float))
        else None,
        "restored_at": entry.get("restored_at")
        if isinstance(entry.get("restored_at"), (int, float))
        else None,
    }


@dataclass(frozen=True)
class _LoadedBundle:
    state: dict[str, Any]
    discord_state: dict[str, Any] | None
    history_scope: str | None
    history_records: list[dict[str, Any]]
    history_candidates_count: int
    history_restorations_count: int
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
    rollback_limitations: str = ROLLBACK_LIMITATIONS


class LegacyMigrationImporter:
    """Single-read, transactional, idempotent legacy Kapowarr-tagger importer."""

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
            db.execute("INSERT OR IGNORE INTO legacy_migration_schema VALUES (1,?)", (1,))
            if (
                db.execute("SELECT version FROM legacy_migration_schema").fetchone()[0]
                != _SCHEMA_VERSION
            ):
                raise ValueError("Unsupported legacy migration schema")
            db.execute("""CREATE TABLE IF NOT EXISTS legacy_migration_audit (
                import_id TEXT PRIMARY KEY,
                source_bundle_hash TEXT NOT NULL DEFAULT '',
                imported_at REAL NOT NULL,
                source_hashes_json TEXT NOT NULL,
                summary_json TEXT NOT NULL
            )""")
            cols = {
                row[1] for row in db.execute("PRAGMA table_info(legacy_migration_audit)").fetchall()
            }
            if "source_bundle_hash" not in cols:
                db.execute(
                    """ALTER TABLE legacy_migration_audit
                    ADD COLUMN source_bundle_hash TEXT NOT NULL DEFAULT ''"""
                )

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
        history_restorations_count = 0
        if history_file is not None:
            hist_data, hist_hash = _read_regular_json(history_file)
            (
                history_scope,
                history_records,
                history_candidates_count,
                history_restorations_count,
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
            history_restorations_count=history_restorations_count,
            source_hashes=hashes,
            proposed_numeric_settings=proposed_numeric,
            invalid_numeric_settings=invalid_numeric,
            unsupported_fields=unsupported,
        )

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
        discord_events = (
            len(bundle.discord_state.get("events", {}))
            if bundle.discord_state and isinstance(bundle.discord_state.get("events"), dict)
            else 0
        )
        return {
            "schema_version": 1,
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
            "discord_dedupe_entries": discord_events,
            "history_records_found": len(bundle.history_records),
            "history_candidates_found": bundle.history_candidates_count,
            "history_restorations_found": bundle.history_restorations_count,
            "unsupported_fields": bundle.unsupported_fields,
            "rollback_limitations": ROLLBACK_LIMITATIONS,
        }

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
    ) -> LegacyImportResult:
        """Single-read, single-SQLite-transaction legacy import enforcing safe defaults."""
        bundle = self._load_bundle(
            state_file,
            environment,
            discord_state_file=discord_state_file,
            history_file=history_file,
        )
        source_hashes = dict(bundle.source_hashes)
        bundle_hash = hashlib.sha256(
            json.dumps(source_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        # Nonsecret reviewed scope binds exact source bytes + mapping + nonsecret numeric config.
        reviewed_scope = {
            "source_hashes": source_hashes,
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
        import_id = hashlib.sha256(
            json.dumps(reviewed_scope, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        # Validate library root path BEFORE entering SQLite transaction.
        raw_root = Path(mapping.comicforge_root)
        if not raw_root.is_absolute() or raw_root.is_symlink():
            raise ValueError("Library root must be an absolute non-symlink directory")
        resolved_root = raw_root.resolve(strict=True)
        if not resolved_root.is_dir() or resolved_root == Path(resolved_root.anchor):
            raise ValueError("Invalid library root directory")

        now = self.jobs.clock()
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
        if bundle.state.get("pending_scan", False):
            review_items.append("legacy_pending_scan_requires_manual_reconcile")

        # Single atomic SQLite transaction: settings + libraries + deliveries + history + audit!
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT summary_json FROM legacy_migration_audit WHERE import_id=?", (import_id,)
            ).fetchone()
            if existing is not None:
                saved = json.loads(existing["summary_json"])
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
                    discord_state_imported=saved["discord_state_imported"],
                    unsupported_fields=tuple(saved["unsupported_fields"]),
                    review_items=tuple(saved["review_items"]),
                )

            # Reject conflicting reimport of the same source bundle with a different mapping/scope.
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
            # Re-validate full RuntimeSettings (overlapping roots, URL rules, etc.).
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

            history_imported = 0
            if bundle.history_records:
                # Preserve exact legacy scope hash if present; never guess an account identity.
                fallback_scope = (
                    f"legacy-unscoped:{mapping.kavita_url}:"
                    f"{mapping.kavita_confirmed_identity or ''}"
                )
                scope = bundle.history_scope or hashlib.sha256(fallback_scope.encode()).hexdigest()
                for idx, raw_entry in enumerate(bundle.history_records):
                    parsed = _extract_history_record(raw_entry)
                    if parsed is None:
                        review_items.append(f"history_entry_{idx}_malformed_held_for_review")
                        continue
                    rec_id = hashlib.sha256(
                        f"{scope}:{parsed['comicvine_volume_id']}:{parsed['comicvine_issue_id']}:{parsed['file_sha256']}".encode()
                    ).hexdigest()
                    db.execute(
                        """INSERT OR IGNORE INTO retention_history (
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
                            json.dumps(parsed["sessions"], sort_keys=True),
                            now,
                            parsed["deleted_at"],
                            parsed["restored_at"],
                        ),
                    )
                    history_imported += 1

            if _fail_before_commit:
                raise RuntimeError("Simulated mid-transaction failure")

            discord_imported = False
            summary = {
                "settings_revision": new_revision,
                "unverified_done_held": unverified_done,
                "pending_refreshes_held_for_review": refreshes_held,
                "pending_folders_held_for_review": folders_held,
                "history_records_imported": history_imported,
                "history_candidates_held_for_review": bundle.history_candidates_count,
                "discord_state_imported": bundle.discord_state is not None,
                "unsupported_fields": bundle.unsupported_fields,
                "review_items": review_items,
            }
            db.execute(
                "INSERT INTO legacy_migration_audit VALUES (?,?,?,?,?)",
                (
                    import_id,
                    bundle_hash,
                    now,
                    json.dumps(source_hashes, sort_keys=True),
                    json.dumps(summary),
                ),
            )

        # Write external Discord dedupe file atomically only AFTER SQLite transaction committed.
        if bundle.discord_state is not None:
            notifier = DiscordNotifier(self.jobs.directory)
            with notifier._state_transaction():
                merged = dict(notifier.state)
                if isinstance(bundle.discord_state.get("events"), dict):
                    events = dict(merged.get("events", {}))
                    events.update(
                        {
                            str(k): str(v)
                            for k, v in bundle.discord_state["events"].items()
                            if isinstance(k, str) and isinstance(v, str)
                        }
                    )
                    merged["events"] = events
                notifier._save_state(merged)
            discord_imported = True

        return LegacyImportResult(
            import_id=import_id,
            already_imported=False,
            source_hashes=source_hashes,
            settings_revision=new_revision,
            unverified_done_held=unverified_done,
            pending_refreshes_held_for_review=refreshes_held,
            pending_folders_held_for_review=folders_held,
            history_records_imported=history_imported,
            history_candidates_held_for_review=bundle.history_candidates_count,
            discord_state_imported=discord_imported,
            unsupported_fields=tuple(bundle.unsupported_fields),
            review_items=tuple(review_items),
        )
