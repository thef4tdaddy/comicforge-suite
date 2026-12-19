"""Transactional, idempotent, fail-closed legacy Kapowarr-tagger migration importer."""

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
    SettingsStore,
    SettingsUpdate,
)
from comicforge.integrations.delivery import ExternalDeliveryService
from comicforge.migration.legacy import MAX_STATE_BYTES, _read_state, preview_legacy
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


def _read_optional_json(path: Path | None) -> tuple[Any, str] | None:
    if path is None:
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STATE_BYTES:
            raise ValueError(f"Unsupported legacy file: {path.name}")
        raw = stream.read(MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            raise ValueError(f"Oversized legacy file: {path.name}")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError(f"Invalid JSON in legacy file: {path.name}") from None
    return data, hashlib.sha256(raw).hexdigest()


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
    discord_state_imported: bool
    unsupported_fields: tuple[str, ...]
    review_items: tuple[str, ...]
    rollback_limitations: str = ROLLBACK_LIMITATIONS


class LegacyMigrationImporter:
    """Preview and transactionally import sanitized legacy Kapowarr-tagger state."""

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
                imported_at REAL NOT NULL,
                source_hashes_json TEXT NOT NULL,
                summary_json TEXT NOT NULL
            )""")

    def preview(
        self,
        state_file: Path,
        environment: Mapping[str, str],
        *,
        discord_state_file: Path | None = None,
        history_file: Path | None = None,
    ) -> dict[str, Any]:
        """Read-only preview of counts, unsupported fields, and source file hashes."""
        base = preview_legacy(state_file, environment)
        hashes = {"state": base["state_sha256"]}
        discord_count = 0
        if discord_state_file is not None:
            data, digest = _read_optional_json(discord_state_file)  # type: ignore[misc]
            if not isinstance(data, dict):
                raise ValueError("Invalid legacy discord-state.json")
            hashes["discord_state"] = digest
            discord_count = (
                len(data.get("events", {})) if isinstance(data.get("events"), dict) else 0
            )

        history_count = 0
        if history_file is not None:
            data, digest = _read_optional_json(history_file)  # type: ignore[misc]
            if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                raise ValueError("Invalid legacy historical-log.json")
            hashes["history"] = digest
            history_count = len(data)

        unsupported = sorted(key for key in environment if key not in _KNOWN_ENV_KEYS)
        return {
            **base,
            "source_hashes": hashes,
            "discord_dedupe_entries": discord_count,
            "history_records_found": history_count,
            "unsupported_fields": unsupported,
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
    ) -> LegacyImportResult:
        """Transactionally import validated legacy config and state without replaying writes."""
        preview = self.preview(
            state_file,
            environment,
            discord_state_file=discord_state_file,
            history_file=history_file,
        )
        source_hashes = dict(preview["source_hashes"])
        import_id = hashlib.sha256(
            json.dumps(
                {"hashes": source_hashes, "library": mapping.library_id},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        # Idempotent retry: return existing audit record without duplicating rows.
        with self.jobs._connect() as db:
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
                discord_state_imported=saved["discord_state_imported"],
                unsupported_fields=tuple(saved["unsupported_fields"]),
                review_items=tuple(saved["review_items"]),
            )

        state, _ = _read_state(state_file)
        snap = self.settings.snapshot()
        cfg = RuntimeSettings.model_validate(snap["settings"])

        numeric = preview["proposed_numeric_settings"]
        libraries = [lib for lib in cfg.libraries if lib.id != mapping.library_id]
        libraries.append(
            Library(
                id=mapping.library_id,
                root=str(mapping.comicforge_root),
                kapowarr_root=mapping.kapowarr_root,
                kavita_root=mapping.kavita_root,
            )
        )

        # ALWAYS force safe non-destructive defaults regardless of legacy flags!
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
        saved_snap = self.settings.update(
            SettingsUpdate(revision=snap["revision"], settings=updated_cfg)
        )

        now = self.jobs.clock()
        review_items: list[str] = []
        unverified_done = preview["legacy_done_records_not_trusted"]
        if unverified_done:
            review_items.append(
                f"{unverified_done} legacy completion records held unverified for revalidation"
            )

        refreshes_held = 0
        folders_held = 0
        history_imported = 0

        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")

            # Hold legacy pending refreshes in 'review' (never blindly replay).
            for volume_id in state.get("pending_refresh", []):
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
                        updated_cfg.kapowarr.url or "http://unconfigured.invalid",
                        mapping.kapowarr_confirmed_identity,
                        saved_snap["revision"],
                        now,
                        now,
                        now,
                    ),
                )
                refreshes_held += 1

            # Hold legacy pending folders in 'review' (never blindly replay).
            for folder in state.get("pending_folders", []):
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
                        updated_cfg.kavita.url or "http://unconfigured.invalid",
                        mapping.kavita_confirmed_identity,
                        saved_snap["revision"],
                        now,
                        now,
                        now,
                    ),
                )
                folders_held += 1

            # Import validated reading history records scoped to legacy review identity.
            if history_file is not None:
                hist_data, _ = _read_optional_json(history_file)  # type: ignore[misc]
                scope_raw = f"legacy:{mapping.kavita_url}:{mapping.kavita_confirmed_identity or ''}"
                scope = hashlib.sha256(scope_raw.encode()).hexdigest()
                for idx, entry in enumerate(hist_data):
                    cv_id = entry.get("comicvine_volume_id")
                    issue_num = entry.get("issue_number")
                    digest = entry.get("file_sha256")
                    if (
                        type(cv_id) is not int
                        or not isinstance(issue_num, str)
                        or not isinstance(digest, str)
                    ):
                        review_items.append(f"history_entry_{idx}_malformed_held_for_review")
                        continue
                    rec_id = hashlib.sha256(
                        f"{scope}:{cv_id}:{issue_num}:{digest}".encode()
                    ).hexdigest()
                    db.execute(
                        """INSERT OR IGNORE INTO retention_history (
                            id, account_scope, comicvine_volume_id, issue_number, file_sha256,
                            library_id, relative_path, kavita_series_id, kavita_chapter_id,
                            sessions_json, exported_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            rec_id,
                            scope,
                            cv_id,
                            issue_num,
                            digest,
                            mapping.library_id,
                            str(entry.get("relative_path", "")),
                            int(entry.get("kavita_series_id", 0)),
                            int(entry.get("kavita_chapter_id", 0)),
                            json.dumps(entry.get("sessions", []), sort_keys=True),
                            now,
                        ),
                    )
                    history_imported += 1

            # Import Discord dedupe state if provided (no secrets persisted).
            discord_imported = False
            if discord_state_file is not None:
                disc_data, _ = _read_optional_json(discord_state_file)  # type: ignore[misc]
                notifier = DiscordNotifier(self.jobs.directory)
                with notifier._state_transaction():
                    merged = dict(notifier.state)
                    if isinstance(disc_data.get("events"), dict):
                        events = dict(merged.get("events", {}))
                        events.update(
                            {
                                str(k): str(v)
                                for k, v in disc_data["events"].items()
                                if isinstance(k, str) and isinstance(v, str)
                            }
                        )
                        merged["events"] = events
                    notifier._save_state(merged)
                discord_imported = True

            if preview["legacy_pending_scan_needs_expansion"]:
                review_items.append("legacy_pending_scan_requires_manual_reconcile")

            summary = {
                "settings_revision": saved_snap["revision"],
                "unverified_done_held": unverified_done,
                "pending_refreshes_held_for_review": refreshes_held,
                "pending_folders_held_for_review": folders_held,
                "history_records_imported": history_imported,
                "discord_state_imported": discord_imported,
                "unsupported_fields": preview["unsupported_fields"],
                "review_items": review_items,
            }
            db.execute(
                "INSERT INTO legacy_migration_audit VALUES (?,?,?,?)",
                (import_id, now, json.dumps(source_hashes, sort_keys=True), json.dumps(summary)),
            )

        return LegacyImportResult(
            import_id=import_id,
            already_imported=False,
            source_hashes=source_hashes,
            settings_revision=saved_snap["revision"],
            unverified_done_held=unverified_done,
            pending_refreshes_held_for_review=refreshes_held,
            pending_folders_held_for_review=folders_held,
            history_records_imported=history_imported,
            discord_state_imported=discord_imported,
            unsupported_fields=tuple(preview["unsupported_fields"]),
            review_items=tuple(review_items),
        )
