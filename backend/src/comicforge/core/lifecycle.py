"""Persistent scheduler, webhook verification, and reconciliation lifecycle."""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from comicforge.core import scheduling
from comicforge.core.jobs import JobStore
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.settings import SettingsStore
from comicforge.integrations.delivery import DeliveryCycleReport, ExternalDeliveryService
from comicforge.integrations.kapowarr import KapowarrClient
from comicforge.integrations.kapowarr.client import read_secret
from comicforge.integrations.kapowarr.webhook import ImportWebhook
from comicforge.integrations.kavita import KavitaClient
from comicforge.modules.audit.retention import ConfirmedRetentionMapping, RetentionService
from comicforge.modules.optimize.batches import OptimizationBatchService
from comicforge.modules.tag.jobs import ForgeTagJobService
from comicforge.modules.tag.reconciliation import (
    KapowarrReconciler,
    ReconciliationReport,
)

_SCHEMA_VERSION = 1
_REDACTED_PATH = "/hooks/[redacted]"
_DEFAULT_STALE_SECONDS = 180.0
_DEFAULT_STARTUP_GRACE_SECONDS = 30.0
_DEFAULT_BUSY_GRACE_SECONDS = 600.0
_MAX_PREVIEW_JOBS_PER_CYCLE = 100

logger = logging.getLogger("comicforge.lifecycle")

CycleStatus = Literal["idle", "running", "completed", "failed", "disabled"]


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CycleResult:
    status: CycleStatus
    delay_seconds: float | None
    delay_reason: str
    report: ReconciliationReport | None = None
    jobs_run: int = 0
    error: str | None = None
    retention_status: str | None = None
    retention_error: str | None = None
    volumes_processed: int = 0
    batches_processed: int = 0


class RuntimeLifecycle:
    """Single-owner Core scheduler loop consuming saved settings at cycle boundaries."""

    def __init__(
        self,
        jobs: JobStore,
        settings: SettingsStore,
        *,
        reconciler_factory: Callable[[JobStore, SettingsStore, KapowarrClient | None], Any]
        | None = None,
        client_factory: Callable[[str, str], KapowarrClient] | None = None,
        kavita_factory: Callable[[str, str], KavitaClient] | None = None,
        notifier_factory: Callable[[str | None], DiscordNotifier] | None = None,
        retention_mappings_provider: Callable[[], list[ConfirmedRetentionMapping]] | None = None,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        stale_seconds: float = _DEFAULT_STALE_SECONDS,
        max_jobs_per_cycle: int = _MAX_PREVIEW_JOBS_PER_CYCLE,
    ) -> None:
        self.jobs = jobs
        self.settings = settings
        self._reconciler_factory = reconciler_factory or (
            lambda job_store, setting_store, client: KapowarrReconciler(
                job_store, setting_store, client
            )
        )
        self._client_factory = client_factory or (lambda url, key: KapowarrClient(url, key))
        self._kavita_factory = kavita_factory or (lambda url, key: KavitaClient(url, key))
        self._notifier_factory = notifier_factory
        self._retention_mappings_provider = retention_mappings_provider
        self._clock = clock or jobs.clock
        self._monotonic = monotonic
        self._stale_seconds = stale_seconds
        self._max_jobs_per_cycle = max_jobs_per_cycle
        self.deliveries = ExternalDeliveryService(
            self.jobs,
            self.settings,
            kapowarr_factory=self._client_factory,
            kavita_factory=self._kavita_factory,
            clock=self._clock,
        )
        self.retention = RetentionService(
            self.jobs,
            self.settings,
            kavita_factory=self._kavita_factory,
            kapowarr_factory=self._client_factory,
            deliveries=self.deliveries,
            notifier_factory=self._notifier_factory,
            clock=self._clock,
        )
        self.optimize = OptimizationBatchService(
            self.jobs,
            self.settings,
            kavita_factory=self._kavita_factory,
            clock=self._clock,
        )

        self._owner_lock = threading.Lock()
        self._cycle_lock = threading.Lock()
        self._progress_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._optimize_wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._optimize_thread: threading.Thread | None = None
        self._owner_id: str | None = None
        self._wake_reason: str | None = None
        self._started_once = False
        self._logged_settings_revision: int | None = None
        self._reported_stalled_cycle: float | None = None
        self._started_at: float | None = None
        self._idle_heartbeat: float | None = None
        self._cycle_progress: dict[str, Any] = {
            "phase": "idle",
            "volumes_processed": 0,
            "volumes_total": 0,
            "batches_processed": 0,
            "archives_inspected": 0,
            "last_archive_activity_at": None,
        }

        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS runtime_lifecycle_schema (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                version INTEGER NOT NULL
            )""")
            db.execute("INSERT OR IGNORE INTO runtime_lifecycle_schema VALUES (1,?)", (1,))
            version = db.execute("SELECT version FROM runtime_lifecycle_schema").fetchone()[0]
            if version != _SCHEMA_VERSION:
                raise ValueError("Unsupported runtime lifecycle schema")
            db.execute("""CREATE TABLE IF NOT EXISTS runtime_lifecycle (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                webhook_token_hash TEXT,
                webhook_verified_at REAL,
                last_heartbeat REAL,
                last_cycle_started REAL,
                last_cycle_completed REAL,
                last_success_at REAL,
                last_failed_at REAL,
                last_failed_error TEXT,
                last_status TEXT NOT NULL DEFAULT 'idle',
                last_error TEXT,
                next_cycle_at REAL,
                delay_reason TEXT,
                owner_id TEXT
            )""")
            cols = {r[1] for r in db.execute("PRAGMA table_info(runtime_lifecycle)").fetchall()}
            if "last_failed_at" not in cols:
                db.execute("ALTER TABLE runtime_lifecycle ADD COLUMN last_failed_at REAL")
            if "last_failed_error" not in cols:
                db.execute("ALTER TABLE runtime_lifecycle ADD COLUMN last_failed_error TEXT")
            db.execute(
                "INSERT OR IGNORE INTO runtime_lifecycle(singleton, last_status) VALUES (1, 'idle')"
            )

    def recover_on_startup(self) -> int:
        """Move any interrupted in-flight jobs to review; never blindly replay writes."""
        recovered = self.jobs.recover_interrupted()
        self.optimize.recover_on_startup()
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE runtime_lifecycle
                SET last_heartbeat=?, delay_reason=COALESCE(delay_reason, 'startup')
                WHERE singleton=1""",
                (now,),
            )
        return recovered

    def start(self) -> bool:
        """Start the single-owner background scheduler thread if not already running."""
        with self._owner_lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._wake_event.clear()
            self._owner_id = uuid.uuid4().hex
            self._wake_reason = "startup"
            self._started_once = True
            self._started_at = self._clock()
            self._idle_heartbeat = None
            recovered = self.recover_on_startup()
            with self.jobs._connect() as db:
                db.execute(
                    "UPDATE runtime_lifecycle SET owner_id=?, last_heartbeat=? WHERE singleton=1",
                    (self._owner_id, self._clock()),
                )
            self._thread = threading.Thread(
                target=self._loop, name="comicforge-lifecycle", daemon=True
            )
            self._optimize_wake_event.clear()
            self._optimize_thread = threading.Thread(
                target=self._optimize_loop, name="comicforge-optimize", daemon=True
            )
            logger.info(
                "ComicForge scheduler starting (recovered interrupted jobs: %d)",
                recovered,
            )
            self._thread.start()
            self._optimize_thread.start()
            return True

    def stop(self, *, timeout: float = 5.0) -> None:
        """Signal cooperative shutdown and wait up to timeout seconds for the loop to exit."""
        with self._owner_lock:
            thread = self._thread
            opt_thread = self._optimize_thread
            owner_id = self._owner_id
            self._stop_event.set()
            self._wake_event.set()
            self._optimize_wake_event.set()
        if thread is not None:
            thread.join(timeout=timeout)
        if opt_thread is not None:
            opt_thread.join(timeout=timeout)
        with self._owner_lock:
            if opt_thread is None or not opt_thread.is_alive():
                self._optimize_thread = None
            if thread is None or not thread.is_alive():
                self._thread = None
                self._owner_id = None
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE runtime_lifecycle SET owner_id=NULL
                        WHERE singleton=1 AND owner_id=?""",
                        (owner_id,),
                    )

    @property
    def running(self) -> bool:
        with self._owner_lock:
            return self._thread is not None and self._thread.is_alive()

    def wake(self, reason: str = "manual") -> bool:
        """Request an immediate reconciliation cycle without overlapping active cycles."""
        if not isinstance(reason, str) or not reason:
            raise ValueError("Invalid wake reason")
        with self._owner_lock:
            already_pending = self._wake_event.is_set()
            self._wake_reason = reason
            self._wake_event.set()
            if reason == "settings_changed":
                self._optimize_wake_event.set()
            return not already_pending

    def wake_optimize(self, reason: str = "manual") -> None:
        """Wake the independent ForgeOptimize worker loop."""
        if not isinstance(reason, str) or not reason:
            raise ValueError("Invalid wake reason")
        self._optimize_wake_event.set()

    def current_webhook_token(self, environ: Mapping[str, str] | None = None) -> str | None:
        token = self.settings.credential("webhook_token")
        if token:
            return token
        env_token = read_secret("WEBHOOK_TOKEN", required=False, environ=environ)
        return env_token or None

    def is_webhook_verified(self, token: str | None = None) -> bool:
        active = token if token is not None else self.current_webhook_token()
        if not active or len(active) < 24:
            return False
        expected = _token_hash(active)
        with self.jobs._connect() as db:
            row = db.execute(
                "SELECT webhook_token_hash FROM runtime_lifecycle WHERE singleton=1"
            ).fetchone()
        return bool(row and row["webhook_token_hash"] == expected)

    def record_webhook_event(self, token: str) -> None:
        """Persist webhook verification scoped to the token hash and wake reconciliation."""
        if not token or len(token) < 24:
            raise ValueError("Invalid webhook token")
        now = self._clock()
        digest = _token_hash(token)
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE runtime_lifecycle
                SET webhook_token_hash=?, webhook_verified_at=?, last_heartbeat=?
                WHERE singleton=1""",
                (digest, now, now),
            )
        logger.info("Inbound webhook received and verified; waking reconciliation")
        self.wake("webhook")

    def heartbeat(self) -> None:
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute(
                "UPDATE runtime_lifecycle SET last_heartbeat=? WHERE singleton=1",
                (now,),
            )

    def _record_idle_heartbeat(self) -> None:
        self._idle_heartbeat = self._clock()

    def _last_heartbeat(self, row: sqlite3.Row | None) -> float | None:
        persisted = row["last_heartbeat"] if row else None
        idle = self._idle_heartbeat
        if row and self._owner_id and row["owner_id"] == self._owner_id and idle is not None:
            return idle if persisted is None else max(idle, persisted)
        return persisted

    def _set_progress(
        self,
        *,
        phase: str | None = None,
        volumes_processed: int | None = None,
        volumes_total: int | None = None,
        batches_processed: int | None = None,
        archives_inspected: int | None = None,
        last_archive_activity_at: float | None = None,
        reset_archive_activity: bool = False,
    ) -> dict[str, Any]:
        with self._progress_lock:
            if phase is not None:
                self._cycle_progress["phase"] = phase
            if volumes_processed is not None:
                self._cycle_progress["volumes_processed"] = volumes_processed
            if volumes_total is not None:
                self._cycle_progress["volumes_total"] = volumes_total
            if batches_processed is not None:
                self._cycle_progress["batches_processed"] = batches_processed
            if reset_archive_activity:
                self._cycle_progress["archives_inspected"] = 0
                self._cycle_progress["last_archive_activity_at"] = None
            else:
                if archives_inspected is not None:
                    self._cycle_progress["archives_inspected"] = archives_inspected
                if last_archive_activity_at is not None:
                    self._cycle_progress["last_archive_activity_at"] = last_archive_activity_at
            return dict(self._cycle_progress)

    def _invoke_reconcile(
        self,
        reconciler: Any,
        *,
        stopping: Callable[[], bool],
        on_progress: Callable[[int, int], None],
        on_phase_progress: Callable[[str, int, int, int], None] | None = None,
        on_archive_activity: Callable[[bool], None] | None = None,
    ) -> ReconciliationReport:
        params = inspect.signature(reconciler.reconcile).parameters
        has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_varkw or "stopping" in params:
            kwargs["stopping"] = stopping
        if has_varkw or "on_progress" in params:
            kwargs["on_progress"] = on_progress
        if on_phase_progress is not None and (has_varkw or "on_phase_progress" in params):
            kwargs["on_phase_progress"] = on_phase_progress
        if on_archive_activity is not None and (has_varkw or "on_archive_activity" in params):
            kwargs["on_archive_activity"] = on_archive_activity
        return reconciler.reconcile(**kwargs)

    def status(self) -> dict[str, Any]:
        """Return persisted runtime status, health, and stale indicators without secrets."""
        now = self._clock()
        with self.jobs._connect() as db:
            row = db.execute("SELECT * FROM runtime_lifecycle WHERE singleton=1").fetchone()
        with self._progress_lock:
            progress = dict(self._cycle_progress)
        is_running = self.running
        last_heartbeat = self._last_heartbeat(row)
        last_status = row["last_status"] if row else "idle"
        stale = bool(
            is_running and (last_heartbeat is None or (now - last_heartbeat) > self._stale_seconds)
        )
        healthy = last_status != "failed" and not stale
        next_cycle_at = row["next_cycle_at"] if row else None
        next_run_seconds = (
            max(0.0, round(next_cycle_at - now, 1)) if next_cycle_at is not None else None
        )
        return {
            "running": is_running,
            "healthy": healthy,
            "stale": stale,
            "last_heartbeat": last_heartbeat,
            "last_cycle_started": row["last_cycle_started"] if row else None,
            "last_cycle_completed": row["last_cycle_completed"] if row else None,
            "last_success_at": row["last_success_at"] if row else None,
            "last_failed_at": row["last_failed_at"] if row else None,
            "last_failed_error": row["last_failed_error"] if row else None,
            "last_status": last_status,
            "last_error": row["last_error"] if row else None,
            "next_cycle_at": next_cycle_at,
            "next_run_seconds": next_run_seconds,
            "delay_reason": row["delay_reason"] if row else None,
            "webhook_verified": self.is_webhook_verified(),
            "webhook_last_received": row["webhook_verified_at"] if row else None,
            "cycle_progress": progress,
        }

    def readiness(self) -> tuple[int, dict[str, Any]]:
        """Cheap, zero-network readiness check for Uptime Kuma / monitors (HTTP 200 vs 503)."""
        now = self._clock()
        try:
            with self.jobs._connect() as db:
                row = db.execute("SELECT * FROM runtime_lifecycle WHERE singleton=1").fetchone()
                failed_delivery = db.execute(
                    """SELECT 1 FROM external_deliveries
                    WHERE dismissed_at IS NULL AND state IN ('failed','review') LIMIT 1"""
                ).fetchone()
                ret_row = db.execute(
                    "SELECT status FROM retention_last_run WHERE singleton=1"
                ).fetchone()
                ret_last_status = ret_row["status"] if ret_row else "off"
        except Exception:
            return (
                503,
                {
                    "status": "unhealthy",
                    "ready": False,
                    "storage": "unavailable",
                    "scheduler": "unknown",
                    "cycle_status": "unknown",
                },
            )

        last_heartbeat = self._last_heartbeat(row)
        last_cycle_started = row["last_cycle_started"] if row else None
        last_status = row["last_status"] if row else "idle"
        is_running = self.running
        crashed = bool(self._started_once and not is_running and not self._stop_event.is_set())

        if crashed:
            return (
                503,
                {
                    "status": "unhealthy",
                    "ready": False,
                    "storage": "ok",
                    "scheduler": "crashed",
                    "cycle_status": last_status,
                },
            )

        if last_status == "failed" or ret_last_status == "failed":
            return (
                503,
                {
                    "status": "unhealthy",
                    "ready": False,
                    "storage": "ok",
                    "scheduler": "running" if is_running else "not_started",
                    "cycle_status": "failed" if last_status == "failed" else last_status,
                },
            )

        # Allow startup grace before first heartbeat.
        if (
            is_running
            and last_heartbeat is None
            and self._started_at is not None
            and (now - self._started_at) <= _DEFAULT_STARTUP_GRACE_SECONDS
        ):
            return (
                200,
                {
                    "status": "ok",
                    "ready": True,
                    "storage": "ok",
                    "scheduler": "starting",
                    "cycle_status": last_status,
                },
            )

        # Busy long-running cycle is healthy within busy grace window.
        busy_ok = bool(
            last_status == "running"
            and last_cycle_started is not None
            and (now - last_cycle_started) <= _DEFAULT_BUSY_GRACE_SECONDS
        )
        stale = bool(
            is_running
            and not busy_ok
            and (last_heartbeat is None or (now - last_heartbeat) > self._stale_seconds)
        )
        if stale:
            if self._reported_stalled_cycle != (last_cycle_started or 0.0):
                self._reported_stalled_cycle = last_cycle_started or 0.0
                logger.warning(
                    "Scheduler stalled: cycle=%s phase=%s; no recent progress heartbeat",
                    last_status,
                    self._cycle_progress.get("phase", "unknown"),
                )
            return (
                503,
                {
                    "status": "unhealthy",
                    "ready": False,
                    "storage": "ok",
                    "scheduler": "stalled",
                    "cycle_status": last_status,
                },
            )

        self._reported_stalled_cycle = None
        scheduler_state = (
            "disabled"
            if last_status == "disabled"
            else ("running" if is_running else "not_started")
        )
        degraded = failed_delivery is not None or ret_last_status in ("review", "skipped")
        overall = "degraded" if degraded else "ok"
        return (
            200,
            {
                "status": overall,
                "ready": True,
                "storage": "ok",
                "scheduler": scheduler_state,
                "cycle_status": last_status,
            },
        )

    def run_cycle(self) -> CycleResult:
        """Run one bounded reconciliation + preview worker cycle using live saved settings."""
        with self._cycle_lock:
            self._wake_event.clear()
            started = self._clock()
            self._set_progress(
                phase="starting",
                volumes_processed=0,
                volumes_total=0,
                batches_processed=0,
                reset_archive_activity=True,
            )
            logger.info("Lifecycle cycle started", extra={"event": "cycle_start"})
            with self.jobs._connect() as db:
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET last_cycle_started=?, last_heartbeat=?, last_status='running'
                    WHERE singleton=1""",
                    (started, started),
                )

            reconcile_batches = 0
            reconcile_volumes = 0
            try:
                cycle = self.settings.cycle_snapshot()
                config = cycle.settings
                if self._logged_settings_revision != cycle.revision:
                    logger.info(
                        "Runtime configuration: mode=%s libraries=%d polling=%ss "
                        "ForgeTag=%s retention=%s Kapowarr=%s Kavita=%s Discord=%s",
                        config["processing_mode"],
                        len(config["libraries"]),
                        config["poll_seconds"],
                        "enabled" if config["modules"]["forgetag"] else "off",
                        config["retention"]["mode"],
                        "enabled" if config["kapowarr"]["enabled"] else "off",
                        "enabled" if config["kavita"]["enabled"] else "off",
                        "enabled" if config["discord_enabled"] else "off",
                    )
                    self._logged_settings_revision = cycle.revision
                poll = float(config["poll_seconds"])
                settle = float(config["settle_seconds"])
                reconcile = (
                    float(config["reconcile_seconds"])
                    if config["reconcile_seconds"] is not None
                    else 0.0
                )
                kapowarr = config["kapowarr"]
                forgetag_enabled = bool(config["modules"]["forgetag"])
                if not forgetag_enabled or not kapowarr["enabled"] or not kapowarr["url"]:
                    logger.warning(
                        "Processing paused: enable ForgeTag and configure an enabled Kapowarr "
                        "connection in Settings"
                    )
                    return self._finish_cycle(
                        status="disabled",
                        delay_seconds=None,
                        delay_reason="disabled",
                    )

                api_key_secret = cycle.credentials.get("kapowarr_api_key")
                api_key = api_key_secret.get_secret_value() if api_key_secret else None
                if not api_key:
                    logger.warning("Processing paused: add the Kapowarr API key in Settings")
                    return self._finish_cycle(
                        status="disabled",
                        delay_seconds=None,
                        delay_reason="disabled",
                    )

                last_hb_mono = self._monotonic()
                last_archive_signal_mono = float("-inf")
                archives_inspected = 0
                last_phase = "starting"

                def _bounded_heartbeat(*, force: bool = False) -> None:
                    nonlocal last_hb_mono
                    now_mono = self._monotonic()
                    if force or (now_mono - last_hb_mono) >= 2.0:
                        self.heartbeat()
                        last_hb_mono = now_mono

                def _on_archive_activity(completed: bool) -> None:
                    """Record real observed archive inspection work (never driven by heartbeats)."""
                    nonlocal archives_inspected, last_archive_signal_mono
                    now_mono = self._monotonic()
                    if completed:
                        archives_inspected += 1
                        last_archive_signal_mono = now_mono
                        self._set_progress(
                            archives_inspected=archives_inspected,
                            last_archive_activity_at=self._clock(),
                        )
                    elif (now_mono - last_archive_signal_mono) >= 1.0:
                        last_archive_signal_mono = now_mono
                        self._set_progress(last_archive_activity_at=self._clock())

                def _on_reconcile_progress(processed: int, total: int) -> None:
                    nonlocal reconcile_batches, reconcile_volumes
                    if processed > 0:
                        reconcile_batches += 1
                    reconcile_volumes = processed
                    self._set_progress(
                        phase="snapshot_fetch",
                        volumes_processed=processed,
                        volumes_total=total,
                        batches_processed=reconcile_batches,
                    )
                    _bounded_heartbeat(force=True)
                    logger.info(
                        "Reconciliation snapshot progress: %d/%d volumes (%d batches)",
                        processed,
                        total,
                        reconcile_batches,
                        extra={
                            "event": "reconcile_progress",
                            "volumes_processed": processed,
                            "volumes_total": total,
                            "batches_processed": reconcile_batches,
                        },
                    )

                def _on_phase_progress(
                    phase: str, processed: int, total: int, batches: int
                ) -> None:
                    nonlocal last_phase
                    phase_changed = phase != last_phase
                    last_phase = phase
                    self._set_progress(
                        phase=phase,
                        volumes_processed=processed,
                        volumes_total=total,
                        batches_processed=batches,
                    )
                    _bounded_heartbeat(force=phase_changed)
                    if phase_changed:
                        logger.info(
                            "Reconciliation phase: %s (%d/%d, batches=%d)",
                            phase,
                            processed,
                            total,
                            batches,
                        )

                client = self._client_factory(kapowarr["url"], api_key)
                reconciler = self._reconciler_factory(self.jobs, self.settings, client)
                report = self._invoke_reconcile(
                    reconciler,
                    stopping=self._stop_event.is_set,
                    on_progress=_on_reconcile_progress,
                    on_phase_progress=_on_phase_progress,
                    on_archive_activity=_on_archive_activity,
                )
                volumes_processed = (
                    len(report.volume_ids) if report.volume_ids else reconcile_volumes
                )
                batches_processed = report.batches_processed or reconcile_batches

                mode: scheduling.Mode = (
                    "write" if config["processing_mode"] == "write" else "preview"
                )
                jobs_run = 0
                completed_previews = []
                if report.status == "completed":
                    self._set_progress(
                        phase="job_processing",
                        volumes_processed=0,
                        volumes_total=self._max_jobs_per_cycle,
                        batches_processed=batches_processed,
                    )
                    _bounded_heartbeat(force=True)
                    while jobs_run < self._max_jobs_per_cycle and not self._stop_event.is_set():
                        job = reconciler.run_one()
                        if job is None:
                            break
                        jobs_run += 1
                        self._set_progress(
                            phase="job_processing",
                            volumes_processed=jobs_run,
                            volumes_total=self._max_jobs_per_cycle,
                            batches_processed=batches_processed,
                        )
                        _bounded_heartbeat(force=(jobs_run % 25 == 0))
                        if job.status == "completed":
                            completed_previews.append(job)

                # In explicit write mode, promote confirmed previews to pinned write jobs,
                # record pre-mutation delivery intents, and run only ForgeTag write/rollback jobs.
                write_files: list[dict[str, str | int]] = []
                delivery_report = DeliveryCycleReport()
                if mode == "write" and report.status == "completed":
                    tag_service = ForgeTagJobService(self.jobs, self.settings)
                    libraries_by_id = {lib["id"]: lib for lib in config["libraries"]}
                    for preview_job in completed_previews:
                        action = (preview_job.result or {}).get("action")
                        if action not in ("proposed", "conversion_required"):
                            continue
                        if action == "conversion_required" and not config["convert_cbr"]:
                            continue
                        if self._has_active_or_review_write(
                            preview_job.library_id, preview_job.relative_path
                        ):
                            continue
                        vol = preview_job.payload.get("volume") or {}
                        iss = preview_job.payload.get("issue") or {}
                        confirmation = {
                            "title": vol.get("title"),
                            "year": vol.get("year"),
                            "comicvine_id": vol.get("comicvine_id"),
                            "issue_number": iss.get("issue_number"),
                        }
                        try:
                            write_job = tag_service.enqueue_confirmed(
                                preview_job.library_id,
                                preview_job.relative_path,
                                confirmation,
                            )
                        except (OSError, PermissionError, ValueError):
                            continue
                        self._record_write_delivery_intents(
                            write_job.id,
                            preview_job.library_id,
                            preview_job.relative_path,
                            vol.get("id"),
                            libraries_by_id.get(preview_job.library_id, {}),
                            config,
                        )

                    # Drain ONLY ForgeTag automatic & rollback jobs; keep flow jobs isolated.
                    write_jobs_run = 0
                    with self.jobs.worker() as worker:
                        while (
                            write_jobs_run < self._max_jobs_per_cycle
                            and not self._stop_event.is_set()
                        ):
                            done = worker.run_one(
                                tag_service.handlers(),
                                kinds=("forgetag.automatic", "forgetag.rollback"),
                            )
                            if done is None:
                                break
                            write_jobs_run += 1
                            jobs_run += 1
                            done_action = (done.result or {}).get("action")
                            if done.status == "completed" and done_action in (
                                "written",
                                "converted",
                            ):
                                row: dict[str, str | int] = {
                                    "file": done.relative_path,
                                    "status": str(done_action),
                                }
                                volume_id = done.payload.get("comicvine_id")
                                if type(volume_id) is int and volume_id > 0:
                                    row["comicvine_id"] = volume_id
                                write_files.append(row)
                            elif done.status == "review":
                                write_files.append({"file": done.relative_path, "status": "review"})
                    if write_files:
                        written_n = sum(1 for f in write_files if f["status"] == "written")
                        converted_n = sum(1 for f in write_files if f["status"] == "converted")
                        review_n = sum(1 for f in write_files if f["status"] == "review")
                        logger.info(
                            "Write batch finished: written=%d converted=%d review=%d",
                            written_n,
                            converted_n,
                            review_n,
                        )

                    # Deliver eligible external Kapowarr refreshes and Kavita folder scans.
                    delivery_report = self.deliveries.deliver_pending()
                    if (
                        delivery_report.accepted
                        or delivery_report.retried
                        or delivery_report.failed
                        or delivery_report.review
                    ):
                        logger.info(
                            "External deliveries: accepted=%d retrying=%d failed=%d review=%d",
                            len(delivery_report.accepted),
                            len(delivery_report.retried),
                            len(delivery_report.failed),
                            len(delivery_report.review),
                        )

                # Opt-in retention (off by default; preview cannot delete; write uses #81 guards).
                ret_mode = config["retention"]["mode"]
                retention_status: str = "off"
                retention_error: str | None = None
                if ret_mode == "off":
                    self.retention.record_run_status(status="off", mode="off")
                elif ret_mode == "write" and mode != "write":
                    retention_status = "skipped"
                    retention_error = "processing_mode_is_preview"
                    self.retention.record_run_status(
                        status="skipped",
                        mode="write",
                        error=retention_error,
                    )
                else:
                    mapping_failed = False
                    mapping_review: tuple[dict[str, Any], ...] = ()
                    kavita_inv: list[dict[str, Any]] | None = None
                    ret_mappings: list[ConfirmedRetentionMapping] = []
                    if self._retention_mappings_provider is not None:
                        ret_mappings = list(self._retention_mappings_provider())
                    else:
                        retention_batches = 0

                        def _on_retention_progress(processed: int, total: int) -> None:
                            nonlocal retention_batches
                            if processed > 0:
                                retention_batches += 1
                            self._set_progress(
                                phase="retention_snapshot",
                                volumes_processed=processed,
                                volumes_total=total,
                                batches_processed=retention_batches,
                            )
                            self.heartbeat()
                            logger.info(
                                "Retention snapshot progress: %d/%d volumes (%d batches)",
                                processed,
                                total,
                                retention_batches,
                                extra={
                                    "event": "retention_progress",
                                    "volumes_processed": processed,
                                    "volumes_total": total,
                                    "batches_processed": retention_batches,
                                },
                            )

                        mapping_res = self.retention.resolve_mappings(
                            cycle=cycle,
                            kapowarr=client,
                            stopping=self._stop_event.is_set,
                            on_progress=_on_retention_progress,
                        )
                        if mapping_res.status != "completed":
                            mapping_failed = True
                            retention_status = "failed"
                            retention_error = mapping_res.error or "retention_mapping_failed"
                            self.retention.record_run_status(
                                status="failed",
                                mode=ret_mode,
                                error=retention_error,
                                review=mapping_res.review,
                            )
                        else:
                            ret_mappings = list(mapping_res.mappings)
                            mapping_review = mapping_res.review
                            kavita_inv = mapping_res.kavita_inventory

                    if not mapping_failed:
                        if ret_mode == "preview":
                            ret_report: Any = self.retention.preview_cycle(
                                ret_mappings, kavita_inventory=kavita_inv
                            )
                        else:
                            ret_report = self.retention.write_cycle(
                                ret_mappings, authorized=True, kavita_inventory=kavita_inv
                            )
                            delivery_report = self.deliveries.deliver_pending()

                        if ret_report.status == "failed":
                            retention_status = "failed"
                            retention_error = ret_report.error or "retention_failed"
                            self.retention.record_run_status(
                                status="failed",
                                mode=ret_mode,
                                error=retention_error,
                                review=mapping_review,
                            )
                        else:
                            combined_review = tuple(mapping_review) + tuple(ret_report.review)
                            retention_status = "review" if combined_review else "completed"
                            self.retention.record_run_status(
                                status=retention_status,
                                mode=ret_mode,
                                error=None,
                                review=combined_review,
                            )
                            logger.info(
                                "Retention cycle %s: mode=%s review=%d",
                                retention_status,
                                ret_mode,
                                len(combined_review),
                            )

                # Compute real PendingWork for adaptive retry/poll scheduling.
                eligible_deliveries = self.deliveries.list_deliveries(state="eligible", limit=500)
                pending_work = scheduling.PendingWork(
                    refresh_keys=tuple(
                        dict.fromkeys(
                            d.target_key
                            for d in eligible_deliveries
                            if d.adapter == "kapowarr_refresh"
                        )
                    ),
                    folders=tuple(
                        dict.fromkeys(
                            d.target_key for d in eligible_deliveries if d.adapter == "kavita_scan"
                        )
                    ),
                )

                webhook_secret = cycle.credentials.get("webhook_token")
                webhook_token = webhook_secret.get_secret_value() if webhook_secret else None
                webhook_seen = self.is_webhook_verified(webhook_token)

                retention_failed = retention_status == "failed"
                failed = (
                    report.status == "failed"
                    or report.outcome_counts.get("failed", 0) > 0
                    or any(outcome.status == "failed" for outcome in report.outcomes)
                    or retention_failed
                )
                work_reports = [
                    scheduling.WorkReport(
                        Path(outcome.relative_path or "unknown"),
                        outcome.status
                        if outcome.status
                        in ("settling", "ready", "unchanged", "review", "failed", "completed")
                        else "completed",
                    )
                    for outcome in report.outcomes
                ]
                delay = scheduling.next_delay(
                    webhook_seen=webhook_seen,
                    report=work_reports,
                    pending=pending_work,
                    mode=mode,
                    failed=failed,
                    poll=poll,
                    settle=settle,
                    reconcile=reconcile,
                )

                # Emit best-effort deduplicated Discord state-transition notices.
                self._notify_cycle(
                    mode=mode,
                    report=report,
                    write_files=write_files,
                    delivery_report=delivery_report,
                    failed=failed,
                )

                if failed:
                    reason = "retry"
                    failed_outcome_reason = next(
                        (
                            outcome.reason
                            for outcome in report.outcomes
                            if outcome.status == "failed" and outcome.reason
                        ),
                        None,
                    )
                    error = (
                        retention_error
                        if retention_failed and retention_error
                        else failed_outcome_reason
                        or getattr(report, "error", None)
                        or "reconciliation_failed"
                    )
                    return self._finish_cycle(
                        status="failed",
                        delay_seconds=delay,
                        delay_reason=reason,
                        report=report,
                        jobs_run=jobs_run,
                        error=error,
                        retention_status=retention_status,
                        retention_error=retention_error,
                        volumes_processed=volumes_processed,
                        batches_processed=batches_processed,
                    )
                if report.status == "disabled":
                    return self._finish_cycle(
                        status="disabled",
                        delay_seconds=None,
                        delay_reason="disabled",
                        report=report,
                        volumes_processed=volumes_processed,
                        batches_processed=batches_processed,
                    )

                if not webhook_seen:
                    reason = "fallback_poll"
                elif report.outcome_counts.get("settling", 0) > 0 or any(
                    outcome.status == "settling" for outcome in report.outcomes
                ):
                    reason = "settling"
                elif mode == "write" and (pending_work.refresh_keys or pending_work.folders):
                    reason = "delivery_retry"
                elif delay is not None:
                    reason = "idle_reconcile"
                else:
                    reason = "event_only"

                return self._finish_cycle(
                    status="completed",
                    delay_seconds=delay,
                    delay_reason=reason,
                    report=report,
                    jobs_run=jobs_run,
                    retention_status=retention_status,
                    retention_error=retention_error,
                    volumes_processed=volumes_processed,
                    batches_processed=batches_processed,
                )
            except Exception as exc:
                exc_name = type(exc).__name__
                safe_error = (
                    f"lifecycle_cycle_failed:{exc_name}"
                    if exc_name.isascii() and exc_name.replace("_", "").isalnum()
                    else "lifecycle_cycle_failed"
                )
                return self._finish_cycle(
                    status="failed",
                    delay_seconds=60.0,
                    delay_reason="retry",
                    error=safe_error,
                    volumes_processed=reconcile_volumes,
                    batches_processed=reconcile_batches,
                )

    def _has_active_or_review_write(self, library_id: str, relative_path: str) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM jobs
                WHERE library_id=? AND relative_path=?
                AND kind IN ('forgetag.automatic','forgetag.rollback')
                AND status IN ('queued','running','review') LIMIT 1""",
                (library_id, relative_path),
            ).fetchone()
        return row is not None

    def _record_write_delivery_intents(
        self,
        job_id: str,
        library_id: str,
        relative_path: str,
        volume_id: Any,
        library_cfg: Mapping[str, Any],
        config: Mapping[str, Any],
    ) -> None:
        if (
            Path(relative_path).suffix.casefold() == ".cbr"
            and type(volume_id) is int
            and volume_id > 0
            and config["kapowarr"]["enabled"]
            and config["kapowarr"]["url"]
        ):
            try:
                self.deliveries.record_intent(
                    "kapowarr_refresh", library_id, str(volume_id), job_id=job_id
                )
            except (OSError, PermissionError, ValueError):
                pass
        folder = Path(relative_path).parent.as_posix()
        if (
            folder not in ("", ".")
            and config["kavita"]["enabled"]
            and config["kavita"]["url"]
            and library_cfg.get("kavita_root")
        ):
            try:
                self.deliveries.record_intent("kavita_scan", library_id, folder, job_id=job_id)
            except (OSError, PermissionError, ValueError):
                pass

    def _notify_cycle(
        self,
        *,
        mode: str,
        report: ReconciliationReport,
        write_files: list[dict[str, str | int]],
        delivery_report: DeliveryCycleReport,
        failed: bool,
    ) -> None:
        from comicforge.core.operations import OperationsService

        ops = OperationsService(
            self.jobs,
            self.settings,
            self,
            self.deliveries,
            notifier_factory=self._notifier_factory,
        )
        if failed:
            err = next(
                (o.reason for o in report.outcomes if o.reason),
                "reconciliation_failed",
            )
            ops.notify_cycle_transition(error=err)
            return
        files = list(write_files)
        for o in report.outcomes:
            if o.status == "review" and o.relative_path:
                files.append({"file": o.relative_path, "status": "review"})
        scan_request = "not_requested"
        if mode == "write":
            if delivery_report.retried or delivery_report.failed:
                scan_request = "pending_retry"
            elif delivery_report.accepted:
                scan_request = "accepted"
        ops.notify_cycle_transition(files, mode=mode, scan_request=scan_request)

    def _finish_cycle(
        self,
        *,
        status: CycleStatus,
        delay_seconds: float | None,
        delay_reason: str,
        report: ReconciliationReport | None = None,
        jobs_run: int = 0,
        error: str | None = None,
        retention_status: str | None = None,
        retention_error: str | None = None,
        volumes_processed: int = 0,
        batches_processed: int = 0,
    ) -> CycleResult:
        completed = self._clock()
        next_at = completed + delay_seconds if delay_seconds is not None else None
        self._set_progress(
            phase=status,
            volumes_processed=volumes_processed,
            volumes_total=volumes_processed if status == "completed" else None,
            batches_processed=batches_processed,
        )
        with self.jobs._connect() as db:
            if status == "completed":
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET last_heartbeat=?, last_cycle_completed=?, last_success_at=?,
                        last_status=?, last_error=NULL, next_cycle_at=?, delay_reason=?
                    WHERE singleton=1""",
                    (completed, completed, completed, status, next_at, delay_reason),
                )
            elif status == "failed":
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET last_heartbeat=?, last_cycle_completed=?,
                        last_failed_at=?, last_failed_error=?,
                        last_status=?, last_error=?, next_cycle_at=?, delay_reason=?
                    WHERE singleton=1""",
                    (
                        completed,
                        completed,
                        completed,
                        error,
                        status,
                        error,
                        next_at,
                        delay_reason,
                    ),
                )
            else:
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET last_heartbeat=?, last_cycle_completed=?,
                        last_status=?, last_error=?, next_cycle_at=?, delay_reason=?
                    WHERE singleton=1""",
                    (completed, completed, status, error, next_at, delay_reason),
                )
        log_extra = {
            "event": "cycle_end",
            "status": status,
            "volumes_processed": volumes_processed,
            "batches_processed": batches_processed,
            "jobs_run": jobs_run,
            "delay_seconds": delay_seconds,
            "delay_reason": delay_reason,
            "error": error,
            "retention_status": retention_status,
            "retention_error": retention_error,
        }
        if status == "failed":
            logger.error(
                "Lifecycle cycle failed: error=%s retention_error=%s volumes=%d batches=%d "
                "jobs=%d delay=%s delay_reason=%s",
                error,
                retention_error,
                volumes_processed,
                batches_processed,
                jobs_run,
                delay_seconds,
                delay_reason,
                extra=log_extra,
            )
        else:
            logger.info(
                "Lifecycle cycle %s: volumes=%d batches=%d jobs=%d delay=%s delay_reason=%s "
                "retention_status=%s",
                status,
                volumes_processed,
                batches_processed,
                jobs_run,
                delay_seconds,
                delay_reason,
                retention_status,
                extra=log_extra,
            )
        return CycleResult(
            status=status,
            delay_seconds=delay_seconds,
            delay_reason=delay_reason,
            report=report,
            jobs_run=jobs_run,
            error=error,
            retention_status=retention_status,
            retention_error=retention_error,
            volumes_processed=volumes_processed,
            batches_processed=batches_processed,
        )

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            outcome = self.run_cycle()
            if self._stop_event.is_set():
                return
            scheduling.wait_for_work(
                outcome.delay_seconds,
                stopping=self._stop_event.is_set,
                wait=self._wait_for_wake,
                heartbeat=self._record_idle_heartbeat,
                healthy=outcome.status != "failed",
                monotonic=self._monotonic,
            )

    def _wait_for_wake(self, timeout: float) -> bool:
        if self._wake_event.wait(timeout=timeout):
            self._wake_event.clear()
            return True
        return False

    def _optimize_loop(self) -> None:
        """Independent single-worker ForgeOptimize loop isolated from ForgeTag cycles."""
        while not self._stop_event.is_set():
            self._optimize_wake_event.clear()
            if self._stop_event.is_set():
                return
            poll_delay = 60.0
            try:
                config = self.settings.snapshot()["settings"]
                poll_delay = float(config["poll_seconds"])
                performance = config["optimize"]
                observer = self.optimize.reconcile_observers(
                    inventory_max_age=performance["observer_scan_interval_seconds"]
                )
                if not observer["enabled"]:
                    self._optimize_wake_event.wait()
                    continue
                pause = performance["archive_pause_seconds"]
                refresh_after = self._monotonic() + 30
                while not self._stop_event.is_set():
                    outcome = self.optimize.run_next_item()
                    if outcome is None:
                        break
                    if self._monotonic() >= refresh_after:
                        performance = self.settings.snapshot()["settings"]["optimize"]
                        pause = performance["archive_pause_seconds"]
                        refresh_after = self._monotonic() + 30
                    if pause and self._stop_event.wait(timeout=pause):
                        return
            except Exception:
                logger.exception("ForgeOptimize worker iteration failed")
            if self._stop_event.is_set():
                return
            wait_seconds = max(5.0, min(poll_delay, 60.0))
            self._optimize_wake_event.wait(timeout=wait_seconds)


class DynamicImportWebhook:
    """ASGI adapter that redacts token-bearing paths and reads the live saved webhook token."""

    def __init__(
        self,
        lifecycle: RuntimeLifecycle,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._lifecycle = lifecycle
        self._environ = environ

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        root_path = scope.get("root_path", "")
        sub_path = scope.get("path", "")
        full_path = (
            sub_path
            if sub_path.startswith("/hooks/")
            else f"{root_path.rstrip('/')}/{sub_path.lstrip('/')}"
        )
        # Redact the token-bearing path immediately so access logs never record the secret.
        scope["path"] = _REDACTED_PATH
        scope["raw_path"] = _REDACTED_PATH.encode("ascii")
        scope["query_string"] = b""

        token = self._lifecycle.current_webhook_token(
            os.environ if self._environ is None else self._environ
        )
        if not token or len(token) < 24:
            await send(
                {
                    "type": "http.response.start",
                    "status": 404,
                    "headers": [(b"content-length", b"0")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        inner_scope = dict(scope)
        inner_scope["path"] = full_path
        adapter = ImportWebhook(token, lambda: self._lifecycle.record_webhook_event(token))
        await adapter(inner_scope, receive, send)
