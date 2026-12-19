"""Persistent scheduler, webhook verification, and reconciliation lifecycle."""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from comicforge.core import scheduling
from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore
from comicforge.integrations.kapowarr import KapowarrClient
from comicforge.integrations.kapowarr.client import read_secret
from comicforge.integrations.kapowarr.webhook import ImportWebhook
from comicforge.modules.tag.reconciliation import (
    KapowarrReconciler,
    ReconciliationReport,
)

_SCHEMA_VERSION = 1
_REDACTED_PATH = "/hooks/[redacted]"
_DEFAULT_STALE_SECONDS = 180.0
_MAX_PREVIEW_JOBS_PER_CYCLE = 100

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
        self._clock = clock or jobs.clock
        self._monotonic = monotonic
        self._stale_seconds = stale_seconds
        self._max_jobs_per_cycle = max_jobs_per_cycle

        self._owner_lock = threading.Lock()
        self._cycle_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._owner_id: str | None = None
        self._wake_reason: str | None = None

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
                last_status TEXT NOT NULL DEFAULT 'idle',
                last_error TEXT,
                next_cycle_at REAL,
                delay_reason TEXT,
                owner_id TEXT
            )""")
            db.execute(
                "INSERT OR IGNORE INTO runtime_lifecycle(singleton, last_status) VALUES (1, 'idle')"
            )

    def recover_on_startup(self) -> int:
        """Move any interrupted in-flight jobs to review; never blindly replay writes."""
        recovered = self.jobs.recover_interrupted()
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
            self.recover_on_startup()
            with self.jobs._connect() as db:
                db.execute(
                    "UPDATE runtime_lifecycle SET owner_id=?, last_heartbeat=? WHERE singleton=1",
                    (self._owner_id, self._clock()),
                )
            self._thread = threading.Thread(
                target=self._loop, name="comicforge-lifecycle", daemon=True
            )
            self._thread.start()
            return True

    def stop(self, *, timeout: float = 5.0) -> None:
        """Signal cooperative shutdown and wait up to timeout seconds for the loop to exit."""
        with self._owner_lock:
            thread = self._thread
            owner_id = self._owner_id
            self._stop_event.set()
            self._wake_event.set()
        if thread is not None:
            thread.join(timeout=timeout)
        with self._owner_lock:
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
            return not already_pending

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
        self.wake("webhook")

    def heartbeat(self) -> None:
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute(
                "UPDATE runtime_lifecycle SET last_heartbeat=? WHERE singleton=1",
                (now,),
            )

    def status(self) -> dict[str, Any]:
        """Return persisted runtime status, health, and stale indicators without secrets."""
        now = self._clock()
        with self.jobs._connect() as db:
            row = db.execute("SELECT * FROM runtime_lifecycle WHERE singleton=1").fetchone()
        is_running = self.running
        last_heartbeat = row["last_heartbeat"] if row else None
        last_status = row["last_status"] if row else "idle"
        stale = bool(
            is_running and (last_heartbeat is None or (now - last_heartbeat) > self._stale_seconds)
        )
        healthy = last_status != "failed" and not stale
        return {
            "running": is_running,
            "healthy": healthy,
            "stale": stale,
            "last_heartbeat": last_heartbeat,
            "last_cycle_started": row["last_cycle_started"] if row else None,
            "last_cycle_completed": row["last_cycle_completed"] if row else None,
            "last_success_at": row["last_success_at"] if row else None,
            "last_status": last_status,
            "last_error": row["last_error"] if row else None,
            "next_cycle_at": row["next_cycle_at"] if row else None,
            "delay_reason": row["delay_reason"] if row else None,
            "webhook_verified": self.is_webhook_verified(),
        }

    def run_cycle(self) -> CycleResult:
        """Run one bounded reconciliation + preview worker cycle using live saved settings."""
        with self._cycle_lock:
            self._wake_event.clear()
            started = self._clock()
            with self.jobs._connect() as db:
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET last_cycle_started=?, last_heartbeat=?, last_status='running'
                    WHERE singleton=1""",
                    (started, started),
                )

            try:
                cycle = self.settings.cycle_snapshot()
                config = cycle.settings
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
                    return self._finish_cycle(
                        status="disabled",
                        delay_seconds=None,
                        delay_reason="disabled",
                    )

                api_key_secret = cycle.credentials.get("kapowarr_api_key")
                api_key = api_key_secret.get_secret_value() if api_key_secret else None
                if not api_key:
                    return self._finish_cycle(
                        status="disabled",
                        delay_seconds=None,
                        delay_reason="disabled",
                    )

                client = self._client_factory(kapowarr["url"], api_key)
                reconciler = self._reconciler_factory(self.jobs, self.settings, client)
                report = reconciler.reconcile()

                jobs_run = 0
                if report.status == "completed":
                    while jobs_run < self._max_jobs_per_cycle and not self._stop_event.is_set():
                        job = reconciler.run_one()
                        if job is None:
                            break
                        jobs_run += 1

                webhook_secret = cycle.credentials.get("webhook_token")
                webhook_token = webhook_secret.get_secret_value() if webhook_secret else None
                webhook_seen = self.is_webhook_verified(webhook_token)

                failed = report.status == "failed" or any(
                    outcome.status == "failed" for outcome in report.outcomes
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
                    pending=scheduling.PendingWork(),
                    mode="preview",
                    failed=failed,
                    poll=poll,
                    settle=settle,
                    reconcile=reconcile,
                )
                if failed:
                    reason = "retry"
                    error = next(
                        (outcome.reason for outcome in report.outcomes if outcome.reason),
                        "reconciliation_failed",
                    )
                    return self._finish_cycle(
                        status="failed",
                        delay_seconds=delay,
                        delay_reason=reason,
                        report=report,
                        jobs_run=jobs_run,
                        error=error,
                    )
                if report.status == "disabled":
                    return self._finish_cycle(
                        status="disabled",
                        delay_seconds=None,
                        delay_reason="disabled",
                        report=report,
                    )

                if not webhook_seen:
                    reason = "fallback_poll"
                elif any(outcome.status == "settling" for outcome in report.outcomes):
                    reason = "settling"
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
                )
            except Exception:
                return self._finish_cycle(
                    status="failed",
                    delay_seconds=60.0,
                    delay_reason="retry",
                    error="lifecycle_cycle_failed",
                )

    def _finish_cycle(
        self,
        *,
        status: CycleStatus,
        delay_seconds: float | None,
        delay_reason: str,
        report: ReconciliationReport | None = None,
        jobs_run: int = 0,
        error: str | None = None,
    ) -> CycleResult:
        completed = self._clock()
        next_at = completed + delay_seconds if delay_seconds is not None else None
        with self.jobs._connect() as db:
            if status == "completed":
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET last_heartbeat=?, last_cycle_completed=?, last_success_at=?,
                        last_status=?, last_error=NULL, next_cycle_at=?, delay_reason=?
                    WHERE singleton=1""",
                    (completed, completed, completed, status, next_at, delay_reason),
                )
            else:
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET last_heartbeat=?, last_cycle_completed=?,
                        last_status=?, last_error=?, next_cycle_at=?, delay_reason=?
                    WHERE singleton=1""",
                    (completed, completed, status, error, next_at, delay_reason),
                )
        return CycleResult(
            status=status,
            delay_seconds=delay_seconds,
            delay_reason=delay_reason,
            report=report,
            jobs_run=jobs_run,
            error=error,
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
                heartbeat=self.heartbeat,
                healthy=outcome.status != "failed",
                monotonic=self._monotonic,
            )

    def _wait_for_wake(self, timeout: float) -> bool:
        if self._wake_event.wait(timeout=timeout):
            self._wake_event.clear()
            return True
        return False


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
