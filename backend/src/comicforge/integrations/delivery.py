"""Durable, restart-safe Kapowarr refresh and Kavita folder scan delivery."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore
from comicforge.integrations.kapowarr import KapowarrAPIError, KapowarrClient
from comicforge.integrations.kavita import (
    KavitaClient,
    KavitaError,
    KavitaLibraryResolutionError,
)

_SCHEMA_VERSION = 1
_DEFAULT_BACKOFF_SECONDS = 60.0
_MAX_BACKOFF_SECONDS = 3600.0
_DEFAULT_VERIFY_DELAY_SECONDS = 30.0
_DEFAULT_MAX_VERIFY_ATTEMPTS = 3
_DEFAULT_LIBRARY_SCAN_COOLDOWN_SECONDS = 300.0

DeliveryAdapter = Literal["kapowarr_refresh", "kavita_scan"]
DeliveryState = Literal["pending_verification", "eligible", "accepted", "failed", "review"]
RefreshState = Literal["not_checked", "accepted", "library_scan_requested", "verified"]

_ADDITIVE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("dismissed_at", "REAL"),
    ("grouping_changed", "INTEGER NOT NULL DEFAULT 0"),
    ("expected_series", "TEXT"),
    ("expected_issue", "TEXT"),
    ("refresh_state", "TEXT NOT NULL DEFAULT 'not_checked'"),
    ("verify_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("next_verify_at", "REAL"),
    ("verified_at", "REAL"),
    ("kavita_library_id", "INTEGER"),
)


def _delivery_id(
    adapter: str,
    library_id: str,
    target_key: str,
    endpoint_url: str,
    confirmed_identity: str | None,
) -> str:
    raw = json.dumps(
        {
            "adapter": adapter,
            "library_id": library_id,
            "target_key": target_key,
            "endpoint_url": endpoint_url,
            "confirmed_identity": confirmed_identity,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validate_relative_folder(relative_folder: str, library_root: Path) -> tuple[str, Path]:
    if not isinstance(relative_folder, str) or not relative_folder.strip():
        raise ValueError("Refusing library-root or empty folder scan")
    candidate = Path(relative_folder)
    if candidate.is_absolute() or ".." in candidate.parts or not candidate.parts:
        raise ValueError("Folder must be a contained relative path inside the library")
    if candidate.as_posix() in (".", "/"):
        raise ValueError("Refusing library-root folder scan")
    resolved_root = library_root.resolve(strict=True)
    target = (resolved_root / candidate).resolve(strict=False)
    if not target.is_relative_to(resolved_root) or target == resolved_root:
        raise ValueError("Folder escapes library root")
    return candidate.as_posix(), target


@dataclass(frozen=True)
class DeliveryRecord:
    id: str
    adapter: DeliveryAdapter
    library_id: str
    target_key: str
    job_id: str | None
    endpoint_url: str
    confirmed_identity: str | None
    settings_revision: int
    state: DeliveryState
    attempts: int
    max_attempts: int
    next_attempt_at: float
    last_error: str | None
    created: float
    updated: float
    accepted_at: float | None
    dismissed_at: float | None = None
    grouping_changed: bool = False
    expected_series: str | None = None
    expected_issue: str | None = None
    refresh_state: RefreshState = "not_checked"
    verify_attempts: int = 0
    next_verify_at: float | None = None
    verified_at: float | None = None
    kavita_library_id: int | None = None


@dataclass(frozen=True)
class DeliveryCycleReport:
    accepted: tuple[str, ...] = ()
    verified: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    retried: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    review: tuple[str, ...] = ()
    skipped_disabled: tuple[str, ...] = ()


class ExternalDeliveryService:
    """Persist, deduplicate, gate, and deliver Kapowarr refreshes and Kavita folder scans."""

    def __init__(
        self,
        jobs: JobStore,
        settings: SettingsStore,
        *,
        kapowarr_factory: Callable[[str, str], KapowarrClient] | None = None,
        kavita_factory: Callable[[str, str], KavitaClient] | None = None,
        clock: Callable[[], float] | None = None,
        base_backoff: float = _DEFAULT_BACKOFF_SECONDS,
        max_attempts: int = 5,
        verify_delay: float = _DEFAULT_VERIFY_DELAY_SECONDS,
        max_verify_attempts: int = _DEFAULT_MAX_VERIFY_ATTEMPTS,
        library_scan_cooldown: float = _DEFAULT_LIBRARY_SCAN_COOLDOWN_SECONDS,
    ) -> None:
        self.jobs = jobs
        self.settings = settings
        self._kapowarr_factory = kapowarr_factory or (lambda url, key: KapowarrClient(url, key))
        self._kavita_factory = kavita_factory or (lambda url, key: KavitaClient(url, key))
        self._clock = clock or jobs.clock
        self._base_backoff = base_backoff
        self._max_attempts = max_attempts
        self._verify_delay = verify_delay
        self._max_verify_attempts = max_verify_attempts
        self._library_scan_cooldown = library_scan_cooldown

        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS external_deliveries_schema (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                version INTEGER NOT NULL
            )""")
            db.execute("INSERT OR IGNORE INTO external_deliveries_schema VALUES (1,?)", (1,))
            version = db.execute("SELECT version FROM external_deliveries_schema").fetchone()[0]
            if version != _SCHEMA_VERSION:
                raise ValueError("Unsupported external deliveries schema")
            db.execute("""CREATE TABLE IF NOT EXISTS external_deliveries (
                id TEXT PRIMARY KEY,
                adapter TEXT NOT NULL CHECK(adapter IN ('kapowarr_refresh','kavita_scan')),
                library_id TEXT NOT NULL,
                target_key TEXT NOT NULL,
                job_id TEXT,
                endpoint_url TEXT NOT NULL,
                confirmed_identity TEXT,
                settings_revision INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN (
                    'pending_verification','eligible','accepted','failed','review'
                )),
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL,
                next_attempt_at REAL NOT NULL,
                last_error TEXT,
                created REAL NOT NULL,
                updated REAL NOT NULL,
                accepted_at REAL
            )""")
            # Additive so migrated and previously created delivery rows remain intact.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(external_deliveries)")}
            for col_name, col_def in _ADDITIVE_COLUMNS:
                if col_name not in columns:
                    db.execute(f"ALTER TABLE external_deliveries ADD COLUMN {col_name} {col_def}")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_external_deliveries_state
                ON external_deliveries(state, next_attempt_at)""")

    def record_intent(
        self,
        adapter: DeliveryAdapter,
        library_id: str,
        target_key: str,
        *,
        job_id: str | None = None,
    ) -> DeliveryRecord:
        """Persist and deduplicate a refresh/scan intent BEFORE a file mutation begins."""
        snapshot = self.settings.snapshot()
        config = snapshot["settings"]
        if config["processing_mode"] != "write":
            raise PermissionError("Preview mode cannot record external mutation intents")
        library = self._find_library(config, library_id)
        if adapter == "kapowarr_refresh":
            if not isinstance(target_key, str) or not target_key.isdigit() or int(target_key) <= 0:
                raise ValueError("Kapowarr refresh requires a positive integer volume ID")
            endpoint = config["kapowarr"]["url"]
            identity = config["kapowarr"]["confirmed_identity"]
            normalized_target = str(int(target_key))
        elif adapter == "kavita_scan":
            normalized_target, _ = _validate_relative_folder(target_key, Path(library["root"]))
            endpoint = config["kavita"]["url"]
            identity = config["kavita"]["confirmed_identity"]
        else:
            raise ValueError("Unknown delivery adapter")

        if not endpoint:
            raise ValueError(f"Endpoint URL is not configured for {adapter}")

        record_id = _delivery_id(adapter, library_id, normalized_target, endpoint, identity)
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM external_deliveries WHERE id=?", (record_id,)
            ).fetchone()
            if existing is not None and existing["state"] in (
                "pending_verification",
                "eligible",
            ):
                if job_id is not None and existing["job_id"] is None:
                    db.execute(
                        "UPDATE external_deliveries SET job_id=?, updated=? WHERE id=?",
                        (job_id, now, record_id),
                    )
                return self._record(
                    db.execute(
                        "SELECT * FROM external_deliveries WHERE id=?", (record_id,)
                    ).fetchone()
                )
            if existing is not None:
                db.execute(
                    """UPDATE external_deliveries
                    SET job_id=?, settings_revision=?, state='pending_verification',
                        attempts=0, next_attempt_at=?, last_error=NULL, updated=?, accepted_at=NULL,
                        grouping_changed=0, expected_series=NULL, expected_issue=NULL,
                        refresh_state='not_checked', verify_attempts=0, next_verify_at=NULL,
                        verified_at=NULL, kavita_library_id=NULL
                    WHERE id=?""",
                    (job_id, snapshot["revision"], now, now, record_id),
                )
            else:
                db.execute(
                    """INSERT INTO external_deliveries (
                        id, adapter, library_id, target_key, job_id, endpoint_url,
                        confirmed_identity, settings_revision, state, attempts,
                        max_attempts, next_attempt_at, last_error, created, updated, accepted_at
                    ) VALUES (?,?,?,?,?,?,?,?,'pending_verification',0,?,?,NULL,?,?,NULL)""",
                    (
                        record_id,
                        adapter,
                        library_id,
                        normalized_target,
                        job_id,
                        endpoint,
                        identity,
                        snapshot["revision"],
                        self._max_attempts,
                        now,
                        now,
                        now,
                    ),
                )
            row = db.execute(
                "SELECT * FROM external_deliveries WHERE id=?", (record_id,)
            ).fetchone()
        return self._record(row)

    def confirm_outcome(
        self,
        job_id: str,
        *,
        verified_action: Literal["written", "converted", "rolled_back", "unchanged", "review"],
        source_removed: bool = False,
        grouping_changed: bool = False,
        expected_series: str | None = None,
        expected_issue: str | None = None,
    ) -> list[DeliveryRecord]:
        """Promote pending_verification intents to eligible (or review) after job verification."""
        now = self._clock()
        updated: list[DeliveryRecord] = []
        norm_series = (
            expected_series.strip()
            if isinstance(expected_series, str) and expected_series.strip()
            else None
        )
        norm_issue = (
            str(expected_issue).strip()
            if expected_issue is not None and str(expected_issue).strip()
            else None
        )
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT * FROM external_deliveries
                WHERE job_id=? AND state='pending_verification'""",
                (job_id,),
            ).fetchall()
            for row in rows:
                adapter = row["adapter"]
                if verified_action == "review":
                    new_state: DeliveryState = "review"
                    err: str | None = "write_outcome_uncertain"
                elif verified_action == "unchanged":
                    db.execute("DELETE FROM external_deliveries WHERE id=?", (row["id"],))
                    continue
                elif adapter == "kapowarr_refresh":
                    if verified_action == "converted":
                        new_state = "eligible"
                        err = None
                    else:
                        # Non-CBR metadata-only writes do not need a Kapowarr file-path refresh.
                        db.execute("DELETE FROM external_deliveries WHERE id=?", (row["id"],))
                        continue
                else:
                    # kavita_scan is eligible after any verified archive change.
                    new_state = "eligible"
                    err = None
                keep_grouping = int(bool(row["grouping_changed"]) or bool(grouping_changed))
                next_series = norm_series or row["expected_series"]
                next_issue = norm_issue or row["expected_issue"]
                db.execute(
                    """UPDATE external_deliveries
                    SET state=?, last_error=?, updated=?, next_attempt_at=?,
                        grouping_changed=?, expected_series=?, expected_issue=?,
                        refresh_state='not_checked', verify_attempts=0,
                        next_verify_at=NULL, verified_at=NULL
                    WHERE id=?""",
                    (
                        new_state,
                        err,
                        now,
                        now,
                        keep_grouping if adapter == "kavita_scan" else 0,
                        next_series if adapter == "kavita_scan" else None,
                        next_issue if adapter == "kavita_scan" else None,
                        row["id"],
                    ),
                )
                updated.append(
                    self._record(
                        db.execute(
                            "SELECT * FROM external_deliveries WHERE id=?", (row["id"],)
                        ).fetchone()
                    )
                )
        return updated

    def sync_from_publication_events(self) -> list[DeliveryRecord]:
        """Reconcile pending_verification deliveries against Core's durable publication_events."""
        events = {ev["job_id"]: ev for ev in self.jobs.publication_events(limit=1000)}
        promoted: list[DeliveryRecord] = []
        with self.jobs._connect() as db:
            pending_job_ids = [
                row["job_id"]
                for row in db.execute(
                    """SELECT DISTINCT job_id FROM external_deliveries
                    WHERE state='pending_verification' AND job_id IS NOT NULL"""
                ).fetchall()
            ]
        for job_id in pending_job_ids:
            event = events.get(job_id)
            if event is None:
                continue
            if event["state"] == "review":
                promoted.extend(self.confirm_outcome(job_id, verified_action="review"))
            elif event["state"] == "pending":
                result = event.get("result") or {}
                action = result.get("action")
                if action in ("written", "converted", "rolled_back"):
                    promoted.extend(
                        self.confirm_outcome(
                            job_id,
                            verified_action=action,
                            source_removed=bool(result.get("source_removed")),
                            grouping_changed=bool(result.get("grouping_changed")),
                            expected_series=result.get("expected_series"),
                            expected_issue=result.get("expected_issue"),
                        )
                    )
        return promoted

    def deliver_pending(self) -> DeliveryCycleReport:
        """Deliver eligible Kapowarr/Kavita scans and verify grouping-changing Kavita refreshes."""
        self.sync_from_publication_events()
        cycle = self.settings.cycle_snapshot()
        config = cycle.settings
        if config["processing_mode"] != "write":
            return DeliveryCycleReport()

        now = self._clock()
        with self.jobs._connect() as db:
            rows = db.execute(
                """SELECT * FROM external_deliveries
                WHERE dismissed_at IS NULL AND state='eligible' AND next_attempt_at<=?
                ORDER BY created, id""",
                (now,),
            ).fetchall()

        accepted: list[str] = []
        verified: list[str] = []
        deferred: list[str] = []
        retried: list[str] = []
        failed: list[str] = []
        review: list[str] = []
        skipped_disabled: list[str] = []

        for row in rows:
            record = self._record(row)
            if record.adapter == "kapowarr_refresh":
                outcome = self._deliver_kapowarr(record, cycle)
            else:
                outcome = self._deliver_kavita(record, cycle)
            {
                "accepted": accepted,
                "deferred": deferred,
                "retried": retried,
                "failed": failed,
                "review": review,
                "skipped_disabled": skipped_disabled,
            }[outcome].append(record.id)

        self._verify_kavita_deliveries(
            cycle,
            verified=verified,
            retried=retried,
            review=review,
            skipped_disabled=skipped_disabled,
        )

        return DeliveryCycleReport(
            accepted=tuple(accepted),
            verified=tuple(verified),
            deferred=tuple(deferred),
            retried=tuple(retried),
            failed=tuple(failed),
            review=tuple(review),
            skipped_disabled=tuple(skipped_disabled),
        )

    def _deliver_kapowarr(self, record: DeliveryRecord, cycle) -> str:
        config = cycle.settings["kapowarr"]
        if not config["enabled"] or not config["url"]:
            return "skipped_disabled"
        if (
            config["url"] != record.endpoint_url
            or config["confirmed_identity"] != record.confirmed_identity
        ):
            self._mark_review(record.id, "settings_or_account_changed")
            return "review"
        api_key_secret = cycle.credentials.get("kapowarr_api_key")
        api_key = api_key_secret.get_secret_value() if api_key_secret else None
        if not api_key:
            return "skipped_disabled"
        try:
            client = self._kapowarr_factory(config["url"], api_key)
            client.refresh_and_scan(int(record.target_key))
        except (KapowarrAPIError, OSError, RuntimeError, ValueError):
            return self._record_failure(record, "kapowarr_refresh_failed")
        self._mark_accepted(record.id)
        return "accepted"

    def _deliver_kavita(self, record: DeliveryRecord, cycle) -> str:
        config = cycle.settings["kavita"]
        if not config["enabled"] or not config["url"]:
            return "skipped_disabled"
        if (
            config["url"] != record.endpoint_url
            or config["confirmed_identity"] != record.confirmed_identity
        ):
            self._mark_review(record.id, "settings_or_account_changed")
            return "review"
        try:
            library = self._find_library(cycle.settings, record.library_id)
        except KeyError:
            self._mark_review(record.id, "unknown_library")
            return "review"
        kavita_root = library.get("kavita_root")
        if not kavita_root:
            return "skipped_disabled"
        api_key_secret = cycle.credentials.get("kavita_api_key")
        api_key = api_key_secret.get_secret_value() if api_key_secret else None
        if not api_key:
            return "skipped_disabled"

        try:
            relative_folder, folder_path = _validate_relative_folder(
                record.target_key, Path(library["root"])
            )
        except (OSError, ValueError):
            self._mark_review(record.id, "invalid_folder_path")
            return "review"

        if self._folder_is_blocked(record.library_id, relative_folder):
            return "deferred"

        try:
            client = self._kavita_factory(config["url"], api_key)
            client.request_folder_scan(folder_path, Path(library["root"]), Path(kavita_root))
        except (KavitaError, OSError, RuntimeError, ValueError):
            return self._record_failure(record, "kavita_scan_failed")
        self._mark_accepted(
            record.id,
            schedule_verify=bool(record.grouping_changed and record.expected_series),
        )
        return "accepted"

    def _verify_kavita_deliveries(
        self,
        cycle,
        *,
        verified: list[str],
        retried: list[str],
        review: list[str],
        skipped_disabled: list[str],
    ) -> None:
        """Verify grouping-changing Kavita deliveries and coalesce library scans if needed."""
        now = self._clock()
        with self.jobs._connect() as db:
            rows = db.execute(
                """SELECT * FROM external_deliveries
                WHERE dismissed_at IS NULL
                  AND adapter='kavita_scan'
                  AND state='accepted'
                  AND grouping_changed=1
                  AND refresh_state IN ('accepted', 'library_scan_requested')
                  AND next_verify_at IS NOT NULL
                  AND next_verify_at<=?
                ORDER BY created, id""",
                (now,),
            ).fetchall()
        if not rows:
            return

        config = cycle.settings["kavita"]
        api_key_secret = cycle.credentials.get("kavita_api_key")
        api_key = api_key_secret.get_secret_value() if api_key_secret else None
        cycle_library_scans: set[tuple[str, str | None, int]] = set()

        for row in rows:
            record = self._record(row)
            if not config["enabled"] or not config["url"] or not api_key:
                skipped_disabled.append(record.id)
                continue
            if (
                config["url"] != record.endpoint_url
                or config["confirmed_identity"] != record.confirmed_identity
            ):
                self._mark_review(record.id, "settings_or_account_changed")
                review.append(record.id)
                continue
            try:
                library = self._find_library(cycle.settings, record.library_id)
            except KeyError:
                self._mark_review(record.id, "unknown_library")
                review.append(record.id)
                continue
            kavita_root = library.get("kavita_root")
            if not kavita_root:
                skipped_disabled.append(record.id)
                continue

            client = self._kavita_factory(config["url"], api_key)
            has_series_issue = getattr(client, "has_series_issue", None)
            if not callable(has_series_issue):
                self._mark_review(record.id, "kavita_verification_unsupported")
                review.append(record.id)
                continue

            try:
                found = bool(
                    has_series_issue(
                        record.expected_series or "",
                        record.expected_issue,
                        library_id=record.kavita_library_id,
                    )
                )
            except KavitaError as exc:
                outcome = self._handle_kavita_verify_error(record, exc, "kavita_verification")
                if outcome == "review":
                    review.append(record.id)
                else:
                    retried.append(record.id)
                continue
            except (OSError, RuntimeError, ValueError):
                if self._schedule_verify_retry_or_review(record, "kavita_verification_failed"):
                    retried.append(record.id)
                else:
                    review.append(record.id)
                continue

            if found:
                self._mark_refresh_verified(record.id)
                verified.append(record.id)
                continue

            if record.refresh_state == "accepted":
                outcome = self._escalate_to_library_scan(
                    record, client, kavita_root, cycle_library_scans
                )
                if outcome == "review":
                    review.append(record.id)
                elif outcome == "retried":
                    retried.append(record.id)
                continue

            # Already requested a library scan (or coalesced into one); wait with bounded retries.
            if self._schedule_verify_retry_or_review(record, "kavita_grouping_refresh_unverified"):
                retried.append(record.id)
            else:
                review.append(record.id)

    def _escalate_to_library_scan(
        self,
        record: DeliveryRecord,
        client: Any,
        kavita_root: str,
        cycle_library_scans: set[tuple[str, str | None, int]],
    ) -> str:
        resolve_lib = getattr(client, "resolve_library_id", None)
        request_lib_scan = getattr(client, "request_library_scan", None)
        if not callable(resolve_lib) or not callable(request_lib_scan):
            self._mark_review(record.id, "kavita_library_scan_unsupported")
            return "review"

        try:
            kavita_library_id = resolve_lib(kavita_root)
        except KavitaLibraryResolutionError as exc:
            self._mark_review(record.id, exc.reason)
            return "review"
        except KavitaError as exc:
            return self._handle_kavita_verify_error(record, exc, "kavita_library_scan")
        except (OSError, RuntimeError, ValueError):
            if self._schedule_verify_retry_or_review(record, "kavita_library_resolution_failed"):
                return "retried"
            return "review"

        now = self._clock()
        coalesce_key = (record.endpoint_url, record.confirmed_identity, kavita_library_id)
        already_requested = coalesce_key in cycle_library_scans or self._recent_library_scan_active(
            record.endpoint_url, record.confirmed_identity, kavita_library_id, now
        )
        if not already_requested:
            try:
                request_lib_scan(kavita_library_id)
            except KavitaError as exc:
                return self._handle_kavita_verify_error(record, exc, "kavita_library_scan")
            except (OSError, RuntimeError, ValueError):
                if self._schedule_verify_retry_or_review(record, "kavita_library_scan_failed"):
                    return "retried"
                return "review"
            cycle_library_scans.add(coalesce_key)

        with self.jobs._connect() as db:
            db.execute(
                """UPDATE external_deliveries
                SET refresh_state='library_scan_requested',
                    kavita_library_id=?,
                    verify_attempts=?,
                    next_verify_at=?,
                    last_error=NULL,
                    updated=?
                WHERE id=?""",
                (
                    kavita_library_id,
                    record.verify_attempts + 1,
                    now + self._verify_delay,
                    now,
                    record.id,
                ),
            )
        return "retried"

    def _recent_library_scan_active(
        self,
        endpoint_url: str,
        confirmed_identity: str | None,
        kavita_library_id: int,
        now: float,
    ) -> bool:
        cutoff = now - self._library_scan_cooldown
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM external_deliveries
                WHERE dismissed_at IS NULL
                  AND adapter='kavita_scan'
                  AND state='accepted'
                  AND refresh_state='library_scan_requested'
                  AND endpoint_url=?
                  AND confirmed_identity IS ?
                  AND kavita_library_id=?
                  AND updated>=?
                LIMIT 1""",
                (endpoint_url, confirmed_identity, kavita_library_id, cutoff),
            ).fetchone()
        return row is not None

    def _handle_kavita_verify_error(
        self, record: DeliveryRecord, exc: KavitaError, prefix: str
    ) -> str:
        if exc.http_status in (401, 403):
            self._mark_review(record.id, f"{prefix}_forbidden")
            return "review"
        if exc.http_status in (404, 405, 501):
            self._mark_review(record.id, f"{prefix}_unsupported")
            return "review"
        if self._schedule_verify_retry_or_review(record, f"{prefix}_failed"):
            return "retried"
        return "review"

    def _schedule_verify_retry_or_review(self, record: DeliveryRecord, reason: str) -> bool:
        now = self._clock()
        attempts = record.verify_attempts + 1
        if attempts >= self._max_verify_attempts:
            self._mark_review(record.id, reason)
            return False
        delay = min(_MAX_BACKOFF_SECONDS, self._verify_delay * (2 ** (attempts - 1)))
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE external_deliveries
                SET verify_attempts=?, next_verify_at=?, updated=?
                WHERE id=?""",
                (attempts, now + delay, now, record.id),
            )
        return True

    def _folder_is_blocked(self, library_id: str, relative_folder: str) -> bool:
        """Block Kavita scans if any file in the folder is settling, in review, or conflicted."""
        prefix = relative_folder.rstrip("/") + "/"
        with self.jobs._connect() as db:
            inv_rows = db.execute(
                """SELECT relative_path FROM inventory
                WHERE library_id=? AND status IN ('settling','review')""",
                (library_id,),
            ).fetchall()
            if any(r["relative_path"].startswith(prefix) for r in inv_rows):
                return True
            job_rows = db.execute(
                """SELECT relative_path FROM jobs
                WHERE library_id=? AND status IN ('review','running')""",
                (library_id,),
            ).fetchall()
            if any(r["relative_path"].startswith(prefix) for r in job_rows):
                return True
            has_recon = db.execute(
                """SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='forgetag_reconciliation'"""
            ).fetchone()
            if has_recon is not None:
                recon_rows = db.execute(
                    """SELECT relative_path FROM forgetag_reconciliation
                    WHERE library_id=? AND status IN ('settling','review')
                    AND relative_path IS NOT NULL""",
                    (library_id,),
                ).fetchall()
                if any(r["relative_path"].startswith(prefix) for r in recon_rows):
                    return True
        return False

    def retry(self, delivery_id: str, *, rebind_current_settings: bool = False) -> DeliveryRecord:
        """Manually re-queue a failed or review delivery for another attempt."""
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM external_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if row is None:
                raise KeyError("Unknown delivery")
            if row["dismissed_at"] is not None or row["state"] not in ("failed", "review"):
                raise ValueError("Only failed or review deliveries can be retried")
            endpoint_url = row["endpoint_url"]
            confirmed_identity = row["confirmed_identity"]
            settings_revision = row["settings_revision"]
            if rebind_current_settings:
                snap = self.settings.snapshot()
                service_key = "kapowarr" if row["adapter"] == "kapowarr_refresh" else "kavita"
                endpoint_url = snap["settings"][service_key]["url"]
                confirmed_identity = snap["settings"][service_key]["confirmed_identity"]
                settings_revision = snap["revision"]
            db.execute(
                """UPDATE external_deliveries
                SET state='eligible', attempts=0, next_attempt_at=?, last_error=NULL,
                    endpoint_url=?, confirmed_identity=?, settings_revision=?, updated=?,
                    refresh_state='not_checked', verify_attempts=0,
                    next_verify_at=NULL, verified_at=NULL
                WHERE id=?""",
                (now, endpoint_url, confirmed_identity, settings_revision, now, delivery_id),
            )
            updated = db.execute(
                "SELECT * FROM external_deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
        return self._record(updated)

    def dismiss(self, delivery_ids: list[str]) -> int:
        """Stop tracking selected failed or held requests while retaining their history."""
        if not 1 <= len(delivery_ids) <= 100:
            raise ValueError("Select between 1 and 100 deliveries")
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.executemany(
                """UPDATE external_deliveries SET dismissed_at=?, updated=?
                WHERE id=? AND dismissed_at IS NULL AND state IN ('failed','review')""",
                [(now, now, delivery_id) for delivery_id in delivery_ids],
            )
            return cursor.rowcount

    def list_deliveries(
        self, *, state: DeliveryState | None = None, limit: int = 100
    ) -> list[DeliveryRecord]:
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid limit")
        with self.jobs._connect() as db:
            if state is not None:
                rows = db.execute(
                    """SELECT * FROM external_deliveries WHERE state=?
                    ORDER BY created, id LIMIT ?""",
                    (state, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT * FROM external_deliveries
                    ORDER BY dismissed_at IS NOT NULL, created, id LIMIT ?""",
                    (limit,),
                ).fetchall()
        return [self._record(row) for row in rows]

    def connection_status(self) -> dict[str, Any]:
        """Return masked adapter status and queue counts; never exposes credentials."""
        snap = self.settings.snapshot()
        with self.jobs._connect() as db:
            counts = {
                (row["adapter"], row["state"]): row["n"]
                for row in db.execute(
                    """SELECT adapter, state, COUNT(*) AS n
                    FROM external_deliveries WHERE dismissed_at IS NULL
                    GROUP BY adapter, state"""
                ).fetchall()
            }
        result: dict[str, Any] = {}
        for service, adapter, cred in (
            ("kapowarr", "kapowarr_refresh", "kapowarr_api_key"),
            ("kavita", "kavita_scan", "kavita_api_key"),
        ):
            cfg = snap["settings"][service]
            result[service] = {
                "enabled": bool(cfg["enabled"]),
                "endpoint_configured": bool(cfg["url"]),
                "credential_status": snap["credentials"][cred],
                "confirmed_identity": cfg["confirmed_identity"],
                "pending_verification": counts.get((adapter, "pending_verification"), 0),
                "eligible": counts.get((adapter, "eligible"), 0),
                "accepted": counts.get((adapter, "accepted"), 0),
                "failed": counts.get((adapter, "failed"), 0),
                "review": counts.get((adapter, "review"), 0),
            }
        return result

    def _mark_accepted(self, delivery_id: str, *, schedule_verify: bool = False) -> None:
        now = self._clock()
        next_verify_at = now + self._verify_delay if schedule_verify else None
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE external_deliveries
                SET state='accepted', last_error=NULL, updated=?, accepted_at=?,
                    refresh_state='accepted', verify_attempts=0,
                    next_verify_at=?, verified_at=NULL
                WHERE id=?""",
                (now, now, next_verify_at, delivery_id),
            )

    def _mark_refresh_verified(self, delivery_id: str) -> None:
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE external_deliveries
                SET refresh_state='verified', last_error=NULL, updated=?,
                    next_verify_at=NULL, verified_at=?
                WHERE id=?""",
                (now, now, delivery_id),
            )

    def _mark_review(self, delivery_id: str, reason: str) -> None:
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE external_deliveries
                SET state='review', last_error=?, updated=?
                WHERE id=?""",
                (reason, now, delivery_id),
            )

    def _record_failure(self, record: DeliveryRecord, reason: str) -> str:
        now = self._clock()
        attempts = record.attempts + 1
        if attempts >= record.max_attempts:
            with self.jobs._connect() as db:
                db.execute(
                    """UPDATE external_deliveries
                    SET state='failed', attempts=?, last_error=?, updated=?
                    WHERE id=?""",
                    (attempts, reason, now, record.id),
                )
            return "failed"
        delay = min(_MAX_BACKOFF_SECONDS, self._base_backoff * (2 ** (attempts - 1)))
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE external_deliveries
                SET attempts=?, next_attempt_at=?, last_error=?, updated=?
                WHERE id=?""",
                (attempts, now + delay, reason, now, record.id),
            )
        return "retried"

    @staticmethod
    def _find_library(config: Mapping[str, Any], library_id: str) -> Mapping[str, Any]:
        for lib in config["libraries"]:
            if lib["id"] == library_id:
                return lib
        raise KeyError("Unknown library")

    @staticmethod
    def _record(row) -> DeliveryRecord:
        return DeliveryRecord(
            id=row["id"],
            adapter=row["adapter"],
            library_id=row["library_id"],
            target_key=row["target_key"],
            job_id=row["job_id"],
            endpoint_url=row["endpoint_url"],
            confirmed_identity=row["confirmed_identity"],
            settings_revision=row["settings_revision"],
            state=row["state"],
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            next_attempt_at=row["next_attempt_at"],
            last_error=row["last_error"],
            created=row["created"],
            updated=row["updated"],
            accepted_at=row["accepted_at"],
            dismissed_at=row["dismissed_at"],
            grouping_changed=bool(row["grouping_changed"]),
            expected_series=row["expected_series"],
            expected_issue=row["expected_issue"],
            refresh_state=row["refresh_state"],
            verify_attempts=row["verify_attempts"],
            next_verify_at=row["next_verify_at"],
            verified_at=row["verified_at"],
            kavita_library_id=row["kavita_library_id"],
        )
