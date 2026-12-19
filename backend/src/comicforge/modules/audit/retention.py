"""Opt-in retention preview, Keep-list protection, countdowns, and reading history."""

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

_SCHEMA_VERSION = 1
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


@dataclass(frozen=True)
class ConfirmedRetentionMapping:
    """One-to-one confirmed mapping between a local library file, Kapowarr, and Kavita."""

    library_id: str
    relative_path: str
    kapowarr_volume_id: int
    kapowarr_issue_id: int
    kapowarr_file_id: int
    comicvine_volume_id: int
    issue_number: str
    kavita_series_id: int
    kavita_chapter_id: int


@dataclass(frozen=True)
class RetentionCycleReport:
    status: str  # off | completed | failed
    mode: str
    countdowns: tuple[dict[str, Any], ...] = ()
    eligible_preview: tuple[dict[str, Any], ...] = ()
    reimport_candidates: tuple[dict[str, Any], ...] = ()
    cancelled: tuple[dict[str, Any], ...] = ()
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
            db.execute("INSERT OR IGNORE INTO retention_schema VALUES (1,?)", (1,))
            version = db.execute("SELECT version FROM retention_schema").fetchone()[0]
            if version != _SCHEMA_VERSION:
                raise ValueError("Unsupported retention schema")
            db.execute("""CREATE TABLE IF NOT EXISTS retention_candidates (
                candidate_key TEXT PRIMARY KEY,
                account_scope TEXT NOT NULL,
                library_id TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                kapowarr_volume_id INTEGER NOT NULL,
                kapowarr_issue_id INTEGER NOT NULL,
                kapowarr_file_id INTEGER NOT NULL,
                comicvine_volume_id INTEGER NOT NULL,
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

    def preview_cycle(
        self,
        mappings: list[ConfirmedRetentionMapping],
    ) -> RetentionCycleReport:
        """Evaluate retention eligibility in read-only preview mode; never deletes or mutates."""
        cycle = self.settings.cycle_snapshot()
        cfg = cycle.settings
        ret = cfg["retention"]
        mode = ret["mode"]
        if mode == "off":
            return RetentionCycleReport(status="off", mode="off")

        kav_cfg = cfg["kavita"]
        api_key_secret = cycle.credentials.get("kavita_api_key")
        api_key = api_key_secret.get_secret_value() if api_key_secret else None
        if not kav_cfg["enabled"] or not kav_cfg["url"] or not api_key:
            return RetentionCycleReport(status="failed", mode=mode, error="kavita_not_configured")

        scope = _account_scope(kav_cfg["url"], api_key, kav_cfg["confirmed_identity"])
        client = self._kavita_factory(kav_cfg["url"], api_key)

        # Fail closed on Keep list or inventory errors.
        try:
            keep_ids: set[int] = (
                client.keep(ret["keep_list_id"]) if ret["keep_list_id"] is not None else set()
            )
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

        countdowns: list[dict[str, Any]] = []
        eligible_preview: list[dict[str, Any]] = []
        reimport_candidates: list[dict[str, Any]] = []
        cancelled: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for mapping in mappings:
            key = _candidate_key(mapping.library_id, mapping.relative_path)
            seen_keys.add(key)
            lib_root = libraries.get(mapping.library_id)
            if lib_root is None:
                self._cancel_if_present(key, "unknown_library", now, cancelled)
                continue
            file_path = (lib_root / mapping.relative_path).resolve(strict=False)
            if (
                not file_path.is_relative_to(lib_root.resolve(strict=False))
                or not file_path.is_file()
                or file_path.is_symlink()
            ):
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

            # Check Keep list protection first.
            if mapping.kavita_chapter_id in keep_ids:
                self._cancel_if_present(key, "protected_by_keep_list", now, cancelled)
                continue

            # If unread, cancel any countdown and check if this is an exact reimport candidate.
            if not _is_completed(chapter):
                self._cancel_if_present(key, "chapter_not_completed", now, cancelled)
                if self._has_matching_history(
                    scope,
                    mapping.comicvine_volume_id,
                    mapping.issue_number,
                    file_digest,
                ):
                    reimport_candidates.append(
                        {
                            "library_id": mapping.library_id,
                            "relative_path": mapping.relative_path,
                            "comicvine_volume_id": mapping.comicvine_volume_id,
                            "issue_number": mapping.issue_number,
                            "file_sha256": file_digest,
                            "kavita_series_id": mapping.kavita_series_id,
                            "kavita_chapter_id": mapping.kavita_chapter_id,
                            "status": "reimport_candidate",
                        }
                    )
                continue

            # Chapter is completed and not in Keep list; persist/verify countdown.
            existing = self._get_candidate(key)
            if (
                existing is not None
                and existing["account_scope"] == scope
                and existing["file_sha256"] == file_digest
                and existing["comicvine_volume_id"] == mapping.comicvine_volume_id
                and existing["issue_number"] == mapping.issue_number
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

            # Export reading history evidence before marking eligible; fail closed on export error.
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

        # Cancel any previously tracked active candidates that disappeared from mappings.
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
                "issue_number": r["issue_number"],
                "first_completed_at": r["first_completed_at"],
                "due_at": r["due_at"],
                "status": r["status"],
                "reason": r["reason"],
            }
            for r in rows
        ]
        return {
            "schema_version": 1,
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
        if existing is not None and existing["status"] in ("countdown", "eligible_preview"):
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
                    comicvine_volume_id, issue_number, kavita_series_id,
                    kavita_chapter_id, file_sha256, first_completed_at, due_at,
                    status, reason, updated
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(candidate_key) DO UPDATE SET
                    account_scope=excluded.account_scope,
                    kapowarr_volume_id=excluded.kapowarr_volume_id,
                    kapowarr_issue_id=excluded.kapowarr_issue_id,
                    kapowarr_file_id=excluded.kapowarr_file_id,
                    comicvine_volume_id=excluded.comicvine_volume_id,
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
            f"{scope}:{mapping.comicvine_volume_id}:{mapping.issue_number}:{file_sha256}".encode()
        ).hexdigest()
        encoded = json.dumps(sessions, sort_keys=True, allow_nan=False)
        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO retention_history (
                    id, account_scope, comicvine_volume_id, issue_number, file_sha256,
                    library_id, relative_path, kavita_series_id, kavita_chapter_id,
                    sessions_json, exported_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    sessions_json=excluded.sessions_json,
                    exported_at=excluded.exported_at""",
                (
                    rec_id,
                    scope,
                    mapping.comicvine_volume_id,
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
            # Read back and verify persisted hash integrity.
            row = db.execute(
                "SELECT file_sha256, sessions_json FROM retention_history WHERE id=?", (rec_id,)
            ).fetchone()
            if row is None or row["file_sha256"] != file_sha256 or row["sessions_json"] != encoded:
                raise RetentionError("Reading history read-back verification failed")
        return rec_id

    def _has_matching_history(
        self, scope: str, cv_volume_id: int, issue_number: str, file_sha256: str
    ) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM retention_history
                WHERE account_scope=? AND comicvine_volume_id=?
                AND issue_number=? AND file_sha256=? LIMIT 1""",
                (scope, cv_volume_id, issue_number, file_sha256),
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

        deleted: list[dict[str, Any]] = []
        restored: list[dict[str, Any]] = []
        cancelled: list[dict[str, Any]] = list(preview.cancelled)
        review: list[dict[str, Any]] = []
        preserved_partial: list[dict[str, Any]] = []
        now = self._clock()
        cap = ret["max_deletions_per_cycle"]

        for candidate in preview.eligible_preview:
            if len(deleted) >= cap:
                break
            key = candidate["candidate_key"]
            mapping = mapping_by_key.get(key)
            if mapping is None:
                continue
            lib_root = libraries.get(mapping.library_id)
            if lib_root is None:
                continue
            file_path = (lib_root / mapping.relative_path).resolve(strict=False)

            try:
                live_keep = (
                    kavita.keep(ret["keep_list_id"]) if ret["keep_list_id"] is not None else set()
                )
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
            if (
                not file_path.is_file()
                or file_path.is_symlink()
                or archive.sha256(file_path) != candidate["file_sha256"]
                or self._has_pending_work(mapping.library_id, mapping.relative_path)
            ):
                self._cancel_if_present(key, "source_changed_before_delete", now, cancelled)
                continue
            if not self._has_matching_history(
                scope,
                mapping.comicvine_volume_id,
                mapping.issue_number,
                candidate["file_sha256"],
            ):
                review.append({"candidate_key": key, "reason": "missing_verified_history"})
                continue

            with self.jobs._connect() as db:
                db.execute(
                    """UPDATE retention_candidates SET status='deleting', updated=?
                    WHERE candidate_key=?""",
                    (now, key),
                )
            try:
                kapowarr.unmonitor_issue(mapping.kapowarr_issue_id, authorized=True)
                kapowarr.delete_file(mapping.kapowarr_file_id, authorized=True)
            except (KapowarrAPIError, OSError, RuntimeError, ValueError):
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE retention_candidates
                        SET status='review', reason='uncertain_deletion', updated=?
                        WHERE candidate_key=?""",
                        (now, key),
                    )
                review.append(
                    {
                        "candidate_key": key,
                        "relative_path": mapping.relative_path,
                        "reason": "uncertain_deletion",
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
                    AND issue_number=? AND file_sha256=?""",
                    (
                        now,
                        scope,
                        mapping.comicvine_volume_id,
                        mapping.issue_number,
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

        for mapping in mappings:
            lib_root = libraries.get(mapping.library_id)
            if lib_root is None:
                continue
            file_path = (lib_root / mapping.relative_path).resolve(strict=False)
            if not file_path.is_file() or file_path.is_symlink():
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
                    scope, mapping.comicvine_volume_id, mapping.issue_number, file_digest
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
                scope, mapping.comicvine_volume_id, mapping.issue_number, file_digest
            ):
                if self._is_already_restored(
                    scope, mapping.comicvine_volume_id, mapping.issue_number, file_digest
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
                        AND issue_number=? AND file_sha256=?""",
                        (
                            now,
                            scope,
                            mapping.comicvine_volume_id,
                            mapping.issue_number,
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
                scope, mapping.comicvine_volume_id, mapping.issue_number, file_digest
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

    def _is_already_restored(
        self, scope: str, cv_volume_id: int, issue_number: str, file_sha256: str
    ) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT restored_at FROM retention_history
                WHERE account_scope=? AND comicvine_volume_id=?
                AND issue_number=? AND file_sha256=? LIMIT 1""",
                (scope, cv_volume_id, issue_number, file_sha256),
            ).fetchone()
        return bool(row and row["restored_at"] is not None)

    def _has_cross_account_history(
        self, scope: str, cv_volume_id: int, issue_number: str, file_sha256: str
    ) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM retention_history
                WHERE account_scope!=? AND comicvine_volume_id=?
                AND issue_number=? AND file_sha256=? LIMIT 1""",
                (scope, cv_volume_id, issue_number, file_sha256),
            ).fetchone()
        return row is not None
