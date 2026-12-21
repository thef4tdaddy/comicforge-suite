"""Bounded, read-only reconciliation of confirmed Kapowarr mappings."""

from __future__ import annotations

import hashlib
import json
import os
import time
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from comicforge.core import archive, scheduling
from comicforge.core.jobs import Job, JobContext, JobOutcome, JobStore, ReviewJob
from comicforge.core.settings import SettingsStore
from comicforge.integrations.kapowarr import KapowarrAPIError, KapowarrClient
from comicforge.modules.optimize.cbr import plan_conversion
from comicforge.modules.tag.planner import (
    _GROUPING_FIELDS,
    _OVERRIDE_FIELDS,
    desired_tags,
    plan,
)

JOB_KIND = "forgetag.preview"
DEFAULT_BATCH_SIZE = 50
DEFAULT_FETCH_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SECONDS = 0.25
DEFAULT_MAX_REPORT_OUTCOMES = 500
DEFAULT_MAX_REPORT_FOLDERS = 500
_SCHEMA_VERSION = 1
_VERIFIED_NOOP_POLICY_VERSION = 1


def _validation_policy_key(config: Mapping[str, Any]) -> str:
    """Stable hash of the metadata/archive validation policy for safe no-op caching."""
    return _digest(
        {
            "policy_version": _VERIFIED_NOOP_POLICY_VERSION,
            "settle_seconds": config.get("settle_seconds"),
            "grouping_fields": list(_GROUPING_FIELDS),
            "override_fields": list(_OVERRIDE_FIELDS),
            "archive_limits": asdict(archive.DEFAULT_LIMITS),
        }
    )


class _SnapshotError(RuntimeError):
    """Sanitized snapshot fetch/validation failure reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ReconciliationOutcome:
    status: str
    volume_id: int | None = None
    issue_id: int | None = None
    file_id: int | None = None
    library_id: str | None = None
    relative_path: str | None = None
    job_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ReconciliationReport:
    status: Literal["completed", "failed", "disabled"]
    outcomes: tuple[ReconciliationOutcome, ...]
    affected_folders: tuple[str, ...] = ()
    volume_ids: tuple[int, ...] = ()
    batches_processed: int = 0
    outcome_counts: Mapping[str, int] = field(default_factory=dict)
    outcomes_truncated: bool = False
    verified_cache_hits: int = 0


@dataclass(frozen=True)
class _Library:
    id: str
    root: Path
    kapowarr_root: Path | None = None
    kapowarr_volume_ids: frozenset[int] | None = None


@dataclass(frozen=True)
class _Candidate:
    library: _Library
    relative_path: str
    volume: dict[str, Any]
    issue: dict[str, Any]
    file: dict[str, Any]
    identity: dict[str, Any]
    mapping_key: str

    @property
    def path(self) -> Path:
        return self.library.root / self.relative_path


def _encoded(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_encoded(value).encode()).hexdigest()


def _positive_id(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _mapping_key(identity: dict[str, Any], index: object | None = None) -> str:
    return _digest({"identity": identity, "index": index})


def _safe_reason(error: Exception) -> str:
    if isinstance(error, zipfile.BadZipFile):
        return "unreadable_archive"
    if isinstance(error, (OSError, ValueError)):
        return "unsafe_or_ineligible_archive"
    return "preview_failed"


def _planner_reason(reason: str | None) -> str:
    return {
        "File maps to multiple issues or volumes": "ambiguous_file_mapping",
        "Issue maps to multiple files": "issue_maps_to_multiple_files",
        "Only CBZ metadata planning is supported": "unsupported_archive",
        "Recently changed file; retry later": "file_not_settled",
        "Grouping override tag present; manual review required": "grouping_override",
    }.get(reason, "planner_review")


class KapowarrReconciler:
    """Fetch a complete snapshot before planning and queueing any preview jobs."""

    def __init__(
        self,
        jobs: JobStore,
        settings: SettingsStore,
        client: KapowarrClient | None = None,
        *,
        max_volumes: int | None = None,
        max_files: int | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        fetch_retries: int = DEFAULT_FETCH_RETRIES,
        retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
        max_report_outcomes: int = DEFAULT_MAX_REPORT_OUTCOMES,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if settings.jobs.path != jobs.path:
            raise ValueError("Reconciliation must use the shared Core database")
        if (
            (max_volumes is not None and (type(max_volumes) is not int or max_volumes < 1))
            or (max_files is not None and (type(max_files) is not int or max_files < 1))
            or type(batch_size) is not int
            or batch_size < 1
            or type(max_report_outcomes) is not int
            or max_report_outcomes < 1
            or type(fetch_retries) is not int
            or fetch_retries < 0
            or isinstance(retry_backoff_seconds, bool)
            or not isinstance(retry_backoff_seconds, (int, float))
            or retry_backoff_seconds < 0
        ):
            raise ValueError("Invalid reconciliation bounds")
        self.jobs = jobs
        self.settings = settings
        self.client = client
        self.max_volumes = max_volumes
        self.max_files = max_files
        self.batch_size = batch_size
        self.max_report_outcomes = max_report_outcomes
        self.fetch_retries = fetch_retries
        self.retry_backoff_seconds = float(retry_backoff_seconds)
        self._sleep = sleep
        self._record_buffer: list[tuple[Any, ...]] | None = None
        with jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS forgetag_reconciliation (
                    mapping_key TEXT PRIMARY KEY,
                    library_id TEXT,
                    relative_path TEXT,
                    identity TEXT NOT NULL,
                    fingerprint TEXT,
                    signature TEXT,
                    status TEXT NOT NULL,
                    job_id TEXT,
                    result TEXT,
                    updated REAL NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS forgetag_reconciliation_runs (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    error TEXT,
                    created REAL NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS forgetag_snapshot_stage (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    volume_id INTEGER NOT NULL,
                    payload TEXT NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS forgetag_stage_ids (
                    kind TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    cnt INTEGER NOT NULL,
                    first_vol INTEGER,
                    multi_vol INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (kind, item_id)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS forgetag_stage_paths (
                    library_id TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    cnt INTEGER NOT NULL,
                    PRIMARY KEY (library_id, relative_path)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS forgetag_reconciliation_schema (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    version INTEGER NOT NULL
                )"""
            )
            db.execute(
                "INSERT OR IGNORE INTO forgetag_reconciliation_schema VALUES (1,?)",
                (_SCHEMA_VERSION,),
            )
            if (
                db.execute(
                    "SELECT version FROM forgetag_reconciliation_schema WHERE singleton=1"
                ).fetchone()[0]
                != _SCHEMA_VERSION
            ):
                raise ValueError("Unknown ForgeTag reconciliation schema")

    def reconcile(
        self,
        *,
        stopping: Callable[[], bool] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        on_phase_progress: Callable[[str, int, int, int], None] | None = None,
        on_archive_activity: Callable[[bool], None] | None = None,
    ) -> ReconciliationReport:
        settings_snapshot = self.settings.snapshot()
        config = settings_snapshot["settings"]
        kapowarr = config["kapowarr"]
        if not kapowarr["enabled"] or not kapowarr["url"]:
            self._record_run("disabled", None)
            return ReconciliationReport("disabled", ())
        client = self.client
        if client is None:
            key = self.settings.credential("kapowarr_api_key")
            if not key:
                self._record_run("disabled", None)
                return ReconciliationReport("disabled", ())
            client = KapowarrClient(kapowarr["url"], key)

        try:
            volume_ids, batches_processed = self._stage_snapshot(
                client,
                stopping=stopping,
                on_progress=on_progress,
                on_phase_progress=on_phase_progress,
            )
        except _SnapshotError as error:
            self._clear_stage()
            self._record_run("failed", error.reason)
            return ReconciliationReport(
                "failed", (ReconciliationOutcome("failed", reason=error.reason),)
            )
        except Exception:
            self._clear_stage()
            self._record_run("failed", "kapowarr_snapshot_failed")
            return ReconciliationReport(
                "failed", (ReconciliationOutcome("failed", reason="kapowarr_snapshot_failed"),)
            )

        try:
            libraries = self._libraries(config["libraries"])
        except (OSError, ValueError, KeyError, TypeError):
            self._clear_stage()
            self._record_run("failed", "library_configuration_invalid")
            return ReconciliationReport(
                "failed",
                (ReconciliationOutcome("failed", reason="library_configuration_invalid"),),
                volume_ids=tuple(volume_ids),
                batches_processed=batches_processed,
            )

        try:
            return self._process_staged_snapshot(
                settings_snapshot,
                config,
                volume_ids,
                libraries,
                batches_processed=batches_processed,
                stopping=stopping,
                on_phase_progress=on_phase_progress,
                on_archive_activity=on_archive_activity,
            )
        except (archive.InspectionCancelled, _SnapshotError) as error:
            reason = (
                error.reason if isinstance(error, _SnapshotError) else "reconciliation_cancelled"
            )
            self._record_run("failed", reason)
            return ReconciliationReport(
                "failed",
                (ReconciliationOutcome("failed", reason=reason),),
                volume_ids=tuple(volume_ids),
                batches_processed=batches_processed,
            )
        except Exception:
            self._record_run("failed", "reconciliation_failed")
            return ReconciliationReport(
                "failed",
                (ReconciliationOutcome("failed", reason="reconciliation_failed"),),
                volume_ids=tuple(volume_ids),
                batches_processed=batches_processed,
            )
        finally:
            self._clear_stage()

    def run_one(self) -> Job | None:
        """Run only this module's job type; queued flow jobs remain untouched."""
        with self.jobs.worker() as worker:
            result = worker.run_one(
                {JOB_KIND: self._preview_job},
                kinds=(JOB_KIND,),
            )
        if result is not None:
            self._update_job_result(result)
        return result

    def _fetch_with_retry(
        self,
        operation: Callable[[], Any],
        *,
        stopping: Callable[[], bool] | None,
        failure_reason: str,
    ) -> Any:
        for attempt in range(self.fetch_retries + 1):
            if stopping is not None and stopping():
                raise _SnapshotError("kapowarr_snapshot_cancelled")
            try:
                return operation()
            except KapowarrAPIError:
                if attempt >= self.fetch_retries:
                    raise _SnapshotError(failure_reason) from None
                delay = self.retry_backoff_seconds * (2**attempt)
                if delay > 0:
                    self._sleep(delay)
                if stopping is not None and stopping():
                    raise _SnapshotError("kapowarr_snapshot_cancelled")

    def _clear_stage(self) -> None:
        with self.jobs._connect() as db:
            db.execute("DELETE FROM forgetag_snapshot_stage")
            db.execute("DELETE FROM forgetag_stage_ids")
            db.execute("DELETE FROM forgetag_stage_paths")

    def _iter_staged_batches(self):
        """Stream staged Kapowarr volumes in bounded batches from SQLite."""
        last_seq = 0
        while True:
            with self.jobs._connect() as db:
                rows = db.execute(
                    """SELECT seq, payload FROM forgetag_snapshot_stage
                    WHERE seq > ? ORDER BY seq LIMIT ?""",
                    (last_seq, self.batch_size),
                ).fetchall()
            if not rows:
                break
            last_seq = rows[-1]["seq"]
            yield [json.loads(row["payload"]) for row in rows]

    def _iter_staged_volumes(self):
        for batch in self._iter_staged_batches():
            yield from batch

    def _stage_snapshot(
        self,
        client: KapowarrClient,
        *,
        stopping: Callable[[], bool] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        on_phase_progress: Callable[[str, int, int, int], None] | None = None,
    ) -> tuple[list[int], int]:
        """Fetch Kapowarr volumes in bounded batches and flush each batch to SQLite staging."""
        identifiers = self._fetch_with_retry(
            client.list_volumes,
            stopping=stopping,
            failure_reason="kapowarr_volume_fetch_failed",
        )
        if not isinstance(identifiers, list):
            raise _SnapshotError("kapowarr_snapshot_invalid")
        if self.max_volumes is not None and len(identifiers) > self.max_volumes:
            raise _SnapshotError("kapowarr_snapshot_limit_exceeded")
        volume_ids: list[int] = []
        seen_volume_ids: set[int] = set()
        for item in identifiers:
            volume_id = _positive_id(item.get("id")) if isinstance(item, dict) else None
            if volume_id is None or volume_id in seen_volume_ids:
                raise _SnapshotError("kapowarr_snapshot_invalid")
            seen_volume_ids.add(volume_id)
            volume_ids.append(volume_id)

        self._clear_stage()
        total_volumes = len(volume_ids)
        file_count = 0
        processed_volumes = 0
        batches_processed = 0
        if on_progress is not None:
            on_progress(0, total_volumes)
        if on_phase_progress is not None:
            on_phase_progress("snapshot_fetch", 0, total_volumes, 0)

        for batch_start in range(0, total_volumes, self.batch_size):
            if stopping is not None and stopping():
                raise _SnapshotError("kapowarr_snapshot_cancelled")
            batch = volume_ids[batch_start : batch_start + self.batch_size]
            staged_rows: list[tuple[int, str]] = []
            for volume_id in batch:
                if stopping is not None and stopping():
                    raise _SnapshotError("kapowarr_snapshot_cancelled")
                volume = self._fetch_with_retry(
                    lambda vid=volume_id: client.get_volume(vid),
                    stopping=stopping,
                    failure_reason="kapowarr_volume_fetch_failed",
                )
                if (
                    not isinstance(volume, dict)
                    or _positive_id(volume.get("id")) != volume_id
                    or not isinstance(volume.get("issues"), list)
                ):
                    raise _SnapshotError("kapowarr_snapshot_invalid")
                issues = []
                for issue in volume["issues"]:
                    if not isinstance(issue, dict) or "issue_number" not in issue:
                        raise _SnapshotError("kapowarr_snapshot_invalid")
                    if not isinstance(issue.get("files"), list):
                        raise _SnapshotError("kapowarr_snapshot_invalid")
                    issue_id = _positive_id(issue.get("id"))
                    files = []
                    for file in issue["files"]:
                        file_count += 1
                        if self.max_files is not None and file_count > self.max_files:
                            raise _SnapshotError("kapowarr_snapshot_limit_exceeded")
                        if (
                            not isinstance(file, dict)
                            or not isinstance(file.get("filepath"), str)
                            or not file["filepath"].strip()
                        ):
                            raise _SnapshotError("kapowarr_snapshot_invalid")
                        file_id = _positive_id(file.get("id"))
                        files.append({"id": file_id, "filepath": file["filepath"]})
                    issues.append(
                        {
                            "id": issue_id,
                            "issue_number": issue["issue_number"],
                            "files": files,
                        }
                    )
                staged_rows.append(
                    (
                        volume_id,
                        _encoded(
                            {
                                "id": volume_id,
                                "title": volume.get("title"),
                                "year": volume.get("year"),
                                "comicvine_id": volume.get("comicvine_id"),
                                "issues": issues,
                            }
                        ),
                    )
                )
                processed_volumes += 1
            with self.jobs._connect() as db:
                db.executemany(
                    "INSERT INTO forgetag_snapshot_stage(volume_id, payload) VALUES (?,?)",
                    staged_rows,
                )
            batches_processed += 1
            if on_progress is not None:
                on_progress(processed_volumes, total_volumes)
            if on_phase_progress is not None:
                on_phase_progress(
                    "snapshot_fetch", processed_volumes, total_volumes, batches_processed
                )

        return volume_ids, batches_processed

    def _fetch_snapshot(
        self,
        client: KapowarrClient,
        *,
        stopping: Callable[[], bool] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        on_phase_progress: Callable[[str, int, int, int], None] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        identifiers = self._fetch_with_retry(
            client.list_volumes,
            stopping=stopping,
            failure_reason="kapowarr_volume_fetch_failed",
        )
        if not isinstance(identifiers, list):
            raise _SnapshotError("kapowarr_snapshot_invalid")
        if self.max_volumes is not None and len(identifiers) > self.max_volumes:
            raise _SnapshotError("kapowarr_snapshot_limit_exceeded")
        volume_ids: list[int] = []
        seen_volume_ids: set[int] = set()
        for item in identifiers:
            volume_id = _positive_id(item.get("id")) if isinstance(item, dict) else None
            if volume_id is None or volume_id in seen_volume_ids:
                raise _SnapshotError("kapowarr_snapshot_invalid")
            seen_volume_ids.add(volume_id)
            volume_ids.append(volume_id)

        total_volumes = len(volume_ids)
        volumes: list[dict[str, Any]] = []
        file_count = 0
        processed_volumes = 0
        batches_processed = 0
        if on_progress is not None:
            on_progress(0, total_volumes)
        if on_phase_progress is not None:
            on_phase_progress("snapshot_fetch", 0, total_volumes, 0)

        for batch_start in range(0, total_volumes, self.batch_size):
            if stopping is not None and stopping():
                raise _SnapshotError("kapowarr_snapshot_cancelled")
            batch = volume_ids[batch_start : batch_start + self.batch_size]
            for volume_id in batch:
                if stopping is not None and stopping():
                    raise _SnapshotError("kapowarr_snapshot_cancelled")
                volume = self._fetch_with_retry(
                    lambda vid=volume_id: client.get_volume(vid),
                    stopping=stopping,
                    failure_reason="kapowarr_volume_fetch_failed",
                )
                if (
                    not isinstance(volume, dict)
                    or _positive_id(volume.get("id")) != volume_id
                    or not isinstance(volume.get("issues"), list)
                ):
                    raise _SnapshotError("kapowarr_snapshot_invalid")
                issues = []
                for issue in volume["issues"]:
                    if not isinstance(issue, dict) or "issue_number" not in issue:
                        raise _SnapshotError("kapowarr_snapshot_invalid")
                    if not isinstance(issue.get("files"), list):
                        raise _SnapshotError("kapowarr_snapshot_invalid")
                    issue_id = _positive_id(issue.get("id"))
                    files = []
                    for file in issue["files"]:
                        file_count += 1
                        if self.max_files is not None and file_count > self.max_files:
                            raise _SnapshotError("kapowarr_snapshot_limit_exceeded")
                        if (
                            not isinstance(file, dict)
                            or not isinstance(file.get("filepath"), str)
                            or not file["filepath"].strip()
                        ):
                            raise _SnapshotError("kapowarr_snapshot_invalid")
                        file_id = _positive_id(file.get("id"))
                        files.append({"id": file_id, "filepath": file["filepath"]})
                    issues.append(
                        {
                            "id": issue_id,
                            "issue_number": issue["issue_number"],
                            "files": files,
                        }
                    )
                volumes.append(
                    {
                        "id": volume_id,
                        "title": volume.get("title"),
                        "year": volume.get("year"),
                        "comicvine_id": volume.get("comicvine_id"),
                        "issues": issues,
                    }
                )
                processed_volumes += 1
            batches_processed += 1
            if on_progress is not None:
                on_progress(processed_volumes, total_volumes)
            if on_phase_progress is not None:
                on_phase_progress(
                    "snapshot_fetch", processed_volumes, total_volumes, batches_processed
                )

        return volumes, batches_processed

    def _libraries(self, configured: list[dict[str, Any]]) -> list[_Library]:
        if not isinstance(configured, list):
            raise ValueError("Invalid library configuration")
        result = []
        for item in configured:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise ValueError("Invalid library configuration")
            root = Path(item.get("root", ""))
            registered = self.jobs.library_root(item["id"])
            if not root.is_absolute() or root.resolve(strict=True) != registered:
                raise ValueError("Configured library differs from Core inventory")
            kapowarr_root_raw = item.get("kapowarr_root")
            kapowarr_root = None
            if kapowarr_root_raw is not None:
                if not isinstance(kapowarr_root_raw, str):
                    raise ValueError("Invalid Kapowarr root configuration")
                kapowarr_path = Path(kapowarr_root_raw)
                if not kapowarr_path.is_absolute() or ".." in kapowarr_path.parts:
                    raise ValueError("Invalid Kapowarr root configuration")
                kapowarr_root = kapowarr_path
            vol_ids_raw = item.get("kapowarr_volume_ids")
            vol_ids = frozenset(vol_ids_raw) if isinstance(vol_ids_raw, list) else None
            result.append(_Library(item["id"], registered, kapowarr_root, vol_ids))
        return result

    def _resolve_path(
        self, value: str, libraries: list[_Library], *, volume_id: int | None = None
    ) -> tuple[_Library | None, str | None, str | None]:
        if not value.strip() or "\x00" in value or "\\" in value:
            return None, None, "unsafe_path"
        requested = Path(value)
        if ".." in requested.parts:
            return None, None, "path_escape"
        if requested.is_absolute():
            path = Path(os.path.abspath(requested))
            matches: list[tuple[_Library, Path]] = []
            for library in libraries:
                if (
                    volume_id is not None
                    and library.kapowarr_volume_ids is not None
                    and volume_id not in library.kapowarr_volume_ids
                ):
                    continue
                source_root = library.kapowarr_root or library.root
                if path.is_relative_to(source_root):
                    relative_path = path.relative_to(source_root)
                    matches.append((library, library.root / relative_path))
            if len(matches) != 1:
                return None, None, "out_of_library"
            library, path = matches[0]
        else:
            if len(libraries) != 1:
                return None, None, "ambiguous_relative_path"
            library = libraries[0]
            if (
                volume_id is not None
                and library.kapowarr_volume_ids is not None
                and volume_id not in library.kapowarr_volume_ids
            ):
                return None, None, "out_of_library"
            path = library.root / requested
        relative = path.relative_to(library.root).as_posix()
        if Path(relative).suffix.casefold() not in (".cbz", ".cbr"):
            return library, relative, "unsupported_archive"
        current = library.root
        for part in Path(relative).parts:
            current /= part
            if current.is_symlink():
                return library, relative, "unsafe_path"
        if not path.is_relative_to(library.root):
            return None, None, "out_of_library"
        return library, relative, None

    def _process_staged_snapshot(
        self,
        snapshot: dict[str, Any],
        config: dict[str, Any],
        volume_ids: list[int],
        libraries: list[_Library],
        *,
        batches_processed: int = 0,
        stopping: Callable[[], bool] | None = None,
        on_phase_progress: Callable[[str, int, int, int], None] | None = None,
        on_archive_activity: Callable[[bool], None] | None = None,
    ) -> ReconciliationReport:
        self._record_buffer = []
        try:
            return self._process_snapshot_body(
                snapshot,
                config,
                self._iter_staged_batches,
                volume_ids,
                libraries,
                batches_processed=batches_processed,
                stopping=stopping,
                on_phase_progress=on_phase_progress,
                on_archive_activity=on_archive_activity,
            )
        finally:
            self._record_buffer = None

    def _process_snapshot(
        self,
        snapshot: dict[str, Any],
        config: dict[str, Any],
        volumes: list[dict[str, Any]],
        libraries: list[_Library],
        *,
        batches_processed: int = 0,
    ) -> ReconciliationReport:
        def _chunked():
            for i in range(0, len(volumes), self.batch_size):
                yield volumes[i : i + self.batch_size]

        self._record_buffer = []
        try:
            return self._process_snapshot_body(
                snapshot,
                config,
                _chunked,
                [v["id"] for v in volumes],
                libraries,
                batches_processed=batches_processed,
            )
        finally:
            self._record_buffer = None

    def _stage_index_pass(
        self,
        volume_batches: Callable[[], Any],
        libraries: list[_Library],
        *,
        total_volumes: int = 0,
        stopping: Callable[[], bool] | None = None,
        on_phase_progress: Callable[[str, int, int, int], None] | None = None,
    ) -> None:
        """Pass 1: index file_id, issue_id, and path multiplicity in SQLite staging tables."""
        with self.jobs._connect() as db:
            db.execute("DELETE FROM forgetag_stage_ids")
            db.execute("DELETE FROM forgetag_stage_paths")

        indexed_volumes = 0
        index_batches = 0
        if on_phase_progress is not None:
            on_phase_progress("mapping_index", 0, total_volumes, 0)

        for batch in volume_batches():
            if stopping is not None and stopping():
                raise _SnapshotError("reconciliation_cancelled")
            id_rows: list[tuple[str, int, int]] = []
            path_rows: list[tuple[str, str]] = []
            for volume in batch:
                vid = volume["id"]
                for issue in volume["issues"]:
                    iid = issue["id"]
                    if iid is not None:
                        id_rows.append(("issue", iid, vid))
                    files = issue["files"]
                    for file in files:
                        fid = file["id"]
                        if fid is not None:
                            id_rows.append(("file", fid, vid))
                    if len(files) == 1 and iid is not None and files[0]["id"] is not None:
                        lib, rel, err = self._resolve_path(
                            files[0]["filepath"], libraries, volume_id=vid
                        )
                        if not err and lib is not None and rel is not None:
                            path_rows.append((lib.id, rel))
            if id_rows or path_rows:
                with self.jobs._connect() as db:
                    if id_rows:
                        db.executemany(
                            """INSERT INTO forgetag_stage_ids(
                                kind, item_id, cnt, first_vol, multi_vol
                            ) VALUES (?,?,1,?,0)
                            ON CONFLICT(kind, item_id) DO UPDATE SET
                                cnt = cnt + 1,
                                multi_vol = CASE
                                    WHEN first_vol IS NOT NULL AND first_vol != excluded.first_vol
                                    THEN 1 ELSE multi_vol END""",
                            id_rows,
                        )
                    if path_rows:
                        db.executemany(
                            """INSERT INTO forgetag_stage_paths(library_id, relative_path, cnt)
                            VALUES (?,?,1)
                            ON CONFLICT(library_id, relative_path) DO UPDATE SET cnt = cnt + 1""",
                            path_rows,
                        )
            indexed_volumes += len(batch)
            index_batches += 1
            if on_phase_progress is not None:
                on_phase_progress("mapping_index", indexed_volumes, total_volumes, index_batches)

    def _load_verified_noops(self, mapping_keys: list[str]) -> dict[str, dict[str, Any]]:
        """Load previously verified no-op records for safe read-only skip checks."""
        keys = list(dict.fromkeys(mapping_keys))
        if not keys:
            return {}
        cached: dict[str, dict[str, Any]] = {}
        with self.jobs._connect() as db:
            for start in range(0, len(keys), 200):
                chunk = keys[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"""SELECT mapping_key, library_id, relative_path, fingerprint,
                               signature, result
                    FROM forgetag_reconciliation
                    WHERE status='no_op' AND mapping_key IN ({placeholders})""",
                    chunk,
                ).fetchall()
                for row in rows:
                    cached[row["mapping_key"]] = {
                        "library_id": row["library_id"],
                        "relative_path": row["relative_path"],
                        "fingerprint": row["fingerprint"],
                        "signature": row["signature"],
                        "result": row["result"],
                    }
        return cached

    def _load_batch_stage_counts(
        self, batch: list[dict[str, Any]]
    ) -> tuple[dict[int, tuple[int, bool]], dict[int, int]]:
        file_ids: set[int] = set()
        issue_ids: set[int] = set()
        for volume in batch:
            for issue in volume["issues"]:
                if issue["id"] is not None:
                    issue_ids.add(issue["id"])
                for file in issue["files"]:
                    if file["id"] is not None:
                        file_ids.add(file["id"])
        file_stats: dict[int, tuple[int, bool]] = {}
        issue_counts: dict[int, int] = {}
        with self.jobs._connect() as db:
            fids = list(file_ids)
            for start in range(0, len(fids), 200):
                chunk = fids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"""SELECT item_id, cnt, multi_vol FROM forgetag_stage_ids
                    WHERE kind='file' AND item_id IN ({placeholders})""",
                    chunk,
                ).fetchall()
                for r in rows:
                    file_stats[r["item_id"]] = (r["cnt"], bool(r["multi_vol"]))
            iids = list(issue_ids)
            for start in range(0, len(iids), 200):
                chunk = iids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"""SELECT item_id, cnt FROM forgetag_stage_ids
                    WHERE kind='issue' AND item_id IN ({placeholders})""",
                    chunk,
                ).fetchall()
                for r in rows:
                    issue_counts[r["item_id"]] = r["cnt"]
        return file_stats, issue_counts

    def _load_batch_path_counts(self, candidates: list[_Candidate]) -> dict[tuple[str, str], int]:
        by_lib: dict[str, set[str]] = {}
        for candidate in candidates:
            by_lib.setdefault(candidate.library.id, set()).add(candidate.relative_path)
        counts: dict[tuple[str, str], int] = {}
        with self.jobs._connect() as db:
            for lib_id, paths_set in by_lib.items():
                paths = list(paths_set)
                for start in range(0, len(paths), 200):
                    chunk = paths[start : start + 200]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = db.execute(
                        f"""SELECT relative_path, cnt FROM forgetag_stage_paths
                        WHERE library_id=? AND relative_path IN ({placeholders})""",
                        [lib_id, *chunk],
                    ).fetchall()
                    for r in rows:
                        counts[(lib_id, r["relative_path"])] = r["cnt"]
        return counts

    def _process_snapshot_body(
        self,
        snapshot: dict[str, Any],
        config: dict[str, Any],
        volume_batches: Callable[[], Any],
        volume_ids: list[int],
        libraries: list[_Library],
        *,
        batches_processed: int = 0,
        stopping: Callable[[], bool] | None = None,
        on_phase_progress: Callable[[str, int, int, int], None] | None = None,
        on_archive_activity: Callable[[bool], None] | None = None,
    ) -> ReconciliationReport:
        total_volumes = len(volume_ids)
        policy_key = _validation_policy_key(config)

        # Refresh Core SQLite inventory without materializing full library lists in Python RAM.
        if on_phase_progress is not None:
            on_phase_progress("inventory_scan", 0, len(libraries), 0)
        for lib_index, library in enumerate(libraries, start=1):
            if stopping is not None and stopping():
                raise _SnapshotError("reconciliation_cancelled")
            self.jobs.scan_library(
                library.id, settle=config["settle_seconds"], inspect=False, return_items=False
            )
            if on_phase_progress is not None:
                on_phase_progress("inventory_scan", lib_index, len(libraries), 0)

        # Pass 1 (streamed to SQLite): compute global ID & path multiplicity.
        self._stage_index_pass(
            volume_batches,
            libraries,
            total_volumes=total_volumes,
            stopping=stopping,
            on_phase_progress=on_phase_progress,
        )

        outcomes: list[ReconciliationOutcome] = []
        outcome_counts: dict[str, int] = {}
        outcomes_truncated = False
        verified_cache_hits = 0
        folders: set[str] = set()

        def _append_outcome(outcome: ReconciliationOutcome) -> None:
            nonlocal outcomes_truncated
            outcome_counts[outcome.status] = outcome_counts.get(outcome.status, 0) + 1
            if len(outcomes) < self.max_report_outcomes or (
                outcome.status == "failed" and len(outcomes) < self.max_report_outcomes + 50
            ):
                outcomes.append(outcome)
            else:
                outcomes_truncated = True

        # Pass 2 (streamed per batch): evaluate, plan, enqueue, and flush.
        planned_volumes = 0
        plan_batches = 0
        if on_phase_progress is not None:
            on_phase_progress("archive_planning", 0, total_volumes, 0)

        for batch in volume_batches():
            if stopping is not None and stopping():
                raise _SnapshotError("reconciliation_cancelled")
            file_stats, issue_id_counts = self._load_batch_stage_counts(batch)
            batch_candidates: list[_Candidate] = []

            for volume in batch:
                for issue_index, issue in enumerate(volume["issues"]):
                    issue_id = issue["id"]
                    if not issue["files"]:
                        identity = {"volume_id": volume["id"], "issue_id": issue_id}
                        self._record(
                            _mapping_key(identity, issue_index),
                            None,
                            None,
                            identity,
                            None,
                            None,
                            "review",
                            None,
                            {"reason": "issue_has_no_files"},
                        )
                        _append_outcome(
                            ReconciliationOutcome(
                                "review", volume["id"], issue_id, reason="issue_has_no_files"
                            )
                        )
                        continue
                    resolved = []
                    for file_index, file in enumerate(issue["files"]):
                        library, relative, error = self._resolve_path(
                            file["filepath"], libraries, volume_id=volume["id"]
                        )
                        identity = {
                            "volume_id": volume["id"],
                            "issue_id": issue_id,
                            "file_id": file["id"],
                        }
                        f_cnt = file_stats.get(file["id"], (0, False))[0] if file["id"] else 0
                        i_cnt = issue_id_counts.get(issue_id, 0) if issue_id else 0
                        is_duplicate_id = f_cnt > 1 or i_cnt > 1
                        key = _mapping_key(
                            identity,
                            (volume["id"], issue_index, file_index)
                            if (file["id"] is None or is_duplicate_id)
                            else None,
                        )
                        if error:
                            self._record(
                                key,
                                None,
                                None,
                                identity,
                                None,
                                None,
                                "review",
                                None,
                                {"reason": error},
                            )
                            _append_outcome(
                                ReconciliationOutcome(
                                    "review",
                                    volume["id"],
                                    issue_id,
                                    file["id"],
                                    reason=error,
                                )
                            )
                        elif library is not None and relative is not None:
                            resolved.append((library, relative, file, identity, key))
                    if len(issue["files"]) != 1:
                        for library, relative, file, identity, key in resolved:
                            self._record(
                                key,
                                library.id,
                                relative,
                                identity,
                                None,
                                None,
                                "review",
                                None,
                                {"reason": "issue_maps_to_multiple_files"},
                            )
                            _append_outcome(
                                ReconciliationOutcome(
                                    "review",
                                    volume["id"],
                                    issue_id,
                                    file["id"],
                                    library.id,
                                    relative,
                                    reason="issue_maps_to_multiple_files",
                                )
                            )
                        continue
                    if not resolved:
                        continue
                    library, relative, file, identity, key = resolved[0]
                    if issue_id is None or file["id"] is None:
                        reason = "missing_confirmed_identity"
                        self._record(
                            key,
                            library.id,
                            relative,
                            identity,
                            None,
                            None,
                            "review",
                            None,
                            {"reason": reason},
                        )
                        _append_outcome(
                            ReconciliationOutcome(
                                "review",
                                volume["id"],
                                issue_id,
                                file["id"],
                                library.id,
                                relative,
                                reason=reason,
                            )
                        )
                        continue
                    f_cnt, f_multi_vol = file_stats.get(file["id"], (0, False))
                    i_cnt = issue_id_counts.get(issue_id, 0)
                    if f_cnt > 1 or i_cnt > 1:
                        if f_cnt > 1:
                            # Distinguish legitimate same-volume collected editions (TPBs/omnibuses)
                            # from conflicting cross-volume file identities.
                            reason = (
                                "ambiguous_shared_file_id"
                                if f_multi_vol
                                else "collected_edition_shared_file"
                            )
                        else:
                            reason = "ambiguous_kapowarr_mapping"
                        self._record(
                            key,
                            library.id,
                            relative,
                            identity,
                            None,
                            None,
                            "review",
                            None,
                            {"reason": reason},
                        )
                        _append_outcome(
                            ReconciliationOutcome(
                                "review",
                                volume["id"],
                                issue_id,
                                file["id"],
                                library.id,
                                relative,
                                reason=reason,
                            )
                        )
                        continue
                    candidate = _Candidate(
                        library,
                        relative,
                        volume,
                        issue,
                        file,
                        identity,
                        key,
                    )
                    batch_candidates.append(candidate)
                    if len(folders) < DEFAULT_MAX_REPORT_FOLDERS:
                        folders.add(str(candidate.path.parent))

            if not batch_candidates:
                self._flush_records()
                planned_volumes += len(batch)
                plan_batches += 1
                if on_phase_progress is not None:
                    on_phase_progress(
                        "archive_planning", planned_volumes, total_volumes, plan_batches
                    )
                continue

            # Load ONLY this batch's inventory rows, global path counts, and verified no-op cache.
            batch_path_counts = self._load_batch_path_counts(batch_candidates)
            cached_noops = self._load_verified_noops([c.mapping_key for c in batch_candidates])
            batch_inventory: dict[str, dict[str, Any]] = {}
            paths_by_lib: dict[str, set[str]] = {}
            for candidate in batch_candidates:
                paths_by_lib.setdefault(candidate.library.id, set()).add(candidate.relative_path)
            for lib_id, rel_paths in paths_by_lib.items():
                batch_inventory[lib_id] = self.jobs.inventory_batch(lib_id, rel_paths)

            desired_by_key: dict[str, tuple[dict[str, str] | None, str | None]] = {}
            cache_hit_keys: set[str] = set()
            plan_inputs: dict[str, list[dict[str, Any]]] = {}
            for candidate in batch_candidates:
                if candidate.path.suffix.casefold() != ".cbz":
                    continue
                item = batch_inventory.get(candidate.library.id, {}).get(candidate.relative_path)
                if (
                    item is None
                    or item.status not in ("ready", "verified")
                    or item.fingerprint is None
                ):
                    continue
                if batch_path_counts.get((candidate.library.id, candidate.relative_path), 0) > 1:
                    continue
                desired, signature = self._desired(candidate)
                desired_by_key[candidate.mapping_key] = (desired, signature)
                if desired is None or signature is None:
                    continue
                cached = cached_noops.get(candidate.mapping_key)
                if cached is not None:
                    try:
                        cached_result = json.loads(cached["result"]) if cached["result"] else {}
                    except (TypeError, ValueError):
                        cached_result = {}
                    if (
                        cached["library_id"] == candidate.library.id
                        and cached["relative_path"] == candidate.relative_path
                        and cached["fingerprint"] == _encoded(asdict(item.fingerprint))
                        and cached["signature"] == signature
                        and isinstance(cached_result, dict)
                        and cached_result.get("action") == "unchanged"
                        and cached_result.get("verified_policy") == policy_key
                    ):
                        cache_hit_keys.add(candidate.mapping_key)
                        continue
                volume_doc = {
                    "id": candidate.volume["id"],
                    "title": candidate.volume["title"],
                    "year": candidate.volume["year"],
                    "comicvine_id": candidate.volume["comicvine_id"],
                    "issues": [
                        {
                            "issue_number": candidate.issue["issue_number"],
                            "files": [{"filepath": str(candidate.path)}],
                        }
                    ],
                }
                plan_inputs.setdefault(candidate.library.id, []).append(volume_doc)

            plans = {}
            for library in libraries:
                if plan_inputs.get(library.id):
                    plans[library.id] = {
                        str(item.path): item
                        for item in plan(
                            plan_inputs[library.id],
                            library.root,
                            now=self.jobs.clock(),
                            stopping=stopping,
                            on_file_progress=(
                                (
                                    lambda _done, _tot, pv=planned_volumes, pb=plan_batches: (
                                        on_phase_progress("archive_planning", pv, total_volumes, pb)
                                    )
                                )
                                if on_phase_progress is not None
                                else None
                            ),
                            on_archive_activity=on_archive_activity,
                        )
                    }

            for candidate in batch_candidates:
                item = batch_inventory.get(candidate.library.id, {}).get(candidate.relative_path)
                if item is None:
                    self._outcome(candidate, "review", "missing_from_inventory")
                    _append_outcome(
                        self._candidate_outcome(candidate, "review", "missing_from_inventory")
                    )
                    continue
                if item.status == "settling":
                    self._outcome(candidate, "settling", "file_not_settled", item.fingerprint)
                    _append_outcome(
                        self._candidate_outcome(candidate, "settling", "file_not_settled")
                    )
                    continue
                if item.status not in ("ready", "verified") or item.fingerprint is None:
                    reason = item.reason or "inventory_review"
                    self._outcome(candidate, "review", reason, item.fingerprint)
                    _append_outcome(self._candidate_outcome(candidate, "review", reason))
                    continue
                if batch_path_counts.get((candidate.library.id, candidate.relative_path), 0) > 1:
                    self._outcome(candidate, "review", "ambiguous_file_mapping", item.fingerprint)
                    _append_outcome(
                        self._candidate_outcome(candidate, "review", "ambiguous_file_mapping")
                    )
                    continue
                desired, signature = desired_by_key.get(
                    candidate.mapping_key, self._desired(candidate)
                )
                if desired is None or signature is None:
                    self._outcome(
                        candidate, "review", "invalid_confirmed_mapping", item.fingerprint
                    )
                    _append_outcome(
                        self._candidate_outcome(candidate, "review", "invalid_confirmed_mapping")
                    )
                    continue

                if candidate.path.suffix.casefold() == ".cbz":
                    if candidate.mapping_key in cache_hit_keys:
                        verified_cache_hits += 1
                        _append_outcome(self._candidate_outcome(candidate, "no_op"))
                        continue
                    proposal = plans.get(candidate.library.id, {}).get(str(candidate.path))
                    if proposal is None or proposal.status == "review":
                        reason = _planner_reason(proposal.reason if proposal else None)
                        self._outcome(candidate, "review", reason, item.fingerprint, signature)
                        _append_outcome(self._candidate_outcome(candidate, "review", reason))
                        continue
                    if proposal.status == "unchanged":
                        result = {"action": "unchanged", "verified_policy": policy_key}
                        self._outcome(
                            candidate, "no_op", None, item.fingerprint, signature, result=result
                        )
                        _append_outcome(self._candidate_outcome(candidate, "no_op"))
                        continue
                else:
                    try:
                        plan_conversion(candidate.path, candidate.library.root)
                    except Exception as error:
                        reason = _safe_reason(error)
                        self._outcome(candidate, "review", reason, item.fingerprint, signature)
                        _append_outcome(self._candidate_outcome(candidate, "review", reason))
                        continue

                payload = self._job_payload(snapshot, config, candidate, desired, signature)
                idempotency_key = _digest(
                    {
                        "mapping": candidate.identity,
                        "signature": signature,
                        "fingerprint": asdict(item.fingerprint),
                        "settings_revision": snapshot["revision"],
                    }
                )
                try:
                    job = self.jobs.enqueue(
                        candidate.library.id,
                        candidate.relative_path,
                        JOB_KIND,
                        payload,
                        mode="preview",
                        idempotency_key=idempotency_key,
                    )
                except (OSError, ValueError):
                    self._outcome(
                        candidate,
                        "settling",
                        "source_changed_before_queue",
                        item.fingerprint,
                        signature,
                    )
                    _append_outcome(
                        self._candidate_outcome(
                            candidate, "settling", "source_changed_before_queue"
                        )
                    )
                    continue
                if job.expected != item.fingerprint:
                    self.jobs.cancel(job.id)
                    self._outcome(
                        candidate,
                        "settling",
                        "source_changed_before_queue",
                        item.fingerprint,
                        signature,
                    )
                    _append_outcome(
                        self._candidate_outcome(
                            candidate, "settling", "source_changed_before_queue"
                        )
                    )
                    continue
                status, reason = self._job_status(job)
                self._outcome(
                    candidate, status, reason, item.fingerprint, signature, job.id, job.result
                )
                _append_outcome(self._candidate_outcome(candidate, status, reason, job.id))

            self._flush_records()
            planned_volumes += len(batch)
            plan_batches += 1
            if on_phase_progress is not None:
                on_phase_progress("archive_planning", planned_volumes, total_volumes, plan_batches)

        self._record_run("completed", None)
        return ReconciliationReport(
            "completed",
            tuple(outcomes),
            tuple(sorted(folders)),
            tuple(volume_ids),
            batches_processed=batches_processed,
            outcome_counts=outcome_counts,
            outcomes_truncated=outcomes_truncated,
            verified_cache_hits=verified_cache_hits,
        )

    def _desired(self, candidate: _Candidate) -> tuple[dict[str, str] | None, str | None]:
        try:
            desired = desired_tags(candidate.volume, candidate.issue)
        except (TypeError, ValueError):
            return None, None
        signature = _digest(
            {
                "identity": candidate.identity,
                "library_id": candidate.library.id,
                "relative_path": candidate.relative_path,
                "desired": desired,
            }
        )
        return desired, signature

    def _job_payload(
        self,
        snapshot: dict[str, Any],
        config: dict[str, Any],
        candidate: _Candidate,
        desired: dict[str, str],
        signature: str,
    ) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "settings": {
                "revision": snapshot["revision"],
                "settle_seconds": config["settle_seconds"],
                "convert_cbr": config["convert_cbr"],
                "library": {"id": candidate.library.id, "root": str(candidate.library.root)},
            },
            "identity": candidate.identity,
            "signature": signature,
            "desired_tags": desired,
            "archive_kind": candidate.path.suffix[1:].casefold(),
            "volume": {
                "id": candidate.volume["id"],
                "title": candidate.volume["title"],
                "year": candidate.volume["year"],
                "comicvine_id": candidate.volume["comicvine_id"],
            },
            "issue": {
                "id": candidate.issue["id"],
                "issue_number": candidate.issue["issue_number"],
            },
            "file": {"id": candidate.file["id"], "relative_path": candidate.relative_path},
        }

    def _preview_job(self, context: JobContext) -> JobOutcome:
        payload = context.job.payload
        if (
            payload.get("schema_version") != 1
            or payload.get("file", {}).get("relative_path") != context.job.relative_path
            or payload.get("settings", {}).get("library", {}).get("id") != context.job.library_id
        ):
            raise ReviewJob("Pinned preview identity is invalid")
        if payload.get("archive_kind") == "cbr":
            try:
                plan_conversion(context.path, context.root)
            except Exception as error:
                raise ReviewJob(_safe_reason(error)) from None
            return JobOutcome(
                "completed",
                {
                    "action": "conversion_required",
                    "eligible": True,
                    "metadata_fields": sorted(payload["desired_tags"]),
                },
            )
        if payload.get("archive_kind") != "cbz":
            raise ReviewJob("Unsupported preview archive")
        volume = {
            **payload["volume"],
            "issues": [
                {
                    **payload["issue"],
                    "files": [{"filepath": str(context.path)}],
                }
            ],
        }
        try:
            [proposal] = plan([volume], context.root, now=self.jobs.clock())
        except Exception as error:
            raise ReviewJob(_safe_reason(error)) from None
        if proposal.status == "review":
            return JobOutcome("review", {"action": "review", "reason": "planner_review"})
        if proposal.status == "unchanged":
            return JobOutcome("completed", {"action": "unchanged", "fields": []})
        return JobOutcome(
            "completed",
            {
                "action": "proposed",
                "fields": sorted(field for field, _, _ in proposal.changes),
            },
        )

    def _job_status(self, job: Job) -> tuple[str, str | None]:
        if job.status in ("queued", "running"):
            return "queued", None
        if job.status == "completed":
            action = (job.result or {}).get("action")
            return ("no_op" if action == "unchanged" else "completed"), None
        if job.status == "review":
            return "review", job.error
        if job.status == "failed":
            return "failed", job.error
        return "failed", job.error or "job_cancelled"

    def _candidate_outcome(
        self,
        candidate: _Candidate,
        status: str,
        reason: str | None = None,
        job_id: str | None = None,
    ) -> ReconciliationOutcome:
        return ReconciliationOutcome(
            status,
            candidate.volume["id"],
            candidate.issue["id"],
            candidate.file["id"],
            candidate.library.id,
            candidate.relative_path,
            job_id,
            reason,
        )

    def _outcome(
        self,
        candidate: _Candidate,
        status: str,
        reason: str | None = None,
        fingerprint: scheduling.Fingerprint | None = None,
        signature: str | None = None,
        job_id: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        self._record(
            candidate.mapping_key,
            candidate.library.id,
            candidate.relative_path,
            candidate.identity,
            asdict(fingerprint) if fingerprint else None,
            signature,
            status,
            job_id,
            result or ({"reason": reason} if reason else None),
        )

    def _record(
        self,
        mapping_key: str,
        library_id: str | None,
        relative_path: str | None,
        identity: dict[str, Any],
        fingerprint: dict[str, Any] | None,
        signature: str | None,
        status: str,
        job_id: str | None,
        result: dict[str, Any] | None,
    ) -> None:
        row = (
            mapping_key,
            library_id,
            relative_path,
            _encoded(identity),
            _encoded(fingerprint) if fingerprint else None,
            signature,
            status,
            job_id,
            _encoded(result) if result else None,
            self.jobs.clock(),
        )
        if self._record_buffer is not None:
            self._record_buffer.append(row)
            return
        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO forgetag_reconciliation VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(mapping_key) DO UPDATE SET
                library_id=excluded.library_id,relative_path=excluded.relative_path,
                identity=excluded.identity,fingerprint=excluded.fingerprint,
                signature=excluded.signature,status=excluded.status,job_id=excluded.job_id,
                result=excluded.result,updated=excluded.updated""",
                row,
            )

    def _flush_records(self) -> None:
        if not self._record_buffer:
            return
        with self.jobs._connect() as db:
            db.executemany(
                """INSERT INTO forgetag_reconciliation VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(mapping_key) DO UPDATE SET
                library_id=excluded.library_id,relative_path=excluded.relative_path,
                identity=excluded.identity,fingerprint=excluded.fingerprint,
                signature=excluded.signature,status=excluded.status,job_id=excluded.job_id,
                result=excluded.result,updated=excluded.updated""",
                self._record_buffer,
            )
        self._record_buffer.clear()

    def _record_run(self, status: str, error: str | None) -> None:
        with self.jobs._connect() as db:
            db.execute(
                "INSERT INTO forgetag_reconciliation_runs VALUES (?,?,?,?)",
                (os.urandom(16).hex(), status, error, self.jobs.clock()),
            )

    def _update_job_result(self, job: Job) -> None:
        status, reason = self._job_status(job)
        with self.jobs._connect() as db:
            db.execute(
                """UPDATE forgetag_reconciliation SET status=?,result=?,updated=?
                WHERE job_id=?""",
                (
                    status,
                    _encoded(job.result or {"reason": reason}) if job.result or reason else None,
                    self.jobs.clock(),
                    job.id,
                ),
            )
