"""Opt-in retention preview, verified deletion, and exact-match restoration (#67, #68, #81)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from comicforge.core import archive
from comicforge.core.jobs import JobStore
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.notifications.forgetag import retention_embed
from comicforge.core.settings import SettingsStore
from comicforge.integrations.delivery import ExternalDeliveryService
from comicforge.integrations.kapowarr import KapowarrAPIError, KapowarrClient
from comicforge.integrations.kavita import KavitaClient, KavitaError

_SCHEMA_VERSION = 2
_THREE_DAYS = 3 * 86400


class RetentionError(RuntimeError):
    """Credential-safe retention diagnostic."""


def _account_scope(url: str, api_key: str, confirmed_identity: str | None) -> str:
    raw = f"{url.rstrip('/')}\n{api_key}\n{confirmed_identity or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_completed(chapter: Mapping[str, Any]) -> bool:
    pages = chapter.get("pages")
    read = chapter.get("pagesRead")
    return type(pages) is int and type(read) is int and pages > 0 and read >= pages


def _candidate_key(library_id: str, relative_path: str) -> str:
    return hashlib.sha256(f"{library_id}\0{relative_path}".encode("utf-8")).hexdigest()


def _safe_library_file(library_root: Path, relative_path: str) -> Path | None:
    """Contain path inside library_root and reject any symlink component BEFORE resolve()."""
    if not isinstance(relative_path, str) or not relative_path.strip():
        return None
    rel = Path(relative_path)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts:
        return None
    if library_root.is_symlink():
        return None
    current = library_root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return None
    try:
        resolved_root = library_root.resolve(strict=True)
        resolved_file = current.resolve(strict=True)
    except OSError:
        return None
    if not resolved_file.is_relative_to(resolved_root) or not resolved_file.is_file():
        return None
    return resolved_file


@dataclass(frozen=True)
class ConfirmedRetentionMapping:
    """One-to-one confirmed mapping between local file, Kapowarr, ComicVine, and Kavita."""

    library_id: str
    relative_path: str
    kapowarr_volume_id: int
    kapowarr_issue_id: int
    kapowarr_file_id: int
    comicvine_volume_id: int
    comicvine_issue_id: int
    issue_number: str
    kavita_series_id: int
    kavita_chapter_id: int

    def __post_init__(self) -> None:
        for field_name in (
            "kapowarr_volume_id",
            "kapowarr_issue_id",
            "kapowarr_file_id",
            "comicvine_volume_id",
            "comicvine_issue_id",
            "kavita_series_id",
            "kavita_chapter_id",
        ):
            val = getattr(self, field_name)
            if type(val) is not int or val <= 0:
                raise ValueError(f"Invalid positive integer for {field_name}")


@dataclass(frozen=True)
class RetentionCycleReport:
    status: str  # off | completed | failed
    mode: str
    countdowns: tuple[dict[str, Any], ...] = ()
    eligible_preview: tuple[dict[str, Any], ...] = ()
    reimport_candidates: tuple[dict[str, Any], ...] = ()
    cancelled: tuple[dict[str, Any], ...] = ()
    review: tuple[dict[str, Any], ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class RetentionWriteReport:
    status: str  # completed | failed
    deleted: tuple[dict[str, Any], ...] = ()
    restored: tuple[dict[str, Any], ...] = ()
    cancelled: tuple[dict[str, Any], ...] = ()
    review: tuple[dict[str, Any], ...] = ()
    preserved_partial_reread: tuple[dict[str, Any], ...] = ()
    error: str | None = None


class RetentionService:
    """Fail-closed opt-in retention preview, verified deletion, and exact-match restoration."""

    def __init__(
        self,
        jobs: JobStore,
        settings: SettingsStore,
        *,
        kavita_factory: Callable[[str, str], KavitaClient] | None = None,
        kapowarr_factory: Callable[[str, str], KapowarrClient] | None = None,
        deliveries: ExternalDeliveryService | None = None,
        notifier_factory: Callable[[str | None], DiscordNotifier] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.jobs = jobs
        self.settings = settings
        self._kavita_factory = kavita_factory or (lambda url, key: KavitaClient(url, key))
        self._kapowarr_factory = kapowarr_factory or (lambda url, key: KapowarrClient(url, key))
        self._deliveries = deliveries
        self._notifier_factory = notifier_factory
        self._clock = clock or jobs.clock

        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS retention_schema (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                version INTEGER NOT NULL
            )""")
            row = db.execute("SELECT version FROM retention_schema").fetchone()
            if row is None:
                db.execute("INSERT INTO retention_schema VALUES (1,?)", (_SCHEMA_VERSION,))
                self._create_tables(db)
            elif row[0] == 1:
                db.execute("ALTER TABLE retention_candidates ADD COLUMN comicvine_issue_id INTEGER")
                db.execute("ALTER TABLE retention_history ADD COLUMN comicvine_issue_id INTEGER")
                db.execute(
                    "UPDATE retention_schema SET version=? WHERE singleton=1", (_SCHEMA_VERSION,)
                )
            elif row[0] != _SCHEMA_VERSION:
                raise ValueError("Unsupported retention schema")

    @staticmethod
    def _create_tables(db) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS retention_candidates (
            candidate_key TEXT PRIMARY KEY,
            account_scope TEXT NOT NULL,
            library_id TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            kapowarr_volume_id INTEGER NOT NULL,
            kapowarr_issue_id INTEGER NOT NULL,
            kapowarr_file_id INTEGER NOT NULL,
            comicvine_volume_id INTEGER NOT NULL,
            comicvine_issue_id INTEGER NOT NULL,
            issue_number TEXT NOT NULL,
            kavita_series_id INTEGER NOT NULL,
            kavita_chapter_id INTEGER NOT NULL,
            file_sha256 TEXT NOT NULL,
            first_completed_at REAL NOT NULL,
            due_at REAL NOT NULL,
            status TEXT NOT NULL,
            reason TEXT,
            updated REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS retention_history (
            id TEXT PRIMARY KEY,
            account_scope TEXT NOT NULL,
            comicvine_volume_id INTEGER NOT NULL,
            comicvine_issue_id INTEGER NOT NULL,
            issue_number TEXT NOT NULL,
            file_sha256 TEXT NOT NULL,
            library_id TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            kavita_series_id INTEGER NOT NULL,
            kavita_chapter_id INTEGER NOT NULL,
            sessions_json TEXT NOT NULL,
            exported_at REAL NOT NULL,
            deleted_at REAL,
            restored_at REAL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS retention_notices (
            dedupe_key TEXT PRIMARY KEY,
            sent_at REAL NOT NULL
        )""")

    @staticmethod
    def _detect_duplicates(
        mappings: list[ConfirmedRetentionMapping],
    ) -> set[str]:
        """Identify any duplicate file, chapter, or Kapowarr file associations."""
        path_counts: dict[str, int] = {}
        chapter_counts: dict[int, int] = {}
        file_id_counts: dict[int, int] = {}
        for m in mappings:
            key = _candidate_key(m.library_id, m.relative_path)
            path_counts[key] = path_counts.get(key, 0) + 1
            chapter_counts[m.kavita_chapter_id] = chapter_counts.get(m.kavita_chapter_id, 0) + 1
            file_id_counts[m.kapowarr_file_id] = file_id_counts.get(m.kapowarr_file_id, 0) + 1
        dupes: set[str] = set()
        for m in mappings:
            key = _candidate_key(m.library_id, m.relative_path)
            if (
                path_counts[key] > 1
                or chapter_counts[m.kavita_chapter_id] > 1
                or file_id_counts[m.kapowarr_file_id] > 1
            ):
                dupes.add(key)
        return dupes

    def _has_incomplete_migration(self) -> bool:
        with self.jobs._connect() as db:
            has_audit = db.execute(
                """SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='legacy_migration_audit'"""
            ).fetchone()
            if has_audit is None:
                return False
            cols = {
                r[1] for r in db.execute("PRAGMA table_info(legacy_migration_audit)").fetchall()
            }
            if "verification_status" not in cols:
                return False
            return (
                db.execute(
                    """SELECT 1 FROM legacy_migration_audit
                    WHERE verification_status != 'verified' AND resolved_at IS NULL LIMIT 1"""
                ).fetchone()
                is not None
            )

    def preview_cycle(
        self,
        mappings: list[ConfirmedRetentionMapping],
    ) -> RetentionCycleReport:
        """Evaluate retention eligibility in read-only preview mode; fail closed on missing Keep."""
        cycle = self.settings.cycle_snapshot()
        cfg = cycle.settings
        ret = cfg["retention"]
        mode = ret["mode"]
        if mode == "off":
            return RetentionCycleReport(status="off", mode="off")
        if self._has_incomplete_migration():
            return RetentionCycleReport(
                status="failed", mode=mode, error="incomplete_legacy_migration"
            )

        # Mandatory valid Keep reading list (fail closed — never treat unset as empty set).
        if ret.get("keep_list_id") is None:
            return RetentionCycleReport(
                status="failed", mode=mode, error="keep_list_not_configured"
            )

        kav_cfg = cfg["kavita"]
        api_key_secret = cycle.credentials.get("kavita_api_key")
        api_key = api_key_secret.get_secret_value() if api_key_secret else None
        if not kav_cfg["enabled"] or not kav_cfg["url"] or not api_key:
            return RetentionCycleReport(status="failed", mode=mode, error="kavita_not_configured")

        scope = _account_scope(kav_cfg["url"], api_key, kav_cfg["confirmed_identity"])
        client = self._kavita_factory(kav_cfg["url"], api_key)

        try:
            keep_ids = client.keep(ret["keep_list_id"])
            if not isinstance(keep_ids, set):
                raise RetentionError("Invalid Keep list")
            inventory = client.inventory()
            if not isinstance(inventory, list):
                raise RetentionError("Invalid Kavita inventory")
        except (KavitaError, RetentionError, OSError, RuntimeError, ValueError):
            return RetentionCycleReport(status="failed", mode=mode, error="kavita_data_unavailable")

        chapters_by_id: dict[int, dict[str, Any]] = {}
        for entry in inventory:
            chapter = entry.get("chapter") if isinstance(entry, dict) else None
            if isinstance(chapter, dict) and isinstance(chapter.get("id"), int):
                chapters_by_id[chapter["id"]] = chapter

        now = self._clock()
        min_age_seconds = ret["minimum_age_days"] * 86400
        cap = ret["max_deletions_per_cycle"]
        libraries = {lib["id"]: Path(lib["root"]) for lib in cfg["libraries"]}
        duplicate_keys = self._detect_duplicates(mappings)

        countdowns: list[dict[str, Any]] = []
        eligible_preview: list[dict[str, Any]] = []
        reimport_candidates: list[dict[str, Any]] = []
        cancelled: list[dict[str, Any]] = []
        review: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for mapping in mappings:
            key = _candidate_key(mapping.library_id, mapping.relative_path)
            seen_keys.add(key)

            if key in duplicate_keys:
                self._cancel_if_present(key, "duplicate_mapping", now, cancelled)
                review.append(
                    {
                        "candidate_key": key,
                        "relative_path": mapping.relative_path,
                        "reason": "duplicate_mapping",
                    }
                )
                continue

            lib_root = libraries.get(mapping.library_id)
            if lib_root is None:
                self._cancel_if_present(key, "unknown_library", now, cancelled)
                continue

            file_path = _safe_library_file(lib_root, mapping.relative_path)
            if file_path is None:
                self._cancel_if_present(key, "file_missing_or_unsafe", now, cancelled)
                continue

            if self._has_pending_work(mapping.library_id, mapping.relative_path):
                self._cancel_if_present(key, "pending_tagging_or_review", now, cancelled)
                continue

            chapter = chapters_by_id.get(mapping.kavita_chapter_id)
            if chapter is None:
                self._cancel_if_present(key, "chapter_missing", now, cancelled)
                continue

            file_digest = archive.sha256(file_path)

            if mapping.kavita_chapter_id in keep_ids:
                self._cancel_if_present(key, "protected_by_keep_list", now, cancelled)
                continue

            if not _is_completed(chapter):
                self._cancel_if_present(key, "chapter_not_completed", now, cancelled)
                if self._has_matching_history(
                    scope,
                    mapping.comicvine_volume_id,
                    mapping.comicvine_issue_id,
                    file_digest,
                ):
                    reimport_candidates.append(
                        {
                            "library_id": mapping.library_id,
                            "relative_path": mapping.relative_path,
                            "comicvine_volume_id": mapping.comicvine_volume_id,
                            "comicvine_issue_id": mapping.comicvine_issue_id,
                            "issue_number": mapping.issue_number,
                            "file_sha256": file_digest,
                            "kavita_series_id": mapping.kavita_series_id,
                            "kavita_chapter_id": mapping.kavita_chapter_id,
                            "status": "reimport_candidate",
                        }
                    )
                continue

            existing = self._get_candidate(key)
            if (
                existing is not None
                and existing["account_scope"] == scope
                and existing["file_sha256"] == file_digest
                and existing["comicvine_volume_id"] == mapping.comicvine_volume_id
                and existing["comicvine_issue_id"] == mapping.comicvine_issue_id
                and existing["status"] in ("countdown", "eligible_preview")
            ):
                first_completed = existing["first_completed_at"]
                due_at = first_completed + min_age_seconds
            else:
                if existing is not None and existing["status"] in ("countdown", "eligible_preview"):
                    cancelled.append(
                        {
                            "candidate_key": key,
                            "relative_path": mapping.relative_path,
                            "reason": "identity_or_hash_changed",
                        }
                    )
                first_completed = now
                due_at = now + min_age_seconds

            try:
                sessions = client.history(mapping.kavita_series_id)
                if not isinstance(sessions, list):
                    raise RetentionError("Invalid history response")
                self._record_history(scope, mapping, file_digest, sessions, now)
            except (KavitaError, RetentionError, OSError, RuntimeError, ValueError):
                self._cancel_if_present(key, "history_export_failed", now, cancelled)
                continue

            is_due = now >= due_at and len(eligible_preview) < cap
            status = "eligible_preview" if is_due else "countdown"
            self._upsert_candidate(
                key, scope, mapping, file_digest, first_completed, due_at, status, None, now
            )

            record = {
                "candidate_key": key,
                "library_id": mapping.library_id,
                "relative_path": mapping.relative_path,
                "comicvine_volume_id": mapping.comicvine_volume_id,
                "comicvine_issue_id": mapping.comicvine_issue_id,
                "issue_number": mapping.issue_number,
                "file_sha256": file_digest,
                "first_completed_at": first_completed,
                "due_at": due_at,
                "status": status,
            }
            if is_due:
                eligible_preview.append(record)
            else:
                countdowns.append(record)
                remaining_days = max(0, int((due_at - now + 86399) // 86400))
                if first_completed == now:
                    self._notify_milestone(
                        f"countdown:{key}:{int(due_at)}",
                        "countdown_started",
                        mapping.relative_path,
                        int(due_at),
                        remaining_days,
                        preview=True,
                        now=now,
                    )
                elif 0 < (due_at - now) <= _THREE_DAYS:
                    self._notify_milestone(
                        f"three_days:{key}:{int(due_at)}",
                        "three_days",
                        mapping.relative_path,
                        int(due_at),
                        remaining_days,
                        preview=True,
                        now=now,
                    )

        for active_key in self._active_candidate_keys(scope):
            if active_key not in seen_keys:
                self._cancel_if_present(active_key, "mapping_removed", now, cancelled)

        return RetentionCycleReport(
            status="completed",
            mode="preview",
            countdowns=tuple(countdowns),
            eligible_preview=tuple(eligible_preview),
            reimport_candidates=tuple(reimport_candidates),
            cancelled=tuple(cancelled),
            review=tuple(review),
        )

    def write_cycle(
        self,
        mappings: list[ConfirmedRetentionMapping],
        *,
        authorized: bool = False,
    ) -> RetentionWriteReport:
        """Execute verified retention deletions and exact-match reimport restorations."""
        cycle = self.settings.cycle_snapshot()
        cfg = cycle.settings
        ret = cfg["retention"]
        if authorized is not True or cfg["processing_mode"] != "write" or ret["mode"] != "write":
            raise PermissionError(
                "Retention writes require authorization, write mode, and retention write mode"
            )
        if self._has_incomplete_migration():
            return RetentionWriteReport(status="failed", error="incomplete_legacy_migration")
        if ret.get("keep_list_id") is None:
            return RetentionWriteReport(status="failed", error="keep_list_not_configured")

        kav_cfg = cfg["kavita"]
        kap_cfg = cfg["kapowarr"]
        kav_key_secret = cycle.credentials.get("kavita_api_key")
        kap_key_secret = cycle.credentials.get("kapowarr_api_key")
        kav_key = kav_key_secret.get_secret_value() if kav_key_secret else None
        kap_key = kap_key_secret.get_secret_value() if kap_key_secret else None
        if (
            not kav_cfg["enabled"]
            or not kav_cfg["url"]
            or not kav_key
            or not kap_cfg["enabled"]
            or not kap_cfg["url"]
            or not kap_key
        ):
            return RetentionWriteReport(status="failed", error="integrations_not_configured")

        preview = self.preview_cycle(mappings)
        if preview.status != "completed":
            return RetentionWriteReport(status="failed", error=preview.error or "preview_failed")

        scope = _account_scope(kav_cfg["url"], kav_key, kav_cfg["confirmed_identity"])
        kavita = self._kavita_factory(kav_cfg["url"], kav_key)
        kapowarr = self._kapowarr_factory(kap_cfg["url"], kap_key)
        libraries = {lib["id"]: Path(lib["root"]) for lib in cfg["libraries"]}
        mapping_by_key = {_candidate_key(m.library_id, m.relative_path): m for m in mappings}
        duplicate_keys = self._detect_duplicates(mappings)

        deleted: list[dict[str, Any]] = []
        restored: list[dict[str, Any]] = []
        cancelled: list[dict[str, Any]] = list(preview.cancelled)
        review: list[dict[str, Any]] = list(preview.review)
        preserved_partial: list[dict[str, Any]] = []
        now = self._clock()
        cap = ret["max_deletions_per_cycle"]

        for candidate in preview.eligible_preview:
            if len(deleted) >= cap:
                break
            key = candidate["candidate_key"]
            if key in duplicate_keys:
                continue
            mapping = mapping_by_key.get(key)
            if mapping is None:
                continue
            lib_root = libraries.get(mapping.library_id)
            if lib_root is None:
                continue
            file_path = _safe_library_file(lib_root, mapping.relative_path)
            if file_path is None:
                self._cancel_if_present(key, "file_missing_or_unsafe", now, cancelled)
                continue

            # Coordinate shared per-file writer lock before checking/mutating.
            lock_dir = archive._state_dir(self.jobs.archive_state, lib_root.resolve())
            with archive._writer_lock(file_path, lock_dir):
                # Pre-unmonitor rechecks: Keep, completion, SHA-256, pending jobs, history.
                try:
                    live_keep = kavita.keep(ret["keep_list_id"])
                    live_chapter = kavita.chapter(mapping.kavita_chapter_id)
                except (KavitaError, OSError, RuntimeError, ValueError):
                    review.append({"candidate_key": key, "reason": "pre_delete_recheck_failed"})
                    continue

                if mapping.kavita_chapter_id in live_keep:
                    self._cancel_if_present(key, "protected_by_keep_list_recheck", now, cancelled)
                    continue
                if not _is_completed(live_chapter):
                    self._cancel_if_present(key, "unread_on_recheck", now, cancelled)
                    continue
                if archive.sha256(file_path) != candidate["file_sha256"] or self._has_pending_work(
                    mapping.library_id, mapping.relative_path
                ):
                    self._cancel_if_present(key, "source_changed_before_delete", now, cancelled)
                    continue
                if not self._has_matching_history(
                    scope,
                    mapping.comicvine_volume_id,
                    mapping.comicvine_issue_id,
                    candidate["file_sha256"],
                ):
                    review.append({"candidate_key": key, "reason": "missing_verified_history"})
                    continue

                # Persist intent before external mutations.
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE retention_candidates SET status='deleting', updated=?
                        WHERE candidate_key=?""",
                        (now, key),
                    )

                # Step 1: Unmonitor issue via Kapowarr.
                try:
                    kapowarr.unmonitor_issue(mapping.kapowarr_issue_id, authorized=True)
                except (KapowarrAPIError, OSError, RuntimeError, ValueError):
                    self._mark_candidate_review(key, "unmonitor_failed", now)
                    review.append(
                        {
                            "candidate_key": key,
                            "relative_path": mapping.relative_path,
                            "reason": "unmonitor_failed",
                        }
                    )
                    continue

                # Step 2: Re-fetch Kapowarr issue to confirm monitored=False and exact file mapping.
                try:
                    live_issue = kapowarr.get_issue(mapping.kapowarr_issue_id)
                except (KapowarrAPIError, OSError, RuntimeError, ValueError):
                    self._mark_candidate_review(key, "post_unmonitor_verify_failed", now)
                    review.append(
                        {
                            "candidate_key": key,
                            "relative_path": mapping.relative_path,
                            "reason": "post_unmonitor_verify_failed",
                        }
                    )
                    continue

                issue_file_ids = [
                    f.get("id") for f in live_issue.get("files", []) if isinstance(f, dict)
                ]
                if (
                    live_issue.get("monitored") is not False
                    or issue_file_ids != [mapping.kapowarr_file_id]
                    or (
                        live_issue.get("comicvine_id") is not None
                        and live_issue.get("comicvine_id") != mapping.comicvine_issue_id
                    )
                ):
                    self._mark_candidate_review(
                        key, "kapowarr_mapping_changed_after_unmonitor", now
                    )
                    review.append(
                        {
                            "candidate_key": key,
                            "relative_path": mapping.relative_path,
                            "reason": "kapowarr_mapping_changed_after_unmonitor",
                        }
                    )
                    continue

                # Step 3: Final Keep, completion, and SHA-256 recheck immediately before delete.
                try:
                    final_keep = kavita.keep(ret["keep_list_id"])
                    final_chapter = kavita.chapter(mapping.kavita_chapter_id)
                except (KavitaError, OSError, RuntimeError, ValueError):
                    self._mark_candidate_review(key, "final_recheck_failed", now)
                    review.append({"candidate_key": key, "reason": "final_recheck_failed"})
                    continue

                if mapping.kavita_chapter_id in final_keep or not _is_completed(final_chapter):
                    self._cancel_if_present(
                        key, "changed_immediately_before_delete", now, cancelled
                    )
                    continue
                if (
                    _safe_library_file(lib_root, mapping.relative_path) != file_path
                    or archive.sha256(file_path) != candidate["file_sha256"]
                ):
                    self._cancel_if_present(
                        key, "source_changed_immediately_before_delete", now, cancelled
                    )
                    continue

                # Step 4: Delete via Kapowarr API.
                try:
                    kapowarr.delete_file(mapping.kapowarr_file_id, authorized=True)
                except (KapowarrAPIError, OSError, RuntimeError, ValueError):
                    self._mark_candidate_review(key, "uncertain_deletion", now)
                    review.append(
                        {
                            "candidate_key": key,
                            "relative_path": mapping.relative_path,
                            "reason": "uncertain_deletion",
                        }
                    )
                    continue

                # Step 5: Authoritative absence verification (local file gone AND Kapowarr updated).
                try:
                    after_issue = kapowarr.get_issue(mapping.kapowarr_issue_id)
                    remaining_ids = [
                        f.get("id") for f in after_issue.get("files", []) if isinstance(f, dict)
                    ]
                    absent = (not file_path.exists()) and (
                        mapping.kapowarr_file_id not in remaining_ids
                    )
                except (KapowarrAPIError, OSError, RuntimeError, ValueError):
                    absent = False

                if not absent:
                    self._mark_candidate_review(key, "deletion_not_verified", now)
                    review.append(
                        {
                            "candidate_key": key,
                            "relative_path": mapping.relative_path,
                            "reason": "deletion_not_verified",
                        }
                    )
                    continue

            with self.jobs._connect() as db:
                db.execute(
                    """UPDATE retention_candidates
                    SET status='deleted', reason=NULL, updated=?
                    WHERE candidate_key=?""",
                    (now, key),
                )
                db.execute(
                    """UPDATE retention_history
                    SET deleted_at=?
                    WHERE account_scope=? AND comicvine_volume_id=?
                    AND comicvine_issue_id=? AND file_sha256=?""",
                    (
                        now,
                        scope,
                        mapping.comicvine_volume_id,
                        mapping.comicvine_issue_id,
                        candidate["file_sha256"],
                    ),
                )

            folder = Path(mapping.relative_path).parent.as_posix()
            rec = None
            if self._deliveries is not None and folder not in ("", "."):
                try:
                    rec = self._deliveries.record_intent(
                        "kavita_scan", mapping.library_id, folder, job_id=f"retention:{key}"
                    )
                    self._deliveries.confirm_outcome(f"retention:{key}", verified_action="written")
                except (OSError, PermissionError, ValueError):
                    rec = None

            self._notify_milestone(
                f"deleted:{key}:{candidate['file_sha256']}",
                "deleted",
                mapping.relative_path,
                int(now),
                0,
                preview=False,
                now=now,
            )
            deleted.append(
                {
                    "candidate_key": key,
                    "library_id": mapping.library_id,
                    "relative_path": mapping.relative_path,
                    "file_sha256": candidate["file_sha256"],
                    "kavita_delivery_id": rec.id if rec else None,
                }
            )

        # Exact-match reimport restoration (CV volume + CV issue + SHA-256 + account scope).
        for mapping in mappings:
            key = _candidate_key(mapping.library_id, mapping.relative_path)
            if key in duplicate_keys:
                continue
            lib_root = libraries.get(mapping.library_id)
            if lib_root is None:
                continue
            file_path = _safe_library_file(lib_root, mapping.relative_path)
            if file_path is None:
                continue
            file_digest = archive.sha256(file_path)
            try:
                live_chapter = kavita.chapter(mapping.kavita_chapter_id)
            except (KavitaError, OSError, RuntimeError, ValueError):
                continue
            if _is_completed(live_chapter):
                continue
            pages_read = live_chapter.get("pagesRead", 0)
            if type(pages_read) is int and pages_read > 0:
                if self._has_matching_history(
                    scope,
                    mapping.comicvine_volume_id,
                    mapping.comicvine_issue_id,
                    file_digest,
                ):
                    preserved_partial.append(
                        {
                            "library_id": mapping.library_id,
                            "relative_path": mapping.relative_path,
                            "pages_read": pages_read,
                        }
                    )
                continue

            if self._has_matching_history(
                scope,
                mapping.comicvine_volume_id,
                mapping.comicvine_issue_id,
                file_digest,
            ):
                if self._is_already_restored(
                    scope,
                    mapping.comicvine_volume_id,
                    mapping.comicvine_issue_id,
                    file_digest,
                ):
                    continue
                try:
                    kavita.restore(
                        mapping.kavita_series_id, mapping.kavita_chapter_id, authorized=True
                    )
                except (KavitaError, OSError, RuntimeError, ValueError):
                    review.append(
                        {
                            "library_id": mapping.library_id,
                            "relative_path": mapping.relative_path,
                            "reason": "restore_failed",
                        }
                    )
                    continue
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE retention_history SET restored_at=?
                        WHERE account_scope=? AND comicvine_volume_id=?
                        AND comicvine_issue_id=? AND file_sha256=?""",
                        (
                            now,
                            scope,
                            mapping.comicvine_volume_id,
                            mapping.comicvine_issue_id,
                            file_digest,
                        ),
                    )
                self._notify_milestone(
                    f"restored:{mapping.library_id}:{mapping.relative_path}:{file_digest}",
                    "restored",
                    mapping.relative_path,
                    int(now),
                    0,
                    preview=False,
                    now=now,
                )
                restored.append(
                    {
                        "library_id": mapping.library_id,
                        "relative_path": mapping.relative_path,
                        "file_sha256": file_digest,
                    }
                )
            elif self._has_cross_account_history(
                scope,
                mapping.comicvine_volume_id,
                mapping.comicvine_issue_id,
                file_digest,
            ):
                review.append(
                    {
                        "library_id": mapping.library_id,
                        "relative_path": mapping.relative_path,
                        "reason": "cross_account_restore_hold",
                    }
                )

        return RetentionWriteReport(
            status="completed",
            deleted=tuple(deleted),
            restored=tuple(restored),
            cancelled=tuple(cancelled),
            review=tuple(review),
            preserved_partial_reread=tuple(preserved_partial),
        )

    def report(self) -> dict[str, Any]:
        snap = self.settings.snapshot()
        ret = snap["settings"]["retention"]
        with self.jobs._connect() as db:
            rows = db.execute(
                "SELECT * FROM retention_candidates ORDER BY due_at, candidate_key LIMIT 200"
            ).fetchall()
            history_count = db.execute("SELECT COUNT(*) FROM retention_history").fetchone()[0]
        candidates = [
            {
                "candidate_key": r["candidate_key"],
                "library_id": r["library_id"],
                "relative_path": r["relative_path"],
                "comicvine_volume_id": r["comicvine_volume_id"],
                "comicvine_issue_id": r["comicvine_issue_id"],
                "issue_number": r["issue_number"],
                "first_completed_at": r["first_completed_at"],
                "due_at": r["due_at"],
                "status": r["status"],
                "reason": r["reason"],
            }
            for r in rows
        ]
        return {
            "schema_version": 2,
            "mode": ret["mode"],
            "minimum_age_days": ret["minimum_age_days"],
            "keep_list_id": ret["keep_list_id"],
            "max_deletions_per_cycle": ret["max_deletions_per_cycle"],
            "candidates": candidates,
            "history_records": history_count,
        }

    def export_reading_history(self, *, limit: int = 500) -> list[dict[str, Any]]:
        if not 1 <= limit <= 2000:
            raise ValueError("Invalid history limit")
        with self.jobs._connect() as db:
            rows = db.execute(
                "SELECT * FROM retention_history ORDER BY exported_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": r["id"],
                "comicvine_volume_id": r["comicvine_volume_id"],
                "comicvine_issue_id": r["comicvine_issue_id"],
                "issue_number": r["issue_number"],
                "file_sha256": r["file_sha256"],
                "library_id": r["library_id"],
                "relative_path": r["relative_path"],
                "kavita_series_id": r["kavita_series_id"],
                "kavita_chapter_id": r["kavita_chapter_id"],
                "sessions": json.loads(r["sessions_json"]),
                "exported_at": r["exported_at"],
                "deleted_at": r["deleted_at"],
                "restored_at": r["restored_at"],
            }
            for r in rows
        ]

    def _mark_candidate_review(self, key: str, reason: str, now: float) -> None:
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE retention_candidates
                SET status='review', reason=?, updated=?
                WHERE candidate_key=?""",
                (reason, now, key),
            )

    def _has_pending_work(self, library_id: str, relative_path: str) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM jobs
                WHERE library_id=? AND relative_path=?
                AND status IN ('queued','running','review') LIMIT 1""",
                (library_id, relative_path),
            ).fetchone()
            if row is not None:
                return True
            inv = db.execute(
                """SELECT status FROM inventory
                WHERE library_id=? AND relative_path=?""",
                (library_id, relative_path),
            ).fetchone()
            if inv is not None and inv["status"] in ("settling", "review"):
                return True
        return False

    def _get_candidate(self, key: str):
        with self.jobs._connect() as db:
            return db.execute(
                "SELECT * FROM retention_candidates WHERE candidate_key=?", (key,)
            ).fetchone()

    def _active_candidate_keys(self, scope: str) -> list[str]:
        with self.jobs._connect() as db:
            rows = db.execute(
                """SELECT candidate_key FROM retention_candidates
                WHERE account_scope=? AND status IN ('countdown','eligible_preview')""",
                (scope,),
            ).fetchall()
        return [r["candidate_key"] for r in rows]

    def _cancel_if_present(
        self, key: str, reason: str, now: float, cancelled: list[dict[str, Any]]
    ) -> None:
        existing = self._get_candidate(key)
        if existing is not None and existing["status"] in (
            "countdown",
            "eligible_preview",
            "deleting",
        ):
            with self.jobs._connect() as db:
                db.execute(
                    """UPDATE retention_candidates
                    SET status='cancelled', reason=?, updated=?
                    WHERE candidate_key=?""",
                    (reason, now, key),
                )
            cancelled.append(
                {
                    "candidate_key": key,
                    "relative_path": existing["relative_path"],
                    "reason": reason,
                }
            )

    def _upsert_candidate(
        self,
        key: str,
        scope: str,
        mapping: ConfirmedRetentionMapping,
        file_sha256: str,
        first_completed_at: float,
        due_at: float,
        status: str,
        reason: str | None,
        now: float,
    ) -> None:
        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO retention_candidates (
                    candidate_key, account_scope, library_id, relative_path,
                    kapowarr_volume_id, kapowarr_issue_id, kapowarr_file_id,
                    comicvine_volume_id, comicvine_issue_id, issue_number,
                    kavita_series_id, kavita_chapter_id, file_sha256,
                    first_completed_at, due_at, status, reason, updated
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(candidate_key) DO UPDATE SET
                    account_scope=excluded.account_scope,
                    kapowarr_volume_id=excluded.kapowarr_volume_id,
                    kapowarr_issue_id=excluded.kapowarr_issue_id,
                    kapowarr_file_id=excluded.kapowarr_file_id,
                    comicvine_volume_id=excluded.comicvine_volume_id,
                    comicvine_issue_id=excluded.comicvine_issue_id,
                    issue_number=excluded.issue_number,
                    kavita_series_id=excluded.kavita_series_id,
                    kavita_chapter_id=excluded.kavita_chapter_id,
                    file_sha256=excluded.file_sha256,
                    first_completed_at=excluded.first_completed_at,
                    due_at=excluded.due_at,
                    status=excluded.status,
                    reason=excluded.reason,
                    updated=excluded.updated""",
                (
                    key,
                    scope,
                    mapping.library_id,
                    mapping.relative_path,
                    mapping.kapowarr_volume_id,
                    mapping.kapowarr_issue_id,
                    mapping.kapowarr_file_id,
                    mapping.comicvine_volume_id,
                    mapping.comicvine_issue_id,
                    mapping.issue_number,
                    mapping.kavita_series_id,
                    mapping.kavita_chapter_id,
                    file_sha256,
                    first_completed_at,
                    due_at,
                    status,
                    reason,
                    now,
                ),
            )

    def _record_history(
        self,
        scope: str,
        mapping: ConfirmedRetentionMapping,
        file_sha256: str,
        sessions: list[Any],
        now: float,
    ) -> str:
        rec_id = hashlib.sha256(
            f"{scope}:{mapping.comicvine_volume_id}:{mapping.comicvine_issue_id}:{file_sha256}".encode()
        ).hexdigest()
        encoded = json.dumps(sessions, sort_keys=True, allow_nan=False)
        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO retention_history (
                    id, account_scope, comicvine_volume_id, comicvine_issue_id,
                    issue_number, file_sha256, library_id, relative_path,
                    kavita_series_id, kavita_chapter_id, sessions_json, exported_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    sessions_json=excluded.sessions_json,
                    exported_at=excluded.exported_at""",
                (
                    rec_id,
                    scope,
                    mapping.comicvine_volume_id,
                    mapping.comicvine_issue_id,
                    mapping.issue_number,
                    file_sha256,
                    mapping.library_id,
                    mapping.relative_path,
                    mapping.kavita_series_id,
                    mapping.kavita_chapter_id,
                    encoded,
                    now,
                ),
            )
            row = db.execute(
                "SELECT file_sha256, sessions_json FROM retention_history WHERE id=?", (rec_id,)
            ).fetchone()
            if row is None or row["file_sha256"] != file_sha256 or row["sessions_json"] != encoded:
                raise RetentionError("Reading history read-back verification failed")
        return rec_id

    def _has_matching_history(
        self, scope: str, cv_volume_id: int, cv_issue_id: int, file_sha256: str
    ) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM retention_history
                WHERE account_scope=? AND comicvine_volume_id=?
                AND comicvine_issue_id=? AND file_sha256=? LIMIT 1""",
                (scope, cv_volume_id, cv_issue_id, file_sha256),
            ).fetchone()
        return row is not None

    def _is_already_restored(
        self, scope: str, cv_volume_id: int, cv_issue_id: int, file_sha256: str
    ) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT restored_at FROM retention_history
                WHERE account_scope=? AND comicvine_volume_id=?
                AND comicvine_issue_id=? AND file_sha256=? LIMIT 1""",
                (scope, cv_volume_id, cv_issue_id, file_sha256),
            ).fetchone()
        return bool(row and row["restored_at"] is not None)

    def _has_cross_account_history(
        self, scope: str, cv_volume_id: int, cv_issue_id: int, file_sha256: str
    ) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM retention_history
                WHERE account_scope!=? AND comicvine_volume_id=?
                AND comicvine_issue_id=? AND file_sha256=? LIMIT 1""",
                (scope, cv_volume_id, cv_issue_id, file_sha256),
            ).fetchone()
        return row is not None

    def _notify_milestone(
        self,
        dedupe_key: str,
        status: str,
        file_path: str,
        due: int,
        remaining_days: int,
        *,
        preview: bool,
        now: float,
    ) -> None:
        snap = self.settings.snapshot()
        if not snap["settings"]["discord_enabled"]:
            return
        with self.jobs._connect() as db:
            if db.execute(
                "SELECT 1 FROM retention_notices WHERE dedupe_key=?", (dedupe_key,)
            ).fetchone():
                return
        webhook_url = self.settings.credential("discord_webhook")
        if not webhook_url and self._notifier_factory is None:
            return
        notifier = (
            self._notifier_factory(webhook_url)
            if self._notifier_factory is not None
            else DiscordNotifier(self.jobs.directory, webhook_url)
        )
        card = retention_embed(
            {
                "status": status,
                "file": file_path,
                "due": due,
                "mode": "preview" if preview else "write",
            },
            remaining=remaining_days,
        )
        try:
            if notifier.send(f"Retention {status}", card=card):
                with self.jobs._connect() as db:
                    db.execute(
                        "INSERT OR IGNORE INTO retention_notices VALUES (?,?)", (dedupe_key, now)
                    )
        except Exception:
            return
