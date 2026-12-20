"""Confirmed ForgeTag writes coordinated through the durable Core job lifecycle."""

from __future__ import annotations

import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from comicforge.core import archive
from comicforge.core.jobs import JobContext, JobOutcome, JobStore, ReviewJob
from comicforge.core.settings import SettingsStore
from comicforge.modules.optimize.cbr import convert_cbr, inspect_cbr, plan_conversion
from comicforge.modules.tag.planner import desired_tags


class ForgeTagJobService:
    """Queue one explicitly confirmed mapping after Core has observed a settled source."""

    def __init__(self, jobs: JobStore, settings: SettingsStore):
        self.jobs = jobs
        self.settings = settings

    def enqueue_confirmed(
        self,
        library_id: str,
        relative_path: str,
        confirmation: Mapping[str, Any],
    ):
        snapshot = self.settings.snapshot()
        config = snapshot["settings"]
        if config["processing_mode"] != "write":
            raise PermissionError("Saved write mode is disabled")
        if not isinstance(confirmation, Mapping) or set(confirmation) != {
            "title",
            "year",
            "comicvine_id",
            "issue_number",
        }:
            raise ValueError("A single confirmed issue mapping is required")
        try:
            grouping = desired_tags(confirmation, {"issue_number": confirmation["issue_number"]})
        except (KeyError, TypeError, ValueError):
            raise ValueError(
                "A confirmed title, run year, Comic Vine ID, and issue number are required"
            ) from None
        relative = Path(relative_path).as_posix()
        suffix = Path(relative_path).suffix.casefold()
        if suffix == ".cbr" and config["convert_cbr"] is not True:
            raise PermissionError("CBR conversion is not enabled in saved settings")
        if suffix not in (".cbz", ".cbr"):
            raise ValueError("Unsupported archive type")
        payload = {
            "relative_path": relative,
            "title": confirmation["title"],
            "year": confirmation["year"],
            "comicvine_id": confirmation["comicvine_id"],
            "issue_number": confirmation["issue_number"],
            "grouping": grouping,
            "remove_cbr_source": config["remove_cbr_source"] is True,
        }
        return self.jobs.enqueue(
            library_id,
            relative,
            "forgetag.automatic",
            payload,
            mode="write",
            authorized=True,
            settings_revision=snapshot["revision"],
        )

    def enqueue_rollback(self, source_job_id: str):
        """Queue a verified metadata-only rollback for a completed CBZ metadata write job."""
        snapshot = self.settings.snapshot()
        config = snapshot["settings"]
        if config["processing_mode"] != "write":
            raise PermissionError("Saved write mode is disabled")
        source_job = self.jobs.get(source_job_id)
        result = source_job.result or {}
        if (
            source_job.kind != "forgetag.automatic"
            or source_job.status != "completed"
            or result.get("action") != "written"
        ):
            raise ValueError(
                "Metadata rollback is only supported for completed CBZ metadata writes"
            )
        required = ("before_sha256", "sha256", "backup", "backup_sha256")
        if any(not isinstance(result.get(field), str) for field in required):
            raise ValueError("Source job does not include verified metadata backup references")
        payload = {
            "source_job_id": source_job.id,
            "relative_path": source_job.relative_path,
            "before_sha256": result["before_sha256"],
            "after_sha256": result["sha256"],
            "backup": result["backup"],
            "backup_sha256": result["backup_sha256"],
        }
        return self.jobs.enqueue(
            source_job.library_id,
            source_job.relative_path,
            "forgetag.rollback",
            payload,
            mode="write",
            authorized=True,
            settings_revision=snapshot["revision"],
        )

    def handlers(self):
        return {
            "forgetag.automatic": self._run_confirmed,
            "forgetag.rollback": self._run_rollback,
        }

    def _run_confirmed(self, context: JobContext) -> JobOutcome:
        job = context.job
        payload = job.payload
        if (
            job.settings_revision is None
            or payload.get("relative_path") != job.relative_path
            or not isinstance(payload.get("grouping"), dict)
        ):
            raise ReviewJob("Job is not a pinned confirmed mapping")
        current = self.settings.snapshot()
        config = current["settings"]
        if (
            current["revision"] != job.settings_revision
            or config["processing_mode"] != "write"
            or (context.path.suffix.casefold() == ".cbr" and config["convert_cbr"] is not True)
            or payload.get("remove_cbr_source") != (config["remove_cbr_source"] is True)
        ):
            raise ReviewJob("Saved write settings changed; review the job again")
        grouping = desired_tags(payload, {"issue_number": payload.get("issue_number")})
        if grouping != payload["grouping"]:
            raise ReviewJob("Confirmed mapping changed; review the job again")

        try:
            if context.path.suffix.casefold() == ".cbz":
                source = archive.inspect_archive(context.path, context.root)
                if source.tags.get("LocalizedSeries") or source.tags.get("SeriesSort"):
                    return self._review(job.relative_path, "grouping_override")
                plan = archive.plan_metadata(context.path, context.root, grouping)
                if plan.source != source.source:
                    return self._review(job.relative_path, "source_changed")
                if not plan.changes:
                    return JobOutcome(
                        "completed", {"file": job.relative_path, "action": "unchanged"}
                    )
                grouping_changed = (source.tags.get("Series") or "").strip() != grouping[
                    "Series"
                ].strip()
                result = context.apply_metadata(plan)
                if not result.directory_synced:
                    return self._review(job.relative_path, "publication_durability")
                return JobOutcome(
                    "completed",
                    {
                        "file": job.relative_path,
                        "action": "written",
                        "grouping_changed": grouping_changed,
                        "expected_series": grouping["Series"],
                        "expected_issue": grouping["Number"],
                        "sha256": result.after_sha256,
                        "before_sha256": result.before_sha256,
                        "backup": result.backup.name,
                        "backup_sha256": result.backup_sha256,
                        "changed_fields": [field for field, _, _ in plan.changes],
                    },
                )

            if context.path.suffix.casefold() != ".cbr":
                return self._review(job.relative_path, "unsupported_archive")
            conversion = plan_conversion(context.path, context.root)
            source = inspect_cbr(context.path, context.root)
            if source.tags.get("LocalizedSeries") or source.tags.get("SeriesSort"):
                return self._review(job.relative_path, "grouping_override")
            grouping_changed = (source.tags.get("Series") or "").strip() != grouping[
                "Series"
            ].strip()
            result = convert_cbr(
                conversion,
                context.root,
                context.state_directory,
                write=True,
                remove_source=payload["remove_cbr_source"],
                metadata_values=grouping,
                before_publish=context.before_publish,
            )
            if not result.directory_synced:
                return self._review(job.relative_path, "publication_durability")
            return JobOutcome(
                "completed",
                {
                    "file": job.relative_path,
                    "action": "converted",
                    "grouping_changed": grouping_changed,
                    "expected_series": grouping["Series"],
                    "expected_issue": grouping["Number"],
                    "target": result.target.name,
                    "source_removed": result.source_removed,
                    "sha256": result.target_sha256,
                },
            )
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
            return self._review(job.relative_path, type(exc).__name__)

    def _run_rollback(self, context: JobContext) -> JobOutcome:
        job = context.job
        payload = job.payload
        if (
            job.settings_revision is None
            or payload.get("relative_path") != job.relative_path
            or context.path.suffix.casefold() != ".cbz"
        ):
            raise ReviewJob("Job is not a pinned metadata rollback")
        current = self.settings.snapshot()
        if (
            current["revision"] != job.settings_revision
            or current["settings"]["processing_mode"] != "write"
        ):
            raise ReviewJob("Saved write settings changed; review the rollback again")
        try:
            backup_name = Path(payload["backup"]).name
            if backup_name != payload["backup"]:
                return self._review(job.relative_path, "invalid_backup")
            write_result = archive.WriteResult(
                path=context.path,
                before_sha256=payload["before_sha256"],
                after_sha256=payload["after_sha256"],
                backup=context.state_directory / backup_name,
                backup_sha256=payload["backup_sha256"],
                directory_synced=True,
            )
            restored = context.restore_metadata(write_result)
            if not restored.directory_synced:
                return self._review(job.relative_path, "publication_durability")
            return JobOutcome(
                "completed",
                {
                    "file": job.relative_path,
                    "action": "rolled_back",
                    "metadata_only": True,
                    "sha256": restored.after_sha256,
                    "restored_from": backup_name,
                },
            )
        except (KeyError, OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
            return self._review(job.relative_path, type(exc).__name__)

    @staticmethod
    def _review(relative_path: str, reason: str) -> JobOutcome:
        return JobOutcome("review", {"file": relative_path, "action": "review", "reason": reason})
