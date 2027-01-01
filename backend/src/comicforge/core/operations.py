"""Operational reports, Discord state-transition notices, and safe review actions."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from comicforge.core.jobs import Job, JobStore
from comicforge.core.lifecycle import RuntimeLifecycle
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.notifications.forgetag import ForgeTagNotificationAdapter
from comicforge.core.settings import SettingsStore
from comicforge.integrations.comicvine import volume_cover_url
from comicforge.integrations.delivery import DeliveryState, ExternalDeliveryService
from comicforge.modules.tag.jobs import ForgeTagJobService

_SAFE_ERROR_RE = re.compile(r"^[a-zA-Z0-9_.: -]{1,80}$")
_UNCERTAIN_ERRORS = frozenset({"interrupted", "publication_durability"})
ROLLBACK_LIMITATIONS = (
    "Metadata-only rollback restores ComicInfo.xml bytes only; it cannot restore "
    "original compressed archive bytes or removed CBR sources."
)
_LIBRARY_BUCKETS = (
    "settling",
    "unmapped",
    "review",
    "unchanged",
    "proposed",
    "written",
    "converted",
    "failed",
)


def sanitize_error(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if (
        _SAFE_ERROR_RE.fullmatch(text)
        and "/" not in text
        and "\\" not in text
        and "://" not in text
    ):
        return text
    return "operation_failed"


def _job_display_fields(job: Job) -> tuple[str | None, str | None]:
    payload = job.payload if isinstance(job.payload, dict) else {}
    volume = payload.get("volume") if isinstance(payload.get("volume"), dict) else {}
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    raw_title = payload.get("title") or volume.get("title")
    raw_issue = payload.get("issue_number")
    if raw_issue is None:
        raw_issue = issue.get("issue_number")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
    issue_number: str | None = None
    if isinstance(raw_issue, str) and raw_issue.strip():
        issue_number = raw_issue.strip()
    elif isinstance(raw_issue, (int, float)) and not isinstance(raw_issue, bool):
        issue_number = str(raw_issue)
    return title, issue_number


def _public_job(job: Job, *, uncertain_job_ids: set[str] | None = None) -> dict[str, Any]:
    result = job.result or {}
    rollback_eligible = (
        job.kind == "forgetag.automatic"
        and job.status == "completed"
        and result.get("action") == "written"
        and all(
            isinstance(result.get(k), str)
            for k in ("before_sha256", "sha256", "backup", "backup_sha256")
        )
    )
    uncertain = (job.error in _UNCERTAIN_ERRORS) or (
        uncertain_job_ids is not None and job.id in uncertain_job_ids
    )
    retry_eligible = job.status in ("review", "failed") and not uncertain
    title, issue_number = _job_display_fields(job)
    return {
        "id": job.id,
        "library_id": job.library_id,
        "relative_path": job.relative_path,
        "title": title,
        "issue_number": issue_number,
        "kind": job.kind,
        "mode": job.mode,
        "settings_revision": job.settings_revision,
        "status": job.status,
        "created_at": job.created,
        "updated_at": job.updated,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "cancel_requested": job.cancel_requested,
        "result": job.result,
        "error": sanitize_error(job.error),
        "rollback_eligible": rollback_eligible,
        "retry_eligible": retry_eligible,
    }


class OperationsService:
    """Read-only operational views, bounded report export, Discord notices, and safe actions."""

    def __init__(
        self,
        jobs: JobStore,
        settings: SettingsStore,
        lifecycle: RuntimeLifecycle,
        deliveries: ExternalDeliveryService,
        *,
        notifier_factory: Callable[[str | None], DiscordNotifier] | None = None,
    ) -> None:
        self.jobs = jobs
        self.settings = settings
        self.lifecycle = lifecycle
        self.deliveries = deliveries
        self._notifier_factory = notifier_factory

    def per_library_totals(self) -> dict[str, dict[str, int]]:
        snap = self.settings.snapshot()
        totals: dict[str, dict[str, int]] = {
            lib["id"]: {bucket: 0 for bucket in _LIBRARY_BUCKETS}
            for lib in snap["settings"]["libraries"]
        }
        with self.jobs._connect() as db:
            for row in db.execute(
                """SELECT library_id, status, COUNT(*) AS n
                FROM inventory GROUP BY library_id, status"""
            ).fetchall():
                lib_totals = totals.setdefault(
                    row["library_id"], {bucket: 0 for bucket in _LIBRARY_BUCKETS}
                )
                if row["status"] == "settling":
                    lib_totals["settling"] += row["n"]
                elif row["status"] == "review":
                    lib_totals["review"] += row["n"]

            has_recon = db.execute(
                """SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='forgetag_reconciliation'"""
            ).fetchone()
            if has_recon is not None:
                for row in db.execute(
                    """SELECT library_id, status, json_extract(result, '$.reason') AS reason,
                    COUNT(*) AS n FROM forgetag_reconciliation
                    WHERE library_id IS NOT NULL AND status IN ('no_op','review','failed')
                    GROUP BY library_id, status, reason"""
                ).fetchall():
                    lib_totals = totals.setdefault(
                        row["library_id"], {bucket: 0 for bucket in _LIBRARY_BUCKETS}
                    )
                    status = row["status"]
                    reason = row["reason"]
                    if status == "no_op":
                        lib_totals["unchanged"] += row["n"]
                    elif status == "review":
                        if reason in ("out_of_library", "issue_has_no_files"):
                            lib_totals["unmapped"] += row["n"]
                        else:
                            lib_totals["review"] += row["n"]
                    elif status == "failed":
                        lib_totals["failed"] += row["n"]

            for row in db.execute(
                """SELECT library_id, status, json_extract(result, '$.action') AS action,
                COUNT(*) AS n FROM jobs WHERE status IN ('failed','review','completed')
                GROUP BY library_id, status, action"""
            ):
                lib_totals = totals.setdefault(
                    row["library_id"], {bucket: 0 for bucket in _LIBRARY_BUCKETS}
                )
                status = row["status"]
                action = row["action"]
                if status == "failed":
                    lib_totals["failed"] += row["n"]
                elif status == "review":
                    lib_totals["review"] += row["n"]
                elif status == "completed":
                    if action == "written":
                        lib_totals["written"] += row["n"]
                    elif action == "converted":
                        lib_totals["converted"] += row["n"]
                    elif action in ("proposed", "conversion_required"):
                        lib_totals["proposed"] += row["n"]
                    elif action == "unchanged":
                        lib_totals["unchanged"] += row["n"]
        return totals

    def queue_counts(self) -> dict[str, int]:
        counts = {
            "queued": 0,
            "running": 0,
            "completed": 0,
            "failed": 0,
            "review": 0,
            "cancelled": 0,
        }
        with self.jobs._connect() as db:
            for row in db.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"):
                if row["status"] in counts:
                    counts[row["status"]] = row["n"]
        return counts

    def list_jobs(
        self,
        *,
        library_id: str | None = None,
        status: str | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("Invalid limit")
        rows = self.jobs.list_jobs(
            limit=limit, library_id=library_id, status=status, search=search, offset=offset
        )
        uncertain_ids = self._uncertain_publication_job_ids([job.id for job in rows])
        return [_public_job(job, uncertain_job_ids=uncertain_ids) for job in rows]

    def _uncertain_publication_job_ids(self, job_ids: list[str]) -> set[str]:
        if not job_ids:
            return set()
        placeholders = ", ".join("?" for _ in job_ids)
        with self.jobs._connect() as db:
            rows = db.execute(
                "SELECT job_id FROM publication_events "
                f"WHERE job_id IN ({placeholders}) AND state IN ('intent','review')",
                job_ids,
            )
            return {row["job_id"] for row in rows}

    def list_deliveries(
        self, *, state: DeliveryState | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        records = self.deliveries.list_deliveries(state=state, limit=limit)
        result = []
        for rec in records:
            item = asdict(rec)
            item["last_error"] = sanitize_error(rec.last_error)
            # Never expose raw endpoint URLs in operational summaries; keep masked flag only.
            item["endpoint_configured"] = bool(rec.endpoint_url)
            item.pop("endpoint_url", None)
            result.append(item)
        return result

    def dashboard(self, *, details: bool = True, include_records: bool = True) -> dict[str, Any]:
        snap = self.settings.snapshot()
        cfg = snap["settings"]
        creds = snap["credentials"]
        verifications = self.settings.integration_verifications()
        adapters = self.deliveries.connection_status()

        integrations: dict[str, dict[str, Any]] = {}
        for name in ("kapowarr", "kavita"):
            icfg = cfg[name]
            cred_status = creds.get(f"{name}_api_key", "missing")
            configured = bool(icfg["enabled"] and icfg["url"] and cred_status != "missing")
            ver = verifications.get(name, {})
            integrations[name] = {
                "enabled": bool(icfg["enabled"]),
                "configured": configured,
                "credential": cred_status,
                "confirmed_identity": icfg.get("confirmed_identity"),
                "verified": bool(ver.get("verified", False)),
                "detected_identity": ver.get("detected_identity"),
                "identity_status": ver.get("identity_status"),
                "last_tested_at": ver.get("last_tested_at"),
            }
        disc_cred = creds.get("discord_webhook", "missing")
        disc_ver = verifications.get("discord", {})
        integrations["discord"] = {
            "enabled": bool(cfg["discord_enabled"]),
            "configured": bool(cfg["discord_enabled"] and disc_cred != "missing"),
            "credential": disc_cred,
            "verified": bool(disc_ver.get("verified", False)),
            "last_tested_at": disc_ver.get("last_tested_at"),
        }

        modules_cfg = cfg["modules"]
        modules = {
            "forgetag": {
                "enabled": bool(modules_cfg["forgetag"]),
                "implemented": True,
                "status": "active"
                if modules_cfg["forgetag"] and not snap.get("disabled_reasons")
                else ("disabled" if not modules_cfg["forgetag"] else "waiting_setup"),
            },
            "forgeaudit": {
                "enabled": bool(modules_cfg["forgeaudit"]),
                "implemented": True,
                "status": f"retention:{cfg['retention']['mode']}",
            },
            "forgeoptimize": {
                "enabled": bool(modules_cfg["forgeoptimize"]),
                "implemented": True,
                "status": (
                    "disabled"
                    if not modules_cfg["forgeoptimize"]
                    else (
                        "observer_active"
                        if any(
                            obs.get("enabled")
                            for obs in (cfg.get("optimize") or {}).get("observers", {}).values()
                        )
                        else "ready"
                    )
                ),
            },
            "forgelists": {
                "enabled": bool(modules_cfg["forgelists"]),
                "implemented": False,
                "status": "planned",
            },
            "forgesync": {
                "enabled": bool(modules_cfg["forgesync"]),
                "implemented": False,
                "status": "planned",
            },
        }

        try:
            retention_summary = self.lifecycle.retention.report()
        except Exception:
            retention_summary = {"mode": cfg["retention"]["mode"], "status": "unavailable"}

        return {
            "schema_version": 1,
            "mode": cfg["processing_mode"],
            "convert_cbr": bool(cfg["convert_cbr"]),
            "remove_cbr_source": bool(cfg["remove_cbr_source"]),
            "retention_mode": cfg["retention"]["mode"],
            "discord_enabled": bool(cfg["discord_enabled"]),
            "disabled_reasons": snap.get("disabled_reasons", []),
            "modules": modules,
            "integrations": integrations,
            "lifecycle": self.lifecycle.status(),
            "adapters": adapters,
            "retention": retention_summary,
            "queue_counts": self.queue_counts(),
            "per_library_totals": self.per_library_totals() if details else {},
            "recent_jobs": self.list_jobs(limit=25) if include_records else [],
            "pending_deliveries": self.list_deliveries(state="eligible", limit=50)
            if details and include_records
            else [],
        }

    def export_report(self, *, limit: int = 200) -> dict[str, Any]:
        if not 1 <= limit <= 500:
            raise ValueError("Invalid report limit")
        dash = self.dashboard()
        actionable = [
            job
            for job in self.list_jobs(limit=limit)
            if job["status"] in ("review", "failed", "queued", "running")
        ]
        return {
            "schema_version": 1,
            "generated_at": self.jobs.clock(),
            "mode": dash["mode"],
            "retention_mode": dash["retention_mode"],
            "lifecycle": dash["lifecycle"],
            "adapters": dash["adapters"],
            "queue_counts": dash["queue_counts"],
            "per_library_totals": dash["per_library_totals"],
            "actionable_jobs": actionable,
            "deliveries": self.list_deliveries(limit=limit),
        }

    def trigger_reconcile(self) -> dict[str, Any]:
        woke_new = self.lifecycle.wake("manual")
        return {"accepted": True, "already_pending": not woke_new}

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.cancel(job_id)
        return _public_job(job)

    def acknowledge_review(self, job_id: str, *, reason: str = "acknowledged") -> dict[str, Any]:
        """Acknowledge a review hold without marking it successful or replaying it."""
        clean_reason = sanitize_error(reason) or "acknowledged"
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError("Unknown job")
            if row["status"] != "review":
                raise ValueError("Only review jobs can be acknowledged")
            db.execute(
                """UPDATE jobs SET status='failed', error=?, updated=?
                WHERE id=? AND status='review'""",
                (f"review_{clean_reason}", self.jobs.clock(), job_id),
            )
        return _public_job(self.jobs.get(job_id))

    def retry_delivery(self, delivery_id: str, *, rebind: bool = False) -> dict[str, Any]:
        rec = self.deliveries.retry(delivery_id, rebind_current_settings=rebind)
        self.lifecycle.wake("manual_delivery_retry")
        item = asdict(rec)
        item["endpoint_configured"] = bool(rec.endpoint_url)
        item.pop("endpoint_url", None)
        return item

    def enqueue_metadata_rollback(self, job_id: str) -> dict[str, Any]:
        """Queue a verified metadata-only rollback for an eligible completed CBZ write job."""
        service = ForgeTagJobService(self.jobs, self.settings)
        rollback_job = service.enqueue_rollback(job_id)
        self.lifecycle.wake("manual_rollback")
        return {
            "job": _public_job(rollback_job),
            "limitations": ROLLBACK_LIMITATIONS,
        }

    def retry_job(self, job_id: str) -> dict[str, Any]:
        """Safely recover a non-uncertain review/failed job by re-reconciling current state."""
        job = self.jobs.get(job_id)
        if job.status not in ("review", "failed"):
            raise ValueError("Only review or failed jobs can be retried")
        uncertain_ids = self._uncertain_publication_job_ids([job.id])
        if job.error in _UNCERTAIN_ERRORS or job.id in uncertain_ids:
            raise PermissionError(
                "Uncertain publication cannot be blindly replayed; inspect archive first"
            )
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE jobs SET status='cancelled', error='superseded_by_reconcile', updated=?
                WHERE id=? AND status IN ('review','failed')""",
                (self.jobs.clock(), job_id),
            )
        woke_new = self.lifecycle.wake("manual_retry")
        return {
            "job": _public_job(self.jobs.get(job_id)),
            "reconcile_queued": True,
            "already_pending": not woke_new,
        }

    def notify_cycle_transition(
        self,
        files: list[dict[str, str | int]] | None = None,
        *,
        mode: str = "preview",
        scan_request: str = "not_requested",
        kavita_status: str = "connected",
        error: str | None = None,
    ) -> bool:
        """Send best-effort deduplicated Discord notices; preview never announces applied writes."""
        snap = self.settings.snapshot()
        if not snap["settings"]["discord_enabled"]:
            return False
        webhook_url = self.settings.credential("discord_webhook")
        if not webhook_url and self._notifier_factory is None:
            return False
        notifier = (
            self._notifier_factory(webhook_url)
            if self._notifier_factory is not None
            else DiscordNotifier(self.jobs.directory, webhook_url)
        )
        adapter = ForgeTagNotificationAdapter(self.jobs.directory, webhook_url, notifier=notifier)
        if error is not None:
            adapter.update(error=error)
            return True
        sanitized_files = []
        for row in files or []:
            status = row.get("status", "")
            # Preview mode must never announce applied writes or conversions.
            if mode == "preview" and status in ("written", "converted"):
                status = "proposed"
            sanitized_files.append({"file": str(row.get("file", "")), "status": status})
        report = {
            "mode": mode,
            "files": sanitized_files,
            "scan_request": "not_requested" if mode == "preview" else scan_request,
            "kavita_connection": {"status": kavita_status},
        }
        if mode == "write":
            changed = [row for row in files or [] if row.get("status") in ("written", "converted")]
            if len(changed) == 1:
                volume_id = changed[0].get("comicvine_id")
                if type(volume_id) is int and volume_id > 0:
                    api_key = self.settings.credential("comicvine_api_key")
                    if api_key:
                        cover = volume_cover_url(api_key, volume_id)
                        if cover:
                            report["series_cover_url"] = cover
        adapter.update(report=report)
        return True
