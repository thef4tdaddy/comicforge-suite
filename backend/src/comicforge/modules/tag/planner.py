"""Read-only ForgeTag policy over normalized volume and issue mappings."""

from __future__ import annotations

import math
import os
import struct
import time
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from comicforge.core import archive

_GROUPING_FIELDS = ("Series", "Volume", "Number")
_OVERRIDE_FIELDS = ("LocalizedSeries", "SeriesSort")
_SETTLING_SECONDS = 300
_REVIEW_ERRORS = (OSError, ValueError, TypeError, RuntimeError, zipfile.BadZipFile, struct.error)


@dataclass(frozen=True)
class FilePlan:
    """Preview or review result for one mapped archive."""

    path: Path
    status: Literal["proposed", "unchanged", "review"]
    metadata_plan: archive.MetadataPlan | None = None
    reason: str | None = None

    @property
    def changes(self) -> tuple[tuple[str, str | None, str], ...]:
        """Return the reviewed field changes, if the file is eligible."""
        return () if self.metadata_plan is None else self.metadata_plan.changes


def _positive_integer(value: object, field: str) -> int:
    if type(value) is int:
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value)
    else:
        raise ValueError(f"Missing or invalid confirmed {field}") from None
    if number <= 0:
        raise ValueError(f"Missing or invalid confirmed {field}")
    return number


def desired_tags(volume: Mapping[str, object], issue: Mapping[str, object]) -> dict[str, str]:
    """Return only the three established grouping fields for a confirmed mapping."""
    title = volume.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Missing confirmed title")
    year = _positive_integer(volume.get("year"), "run year")
    comicvine_id = _positive_integer(volume.get("comicvine_id"), "Comic Vine identity")
    number = issue.get("issue_number")
    if type(number) not in (str, int, float) or (
        type(number) is float and not math.isfinite(number)
    ):
        raise ValueError("Missing confirmed issue number")
    issue_number = str(number).strip()
    if not issue_number or any(ord(char) < 32 for char in issue_number):
        raise ValueError("Missing confirmed issue number")
    return {
        "Series": f"{title.strip()} [CV-{comicvine_id}]",
        "Volume": str(year),
        "Number": issue_number,
    }


def _mapping_sequence(value: object, field: str) -> list[Mapping[str, object]]:
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, Mapping) for item in value):
        raise ValueError(f"Normalized mapping field {field} must be a list of objects")
    return value


def _file_path(value: object, root: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Normalized file mapping requires a non-empty filepath")
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    return Path(os.path.abspath(path))


def plan(
    volumes: Iterable[Mapping[str, object]],
    root: Path,
    *,
    now: float | None = None,
    stopping: Callable[[], bool] | None = None,
    on_file_progress: Callable[[int, int], None] | None = None,
    on_archive_activity: Callable[[bool], None] | None = None,
) -> list[FilePlan]:
    """Build read-only per-file plans from normalized volume/issue/file mappings.

    Mapping objects use ``title``, ``year``, ``comicvine_id``, ``issues``;
    issue objects use ``issue_number`` and ``files``; file objects use ``filepath``.
    """
    library_root = Path(root).resolve(strict=True)
    associations: dict[Path, list[tuple[Mapping[str, object], Mapping[str, object], bool]]] = (
        defaultdict(list)
    )
    for volume in volumes:
        if not isinstance(volume, Mapping):
            raise ValueError("Normalized volume mapping must be an object")
        for issue in _mapping_sequence(volume.get("issues"), "issues"):
            for file in _mapping_sequence(issue.get("files", []), "files"):
                path = _file_path(file.get("filepath"), library_root)
                associations[path].append((volume, issue, len(issue.get("files", [])) != 1))

    timestamp = time.time() if now is None else now
    if not math.isfinite(timestamp):
        raise ValueError("Invalid planning timestamp")
    ordered = sorted(associations.items(), key=lambda item: str(item[0]))
    total_files = len(ordered)
    results: list[FilePlan] = []
    for index, (path, matches) in enumerate(ordered, start=1):
        if stopping is not None and stopping():
            raise archive.InspectionCancelled("Metadata planning cancelled")
        if len(matches) != 1:
            results.append(
                FilePlan(path, "review", reason="File maps to multiple issues or volumes")
            )
            if on_file_progress is not None:
                on_file_progress(index, total_files)
            continue
        volume, issue, has_multiple_files = matches[0]
        if has_multiple_files:
            results.append(FilePlan(path, "review", reason="Issue maps to multiple files"))
            if on_file_progress is not None:
                on_file_progress(index, total_files)
            continue
        if path.suffix.casefold() != ".cbz":
            results.append(
                FilePlan(path, "review", reason="Only CBZ metadata planning is supported")
            )
            if on_file_progress is not None:
                on_file_progress(index, total_files)
            continue
        try:
            if path.is_symlink() or not path.resolve(strict=True).is_relative_to(library_root):
                raise ValueError("Path outside library root or symlink")
            if timestamp - path.stat().st_mtime < _SETTLING_SECONDS:
                raise ValueError("Recently changed file; retry later")

            def _on_chunk_bytes(_bytes: int, i: int = index, t: int = total_files) -> None:
                if on_archive_activity is not None:
                    on_archive_activity(False)
                if on_file_progress is not None:
                    on_file_progress(i - 1, t)

            source = archive.inspect_archive(
                path,
                library_root,
                stopping=stopping,
                on_bytes_read=(
                    _on_chunk_bytes
                    if (on_file_progress is not None or on_archive_activity is not None)
                    else None
                ),
            )
            if on_archive_activity is not None:
                on_archive_activity(True)
            if any(source.tags.get(field) for field in _OVERRIDE_FIELDS):
                raise ValueError("Grouping override tag present; manual review required")
            fields = desired_tags(volume, issue)
            metadata_plan = archive.plan_metadata(path, library_root, fields, snapshot=source)
            status: Literal["proposed", "unchanged"] = (
                "proposed" if metadata_plan.changes else "unchanged"
            )
            results.append(FilePlan(path, status, metadata_plan))
        except archive.InspectionCancelled:
            raise
        except _REVIEW_ERRORS as exc:
            results.append(FilePlan(path, "review", reason=str(exc)))
        if on_file_progress is not None:
            on_file_progress(index, total_files)
    return results


def apply_plan(
    file_plan: FilePlan,
    root: Path,
    backups: Path,
    *,
    write: bool = False,
) -> archive.WriteResult:
    """Apply one reviewed proposal through ForgeCore after explicit authorization."""
    if write is not True:
        raise PermissionError("Explicit write authorization required")
    if file_plan.status != "proposed" or file_plan.metadata_plan is None:
        raise ValueError("Only a proposed metadata plan can be applied")
    if not file_plan.metadata_plan.changes or any(
        field not in _GROUPING_FIELDS for field, _, _ in file_plan.metadata_plan.changes
    ):
        raise ValueError("Only ForgeTag grouping fields may be applied")
    if file_plan.path != file_plan.metadata_plan.path:
        raise ValueError("Plan refers to a different archive")
    snapshot = archive.inspect_archive(file_plan.path, root)
    if snapshot.source != file_plan.metadata_plan.source:
        raise ValueError("Source no longer matches reviewed plan")
    if any(snapshot.tags.get(field) for field in _OVERRIDE_FIELDS):
        raise ValueError("Grouping override tag present; manual review required")
    return archive.apply_metadata(file_plan.metadata_plan, root, backups, write=True)
