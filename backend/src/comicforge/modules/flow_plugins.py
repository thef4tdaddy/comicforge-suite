"""Built-in flow adapters delegate archive and metadata work to module services."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from comicforge.core.flows import Plugin, Registry, StrictModel
from comicforge.core.jobs import JobContext
from comicforge.modules.optimize.cbr import convert_cbr, plan_conversion
from comicforge.modules.optimize.images import OptimizationProfile, optimize_archive
from comicforge.modules.tag import plan


class InspectSettings(StrictModel):
    pass


class TagSettings(StrictModel):
    relative_path: Annotated[str, Field(min_length=1, max_length=4096)]
    title: Annotated[str, Field(min_length=1, max_length=256)]
    year: Annotated[int, Field(gt=0, le=9999)]
    comicvine_id: Annotated[int, Field(gt=0)]
    issue_number: Annotated[str, Field(min_length=1, max_length=64)]


class ConvertSettings(StrictModel):
    # No source removal through v1 flows: it is a separate explicit action.
    pass


class OptimizeImagesSettings(StrictModel):
    target_format: Literal["webp", "jpeg", "png", "preserve"] = "webp"
    mode: Literal["lossy", "lossless"] = "lossless"
    allow_lossy: bool = False
    quality: Annotated[int, Field(ge=50, le=100)] = 85
    cover_policy: Literal["preserve", "lossless", "same"] = "preserve"
    preserve_dimensions: bool = True
    skip_already_target_format: bool = True
    min_savings_percent: Annotated[float, Field(ge=0.0, le=100.0)] = 5.0
    min_savings_bytes: Annotated[int, Field(ge=0)] = 65_536
    min_psnr_db: Annotated[float, Field(ge=0.0)] = 35.0
    webp_method: Annotated[int, Field(ge=0, le=6)] = 4
    keep_originals: bool = False


def inspect(context: JobContext, settings: InspectSettings) -> dict:
    snapshot = context.inspect()
    return {"sha256": snapshot.source.digest, "members": len(snapshot.members)}


def tag(context: JobContext, settings: TagSettings) -> dict:
    values = settings.model_dump()
    number = values.pop("issue_number")
    if values.pop("relative_path") != context.job.relative_path:
        raise ValueError("Explicit mapping belongs to another archive")
    mapping = {
        **values,
        "issues": [{"issue_number": number, "files": [{"filepath": str(context.path)}]}],
    }
    [proposal] = plan([mapping], context.root)
    if proposal.status == "review":
        raise ValueError("Metadata mapping requires review")
    if proposal.status == "unchanged":
        return {"action": "unchanged"}
    if context.job.mode == "preview":
        return {"action": "proposed", "fields": [field for field, _, _ in proposal.changes]}
    if proposal.metadata_plan is None:
        raise ValueError("Expected reviewed metadata proposal")
    result = context.apply_metadata(proposal.metadata_plan)
    if not result.directory_synced:
        raise ValueError("Publication durability requires review")
    return {"action": "written", "sha256": result.after_sha256}


def convert(context: JobContext, settings: ConvertSettings) -> dict:
    proposed = plan_conversion(context.path, context.root)
    if context.job.mode == "preview":
        return {"action": "proposed", "members": len(proposed.members)}
    result = convert_cbr(
        proposed,
        context.root,
        context.state_directory,
        write=True,
        before_publish=context.before_publish,
    )
    if not result.directory_synced:
        raise ValueError("Publication durability requires review")
    return {"action": "converted", "sha256": result.target_sha256}


def optimize_images(context: JobContext, settings: OptimizeImagesSettings) -> dict:
    profile_data = settings.model_dump(exclude={"keep_originals"})
    profile = OptimizationProfile(**profile_data)
    if context.job.mode == "preview":
        result = optimize_archive(context.path, context.root, profile, write=False)
        return {
            "action": "proposed" if result.status == "completed" else "skipped",
            "reason": result.reason,
            "bytes_before": result.bytes_before,
            "bytes_after": result.bytes_after,
            "bytes_saved": result.bytes_saved,
            "savings_percent": result.savings_percent,
            "pages_converted": result.pages_converted,
        }

    backup_path = None
    if settings.keep_originals:
        import shutil

        originals_root = (context.state_directory / "optimize-originals").resolve()
        candidate = (
            originals_root / context.job.library_id / context.job.id / context.job.relative_path
        ).resolve()
        if not candidate.is_relative_to(originals_root):
            raise ValueError("Unsafe original backup path")
        candidate.parent.mkdir(parents=True, exist_ok=True)
        tmp_backup = candidate.with_name(f".{candidate.name}.tmp")
        shutil.copy2(context.path, tmp_backup)
        tmp_backup.replace(candidate)
        backup_path = candidate

    result = optimize_archive(
        context.path,
        context.root,
        profile,
        state_dir=context.state_directory,
        write=True,
        before_publish=context.before_publish,
    )
    if result.status == "skipped":
        if backup_path is not None and backup_path.exists():
            backup_path.unlink(missing_ok=True)
        return {
            "action": "skipped",
            "reason": result.reason,
            "conversion_status": result.conversion_status,
            "optimization_status": result.optimization_status,
            "cbr_source_removed": result.cbr_source_removed,
            "bytes_before": result.bytes_before,
            "bytes_after": result.bytes_after,
            "bytes_saved": result.bytes_saved,
        }
    if result.status == "failed":
        return {
            "action": "failed",
            "reason": result.reason,
            "conversion_status": result.conversion_status,
            "optimization_status": result.optimization_status,
            "cbr_source_removed": result.cbr_source_removed,
            "sha256": result.target_sha256,
        }
    if not result.directory_synced:
        raise ValueError("Publication durability requires review")
    return {
        "action": "optimized",
        "conversion_status": result.conversion_status,
        "optimization_status": result.optimization_status,
        "cbr_source_removed": result.cbr_source_removed,
        "original_kept": backup_path is not None,
        "sha256": result.target_sha256,
        "bytes_before": result.bytes_before,
        "bytes_after": result.bytes_after,
        "bytes_saved": result.bytes_saved,
        "savings_percent": result.savings_percent,
        "pages_converted": result.pages_converted,
    }


def builtins() -> Registry:
    return Registry(
        {
            "archive.inspect": Plugin(InspectSettings, inspect),
            "metadata.tag": Plugin(TagSettings, tag, mutates=True),
            "archive.convert_cbr": Plugin(ConvertSettings, convert, mutates=True),
            "optimize.images": Plugin(OptimizeImagesSettings, optimize_images, mutates=True),
        }
    )
