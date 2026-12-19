"""Bounded, read-only reconciliation of confirmed Kapowarr mappings."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from comicforge.core import scheduling
from comicforge.core.jobs import Job, JobContext, JobOutcome, JobStore, ReviewJob
from comicforge.core.settings import SettingsStore
from comicforge.integrations.kapowarr import KapowarrClient
from comicforge.modules.optimize.cbr import plan_conversion
from comicforge.modules.tag.planner import desired_tags, plan

JOB_KIND = "forgetag.preview"
MAX_VOLUMES = 100
MAX_FILES = 10_000
_SCHEMA_VERSION = 1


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


@dataclass(frozen=True)
class _Library:
    id: str
    root: Path
    kapowarr_root: Path | None = None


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
        max_volumes: int = MAX_VOLUMES,
        max_files: int = MAX_FILES,
    ) -> None:
        if settings.jobs.path != jobs.path:
            raise ValueError("Reconciliation must use the shared Core database")
        if (
            type(max_volumes) is not int
            or not 1 <= max_volumes <= MAX_VOLUMES
            or type(max_files) is not int
            or not 1 <= max_files <= MAX_FILES
        ):
            raise ValueError("Invalid reconciliation bounds")
        self.jobs = jobs
        self.settings = settings
        self.client = client
        self.max_volumes = max_volumes
        self.max_files = max_files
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

    def reconcile(self) -> ReconciliationReport:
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
            volumes = self._fetch_snapshot(client)
        except Exception:
            self._record_run("failed", "kapowarr_snapshot_failed")
            return ReconciliationReport(
                "failed", (ReconciliationOutcome("failed", reason="kapowarr_snapshot_failed"),)
            )

        try:
            libraries = self._libraries(config["libraries"])
        except (OSError, ValueError, KeyError, TypeError):
            self._record_run("failed", "library_configuration_invalid")
            return ReconciliationReport(
                "failed",
                (ReconciliationOutcome("failed", reason="library_configuration_invalid"),),
                volume_ids=tuple(volume["id"] for volume in volumes),
            )

        try:
            return self._process_snapshot(settings_snapshot, config, volumes, libraries)
        except Exception:
            self._record_run("failed", "reconciliation_failed")
            return ReconciliationReport(
                "failed",
                (ReconciliationOutcome("failed", reason="reconciliation_failed"),),
                volume_ids=tuple(volume["id"] for volume in volumes),
            )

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

    def _fetch_snapshot(self, client: KapowarrClient) -> list[dict[str, Any]]:
        identifiers = client.list_volumes()
        if not isinstance(identifiers, list) or len(identifiers) > self.max_volumes:
            raise ValueError("Kapowarr volume snapshot exceeds limit")
        volume_ids = []
        for item in identifiers:
            volume_id = _positive_id(item.get("id")) if isinstance(item, dict) else None
            if volume_id is None or volume_id in volume_ids:
                raise ValueError("Invalid Kapowarr volume snapshot")
            volume_ids.append(volume_id)

        volumes = []
        issue_ids: set[int] = set()
        file_ids: set[int] = set()
        file_count = 0
        for volume_id in volume_ids:
            volume = client.get_volume(volume_id)
            if (
                not isinstance(volume, dict)
                or _positive_id(volume.get("id")) != volume_id
                or not isinstance(volume.get("issues"), list)
            ):
                raise ValueError("Incomplete Kapowarr volume snapshot")
            issues = []
            for issue in volume["issues"]:
                if not isinstance(issue, dict) or "issue_number" not in issue:
                    raise ValueError("Incomplete Kapowarr issue snapshot")
                if not isinstance(issue.get("files"), list):
                    raise ValueError("Incomplete Kapowarr file snapshot")
                issue_id = _positive_id(issue.get("id"))
                if issue_id is not None:
                    if issue_id in issue_ids:
                        raise ValueError("Ambiguous Kapowarr issue identity")
                    issue_ids.add(issue_id)
                files = []
                for file in issue["files"]:
                    file_count += 1
                    if file_count > self.max_files:
                        raise ValueError("Kapowarr file snapshot exceeds limit")
                    if (
                        not isinstance(file, dict)
                        or not isinstance(file.get("filepath"), str)
                        or not file["filepath"].strip()
                    ):
                        raise ValueError("Incomplete Kapowarr file snapshot")
                    file_id = _positive_id(file.get("id"))
                    if file_id is not None:
                        if file_id in file_ids:
                            raise ValueError("Ambiguous Kapowarr file identity")
                        file_ids.add(file_id)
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
        return volumes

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
            result.append(_Library(item["id"], registered, kapowarr_root))
        return result

    def _resolve_path(
        self, value: str, libraries: list[_Library]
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

    def _process_snapshot(
        self,
        snapshot: dict[str, Any],
        config: dict[str, Any],
        volumes: list[dict[str, Any]],
        libraries: list[_Library],
    ) -> ReconciliationReport:
        inventory = {
            library.id: {
                item.relative_path: item
                for item in self.jobs.scan_library(
                    library.id, settle=config["settle_seconds"], inspect=False
                )
            }
            for library in libraries
        }
        outcomes: list[ReconciliationOutcome] = []
        candidates: list[_Candidate] = []
        folders: set[str] = set()
        path_mapping_counts: dict[tuple[str, str], int] = {}

        for volume in volumes:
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
                    outcomes.append(
                        ReconciliationOutcome(
                            "review", volume["id"], issue_id, reason="issue_has_no_files"
                        )
                    )
                    continue
                resolved = []
                for file_index, file in enumerate(issue["files"]):
                    library, relative, error = self._resolve_path(file["filepath"], libraries)
                    identity = {
                        "volume_id": volume["id"],
                        "issue_id": issue_id,
                        "file_id": file["id"],
                    }
                    key = _mapping_key(
                        identity,
                        (issue_index, file_index) if file["id"] is None else None,
                    )
                    if error:
                        self._record(
                            key, None, None, identity, None, None, "review", None, {"reason": error}
                        )
                        outcomes.append(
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
                        outcomes.append(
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
                    outcomes.append(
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
                candidates.append(candidate)
                path_key = (library.id, relative)
                path_mapping_counts[path_key] = path_mapping_counts.get(path_key, 0) + 1
                folders.add(str(candidate.path.parent))

        plan_inputs: dict[str, list[dict[str, Any]]] = {}
        for candidate in candidates:
            if candidate.path.suffix.casefold() != ".cbz":
                continue
            item = inventory[candidate.library.id].get(candidate.relative_path)
            if item is None or item.status not in ("ready", "verified") or item.fingerprint is None:
                continue
            volume = {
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
            plan_inputs.setdefault(candidate.library.id, []).append(volume)

        plans = {}
        for library in libraries:
            if plan_inputs.get(library.id):
                plans[library.id] = {
                    str(item.path): item
                    for item in plan(plan_inputs[library.id], library.root, now=self.jobs.clock())
                }

        for candidate in candidates:
            item = inventory[candidate.library.id].get(candidate.relative_path)
            if item is None:
                self._outcome(candidate, "review", "missing_from_inventory")
                outcomes.append(
                    self._candidate_outcome(candidate, "review", "missing_from_inventory")
                )
                continue
            if item.status == "settling":
                self._outcome(candidate, "settling", "file_not_settled", item.fingerprint)
                outcomes.append(self._candidate_outcome(candidate, "settling", "file_not_settled"))
                continue
            if item.status not in ("ready", "verified") or item.fingerprint is None:
                reason = item.reason or "inventory_review"
                self._outcome(candidate, "review", reason, item.fingerprint)
                outcomes.append(self._candidate_outcome(candidate, "review", reason))
                continue
            if path_mapping_counts[(candidate.library.id, candidate.relative_path)] > 1:
                self._outcome(candidate, "review", "ambiguous_file_mapping", item.fingerprint)
                outcomes.append(
                    self._candidate_outcome(candidate, "review", "ambiguous_file_mapping")
                )
                continue
            desired, signature = self._desired(candidate)
            if desired is None or signature is None:
                self._outcome(candidate, "review", "invalid_confirmed_mapping", item.fingerprint)
                outcomes.append(
                    self._candidate_outcome(candidate, "review", "invalid_confirmed_mapping")
                )
                continue

            if candidate.path.suffix.casefold() == ".cbz":
                proposal = plans.get(candidate.library.id, {}).get(str(candidate.path))
                if proposal is None or proposal.status == "review":
                    reason = _planner_reason(proposal.reason if proposal else None)
                    self._outcome(candidate, "review", reason, item.fingerprint, signature)
                    outcomes.append(self._candidate_outcome(candidate, "review", reason))
                    continue
                if proposal.status == "unchanged":
                    result = {"action": "unchanged"}
                    self._outcome(
                        candidate, "no_op", None, item.fingerprint, signature, result=result
                    )
                    outcomes.append(self._candidate_outcome(candidate, "no_op"))
                    continue
            else:
                try:
                    plan_conversion(candidate.path, candidate.library.root)
                except Exception as error:
                    reason = _safe_reason(error)
                    self._outcome(candidate, "review", reason, item.fingerprint, signature)
                    outcomes.append(self._candidate_outcome(candidate, "review", reason))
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
                outcomes.append(
                    self._candidate_outcome(candidate, "settling", "source_changed_before_queue")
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
                outcomes.append(
                    self._candidate_outcome(candidate, "settling", "source_changed_before_queue")
                )
                continue
            status, reason = self._job_status(job)
            self._outcome(
                candidate, status, reason, item.fingerprint, signature, job.id, job.result
            )
            outcomes.append(self._candidate_outcome(candidate, status, reason, job.id))

        self._record_run("completed", None)
        return ReconciliationReport(
            "completed",
            tuple(outcomes),
            tuple(sorted(folders)),
            tuple(volume["id"] for volume in volumes),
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
        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO forgetag_reconciliation VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(mapping_key) DO UPDATE SET
                library_id=excluded.library_id,relative_path=excluded.relative_path,
                identity=excluded.identity,fingerprint=excluded.fingerprint,
                signature=excluded.signature,status=excluded.status,job_id=excluded.job_id,
                result=excluded.result,updated=excluded.updated""",
                (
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
                ),
            )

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
