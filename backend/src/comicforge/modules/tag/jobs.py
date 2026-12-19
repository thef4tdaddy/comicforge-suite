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
        if config["write_mode"] is not True:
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

    def handlers(self):
        return {"forgetag.automatic": self._run_confirmed}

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
            or config["write_mode"] is not True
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
                result = context.apply_metadata(plan)
                if not result.directory_synced:
                    return self._review(job.relative_path, "publication_durability")
                return JobOutcome(
                    "completed",
                    {
                        "file": job.relative_path,
                        "action": "written",
                        "sha256": result.after_sha256,
                    },
                )

            if context.path.suffix.casefold() != ".cbr":
                return self._review(job.relative_path, "unsupported_archive")
            conversion = plan_conversion(context.path, context.root)
            source = inspect_cbr(context.path, context.root)
            if source.tags.get("LocalizedSeries") or source.tags.get("SeriesSort"):
                return self._review(job.relative_path, "grouping_override")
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
                    "target": result.target.name,
                    "source_removed": result.source_removed,
                    "sha256": result.target_sha256,
                },
            )
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
            return self._review(job.relative_path, type(exc).__name__)

    @staticmethod
    def _review(relative_path: str, reason: str) -> JobOutcome:
        return JobOutcome(
            "review", {"file": relative_path, "action": "review", "reason": reason}
        )
