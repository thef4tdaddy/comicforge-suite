"""Explicit selection, reading-list batches, resumable runs, and Observer mode for ForgeOptimize.

Reuses the ForgeOptimize image engine, canonical JSON flows, and Core JobStore locks
while keeping ForgeOptimize's queue isolated from normal ForgeTag processing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from comicforge.core import scheduling
from comicforge.core.flows import Flow, Step
from comicforge.core.jobs import ARCHIVES, Job, JobStore
from comicforge.core.settings import (
    LibraryObserverSettings,
    OptimizeProfileSettings,
    SettingsStore,
)
from comicforge.integrations.kavita import KavitaClient, KavitaError

logger = logging.getLogger("comicforge.optimize.batches")

OPTIMIZE_MANUAL_KIND = "forgeoptimize.manual"
OPTIMIZE_OBSERVER_KIND = "forgeoptimize.observer"
OPTIMIZE_JOB_KINDS = (OPTIMIZE_MANUAL_KIND, OPTIMIZE_OBSERVER_KIND)
FORGETAG_JOB_KINDS = ("forgetag.automatic", "forgetag.rollback")

SelectionScopeType = Literal["archives", "series", "reading_list", "library"]
BatchMode = Literal["preview", "write"]
BatchStatus = Literal["queued", "running", "paused", "completed", "cancelled", "failed"]

_PRIORITY_OBSERVER_BACKFILL = 0
_PRIORITY_MANUAL = 5
_PRIORITY_OBSERVER_ARRIVAL = 10


def profile_fingerprint(profile: OptimizeProfileSettings | Mapping[str, Any]) -> str:
    """Stable SHA-256 fingerprint for an optimization profile."""
    if isinstance(profile, OptimizeProfileSettings):
        data = profile.model_dump(mode="json")
    else:
        data = OptimizeProfileSettings.model_validate(dict(profile)).model_dump(mode="json")
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_relative_path(value: str) -> str:
    path = Path(value)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("Archive path must be relative to its library")
    return path.as_posix()


def _normalize_series_prefix(value: str) -> str:
    cleaned = value.strip().replace("\\", "/").strip("/")
    path = Path(cleaned)
    if not cleaned or path.is_absolute() or ".." in path.parts:
        raise ValueError("Series prefix must be a relative folder path")
    return path.as_posix()


def _normalize_posix_path(value: str) -> str | None:
    text = value.strip().replace("\\", "/")
    if not text or not text.startswith("/") or ".." in Path(text).parts:
        return None
    return text.rstrip("/") or "/"


def _fingerprint_json(fp: scheduling.Fingerprint) -> str:
    return json.dumps(asdict(fp), sort_keys=True, separators=(",", ":"))


def _step_result(job: Job) -> dict[str, Any]:
    if not isinstance(job.result, dict):
        return {}
    steps = job.result.get("steps")
    if isinstance(steps, list) and steps:
        last = steps[-1]
        if isinstance(last, dict) and isinstance(last.get("result"), dict):
            return dict(last["result"])
    return {}


class OptimizationBatchService:
    """Durable batch selection, preview, execution, pause/resume, and Observer mode."""

    def __init__(
        self,
        jobs: JobStore,
        settings: SettingsStore,
        *,
        kavita_factory: Callable[[str, str], KavitaClient] | None = None,
        reading_list_provider: Callable[[int], dict[str, Any]] | None = None,
        reading_lists_provider: Callable[[], list[dict[str, Any]]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.jobs = jobs
        self.settings = settings
        self._kavita_factory = kavita_factory or (lambda url, key: KavitaClient(url, key))
        self._reading_list_provider = reading_list_provider
        self._reading_lists_provider = reading_lists_provider
        self._clock = clock or jobs.clock
        from comicforge.modules.flow_plugins import builtins

        self._registry = builtins()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS optimize_batches (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL CHECK(source IN ('manual','observer')),
                library_id TEXT,
                scope_type TEXT NOT NULL
                    CHECK(scope_type IN ('archives','series','reading_list','library','observer')),
                scope_json TEXT NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('preview','write')),
                profile_json TEXT NOT NULL,
                profile_hash TEXT NOT NULL,
                keep_originals INTEGER NOT NULL DEFAULT 0,
                max_archives INTEGER,
                status TEXT NOT NULL
                    CHECK(status IN ('queued','running','paused','completed','cancelled','failed')),
                total_items INTEGER NOT NULL DEFAULT 0,
                eligible_items INTEGER NOT NULL DEFAULT 0,
                skipped_items INTEGER NOT NULL DEFAULT 0,
                unresolved_items INTEGER NOT NULL DEFAULT 0,
                completed_items INTEGER NOT NULL DEFAULT 0,
                failed_items INTEGER NOT NULL DEFAULT 0,
                review_items INTEGER NOT NULL DEFAULT 0,
                unresolved_json TEXT,
                created REAL NOT NULL,
                updated REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS optimize_batch_items (
                batch_id TEXT NOT NULL REFERENCES optimize_batches(id),
                job_id TEXT REFERENCES jobs(id),
                library_id TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL CHECK(status IN (
                    'queued','paused','running','completed','skipped','failed','review','cancelled'
                )),
                source_fingerprint TEXT,
                reason TEXT,
                bytes_before INTEGER,
                bytes_after INTEGER,
                bytes_saved INTEGER,
                original_kept INTEGER NOT NULL DEFAULT 0,
                created REAL NOT NULL,
                updated REAL NOT NULL,
                PRIMARY KEY(batch_id, library_id, relative_path)
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS optimize_items_queue
                ON optimize_batch_items(status, priority DESC, created ASC)""")
            db.execute("""CREATE TABLE IF NOT EXISTS optimize_processed (
                library_id TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                profile_hash TEXT NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('preview','write')),
                fingerprint_json TEXT NOT NULL,
                source_sha256 TEXT,
                target_sha256 TEXT,
                outcome TEXT NOT NULL,
                processed_at REAL NOT NULL,
                PRIMARY KEY(library_id, relative_path, profile_hash, mode)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS optimize_observer_state (
                library_id TEXT PRIMARY KEY REFERENCES libraries(id),
                backfill_completed INTEGER NOT NULL DEFAULT 0,
                backfill_batch_id TEXT,
                last_reconciled_at REAL,
                last_profile_hash TEXT,
                last_mode TEXT,
                updated REAL NOT NULL
            )""")

    def _current_settings(self) -> dict[str, Any]:
        return self.settings.snapshot()["settings"]

    def is_enabled(self) -> bool:
        return bool(self._current_settings().get("modules", {}).get("forgeoptimize", False))

    def _require_enabled(self) -> dict[str, Any]:
        cfg = self._current_settings()
        if not cfg.get("modules", {}).get("forgeoptimize", False):
            raise PermissionError("ForgeOptimize module is disabled")
        return cfg

    def _kavita_client(self) -> KavitaClient:
        cfg = self._current_settings()
        kavita_cfg = cfg.get("kavita") or {}
        if not kavita_cfg.get("enabled") or not kavita_cfg.get("url"):
            raise ValueError("Kavita integration is not enabled")
        api_key = self.settings.credential("kavita_api_key")
        if not api_key:
            raise ValueError("Kavita API key is not configured")
        return self._kavita_factory(str(kavita_cfg["url"]), api_key)

    def list_reading_lists(self) -> list[dict[str, Any]]:
        """List existing Kavita reading lists read-only (via ForgeSync if present, else Kavita)."""
        if self._reading_lists_provider is not None:
            return list(self._reading_lists_provider())
        client = self._kavita_client()
        return client.reading_lists()

    def _fetch_reading_list(self, list_id: int) -> dict[str, Any]:
        if self._reading_list_provider is not None:
            return dict(self._reading_list_provider(list_id))
        client = self._kavita_client()
        listing = client.reading_list_items(list_id)
        enriched_items: list[dict[str, Any]] = []
        for raw_item in listing.get("items") or []:
            chapter_id = raw_item.get("chapterId")
            entry = dict(raw_item)
            if type(chapter_id) is int and chapter_id > 0:
                try:
                    chapter = client.chapter(chapter_id)
                    entry["files"] = (
                        chapter.get("files") if isinstance(chapter.get("files"), list) else []
                    )
                except KavitaError:
                    entry["files"] = []
                    entry["chapter_error"] = "chapter_unavailable"
            enriched_items.append(entry)
        return {
            "id": listing["id"],
            "title": listing["title"],
            "items": enriched_items,
        }

    def _has_active_forgetag_job(self, library_id: str, relative_path: str) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT 1 FROM jobs
                WHERE library_id=? AND relative_path=?
                AND kind IN (?,?)
                AND status IN ('queued','running') LIMIT 1""",
                (library_id, relative_path, *FORGETAG_JOB_KINDS),
            ).fetchone()
        return row is not None

    def _is_already_processed(
        self,
        library_id: str,
        relative_path: str,
        p_hash: str,
        mode: BatchMode,
        fp_json: str,
    ) -> bool:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT fingerprint_json FROM optimize_processed
                WHERE library_id=? AND relative_path=? AND profile_hash=? AND mode=?""",
                (library_id, relative_path, p_hash, mode),
            ).fetchone()
        return row is not None and row["fingerprint_json"] == fp_json

    def _record_processed(
        self,
        library_id: str,
        relative_path: str,
        p_hash: str,
        mode: BatchMode,
        fp_json: str,
        *,
        source_sha256: str | None = None,
        target_sha256: str | None = None,
        outcome: str = "completed",
    ) -> None:
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO optimize_processed
                (library_id, relative_path, profile_hash, mode, fingerprint_json,
                 source_sha256, target_sha256, outcome, processed_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(library_id, relative_path, profile_hash, mode) DO UPDATE SET
                    fingerprint_json=excluded.fingerprint_json,
                    source_sha256=excluded.source_sha256,
                    target_sha256=excluded.target_sha256,
                    outcome=excluded.outcome,
                    processed_at=excluded.processed_at""",
                (
                    library_id,
                    relative_path,
                    p_hash,
                    mode,
                    fp_json,
                    source_sha256,
                    target_sha256,
                    outcome,
                    now,
                ),
            )

    def _ensure_libraries_registered(self, cfg: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        libraries = {lib["id"]: lib for lib in cfg.get("libraries") or []}
        for lib_id, lib in libraries.items():
            try:
                self.jobs.library_root(lib_id)
            except KeyError:
                root = Path(lib["root"])
                if root.is_dir():
                    self.jobs.register_library(lib_id, root)
        return libraries

    def series_folders(self, library_id: str, search: str = "") -> list[str]:
        libraries = self._require_enabled()["libraries"]
        if not any(library["id"] == library_id for library in libraries):
            raise ValueError("Select a registered library")
        needle = search.strip().casefold()
        folders: dict[str, None] = {}
        with self.jobs._connect() as db:
            for row in db.execute(
                """SELECT relative_path FROM inventory WHERE library_id=?
                AND status IN ('ready','verified','settling') ORDER BY relative_path""",
                (library_id,),
            ):
                folder, separator, _ = row["relative_path"].rpartition("/")
                if separator and needle in folder.casefold():
                    folders[folder] = None
                    if len(folders) == 100:
                        break
        return list(folders)

    def _inventory_map(
        self,
        library_id: str,
        prefixes: list[str] | None = None,
        profile_hash: str | None = None,
        mode: BatchMode = "preview",
    ) -> dict[str, dict[str, Any]]:
        ranges = [(prefix, prefix + "/", prefix + "0") for prefix in prefixes or []]
        clause = " OR ".join(
            "(relative_path = ? OR (relative_path >= ? AND relative_path < ?))" for _ in ranges
        )
        selection = f" AND ({clause})" if clause else ""
        with self.jobs._connect() as db:
            rows = db.execute(
                f"""SELECT relative_path, fingerprint, status, digest, reason,
                (SELECT fingerprint_json FROM optimize_processed AS p
                 WHERE p.library_id=inventory.library_id AND p.relative_path=inventory.relative_path
                 AND p.profile_hash=? AND p.mode=?) AS processed_fingerprint
                FROM inventory WHERE library_id=?{selection} ORDER BY relative_path ASC""",
                (
                    profile_hash,
                    mode,
                    library_id,
                    *(value for pair in ranges for value in pair),
                ),
            ).fetchall()
            active_tag_paths = {
                row["relative_path"]
                for row in db.execute(
                    """SELECT relative_path FROM jobs WHERE library_id=?
                    AND kind IN (?,?) AND status IN ('queued','running')""",
                    (library_id, *FORGETAG_JOB_KINDS),
                )
            }
        return {
            row["relative_path"]: {
                "relative_path": row["relative_path"],
                "fingerprint": row["fingerprint"],
                "status": row["status"],
                "digest": row["digest"],
                "reason": row["reason"],
                "processed_fingerprint": row["processed_fingerprint"],
                "active_tag_job": row["relative_path"] in active_tag_paths,
            }
            for row in rows
        }

    def _map_kavita_file_to_library(
        self,
        file_path: str,
        libraries: Mapping[str, dict[str, Any]],
    ) -> tuple[list[tuple[str, str]], str | None]:
        normalized = _normalize_posix_path(file_path)
        if normalized is None:
            return [], "invalid_remote_path"
        matches: list[tuple[str, str]] = []
        for lib_id, lib in libraries.items():
            mapped_root = lib.get("kavita_root") or lib.get("root")
            if not mapped_root:
                continue
            root_norm = _normalize_posix_path(str(mapped_root))
            if root_norm is None:
                continue
            prefix = root_norm if root_norm.endswith("/") else root_norm + "/"
            if normalized.startswith(prefix):
                rel = normalized[len(prefix) :]
                try:
                    rel_clean = _normalize_relative_path(rel)
                except ValueError:
                    continue
                if Path(rel_clean).suffix.lower() in ARCHIVES:
                    matches.append((lib_id, rel_clean))
        if not matches:
            return [], "unmapped_library_root"
        return matches, None

    def preview_selection(
        self,
        *,
        scope_type: SelectionScopeType,
        library_id: str | None = None,
        archives: list[dict[str, str]] | None = None,
        series: list[str] | None = None,
        reading_list_id: int | None = None,
        mode: BatchMode = "preview",
        profile: OptimizeProfileSettings | Mapping[str, Any] | None = None,
        max_archives: int | None = None,
        scan_libraries: bool = True,
        inventory_max_age: float = 0,
    ) -> dict[str, Any]:
        """Preview an explicit ForgeOptimize selection without enqueueing or writing anything."""
        cfg = self._require_enabled()
        libraries = self._ensure_libraries_registered(cfg)
        resolved_profile = (
            profile
            if isinstance(profile, OptimizeProfileSettings)
            else OptimizeProfileSettings.model_validate(
                dict(profile)
                if profile is not None
                else cfg.get("optimize", {}).get("default_profile", {})
            )
        )
        if (
            mode == "write"
            and resolved_profile.mode == "lossy"
            and not resolved_profile.allow_lossy
        ):
            raise PermissionError(
                "Lossy optimization writes require explicit allow_lossy=True opt-in"
            )
        if max_archives is not None and (type(max_archives) is not int or max_archives < 1):
            raise ValueError("max_archives must be a positive integer")

        p_hash = profile_fingerprint(resolved_profile)
        settle = float(cfg.get("settle_seconds", 300))

        candidates: list[tuple[str, str]] = []
        seen_candidates: set[tuple[str, str]] = set()
        unresolved: list[dict[str, Any]] = []
        deduplicated_count = 0
        reading_list_meta: dict[str, Any] | None = None

        libraries_to_scan: set[str] = set()
        if scope_type == "library":
            if not library_id or library_id not in libraries:
                raise ValueError("Full-library selection requires one registered library_id")
            libraries_to_scan.add(library_id)
        elif scope_type == "series":
            if not library_id or library_id not in libraries:
                raise ValueError("Series selection requires one registered library_id")
            if not series:
                raise ValueError("Series selection requires at least one series prefix")
            libraries_to_scan.add(library_id)
        elif scope_type == "archives":
            if not archives:
                raise ValueError("Archive selection requires at least one archive")
            for item in archives:
                lib_id = item.get("library_id") or library_id
                if lib_id and lib_id in libraries:
                    libraries_to_scan.add(lib_id)
        elif scope_type == "reading_list":
            if type(reading_list_id) is not int or reading_list_id <= 0:
                raise ValueError("reading_list_id must be a positive integer")
            libraries_to_scan.update(libraries.keys())
        else:
            raise ValueError("Unsupported selection scope")

        if scan_libraries:
            for lib_id in sorted(libraries_to_scan):
                try:
                    self.jobs.scan_library(
                        lib_id, settle=settle, return_items=False, max_age=inventory_max_age
                    )
                except (KeyError, OSError, RuntimeError, ValueError):
                    pass

        prefixes = (
            [_normalize_series_prefix(prefix) for prefix in series]
            if scope_type == "series" and series
            else None
        )
        inventories = {
            lib_id: self._inventory_map(lib_id, prefixes, p_hash, mode)
            for lib_id in libraries_to_scan
        }
        roots = {lib_id: self.jobs.library_root(lib_id) for lib_id in libraries_to_scan}

        if scope_type == "library":
            assert library_id is not None
            for rel, item in inventories.get(library_id, {}).items():
                if item["status"] == "missing":
                    continue
                key = (library_id, rel)
                if key not in seen_candidates:
                    seen_candidates.add(key)
                    candidates.append(key)

        elif scope_type == "series":
            assert library_id is not None and series is not None
            assert prefixes is not None
            inv = inventories.get(library_id, {})
            for prefix in prefixes:
                matched_prefix = False
                for rel, item in inv.items():
                    if item["status"] == "missing":
                        continue
                    if rel == prefix or rel.startswith(prefix + "/"):
                        matched_prefix = True
                        key = (library_id, rel)
                        if key in seen_candidates:
                            deduplicated_count += 1
                        else:
                            seen_candidates.add(key)
                            candidates.append(key)
                if not matched_prefix:
                    unresolved.append(
                        {
                            "library_id": library_id,
                            "series": prefix,
                            "reason": "series_not_found",
                        }
                    )

        elif scope_type == "archives":
            assert archives is not None
            for item in archives:
                lib_id = item.get("library_id") or library_id
                raw_rel = item.get("relative_path")
                if not lib_id or lib_id not in libraries:
                    unresolved.append(
                        {
                            "library_id": lib_id,
                            "relative_path": raw_rel,
                            "reason": "unknown_library",
                        }
                    )
                    continue
                if not isinstance(raw_rel, str) or not raw_rel.strip():
                    unresolved.append(
                        {
                            "library_id": lib_id,
                            "relative_path": raw_rel,
                            "reason": "invalid_path",
                        }
                    )
                    continue
                try:
                    rel = _normalize_relative_path(raw_rel)
                except ValueError:
                    unresolved.append(
                        {
                            "library_id": lib_id,
                            "relative_path": raw_rel,
                            "reason": "invalid_path",
                        }
                    )
                    continue
                if Path(rel).suffix.lower() not in ARCHIVES:
                    unresolved.append(
                        {
                            "library_id": lib_id,
                            "relative_path": rel,
                            "reason": "unsupported_archive_type",
                        }
                    )
                    continue
                root = self.jobs.library_root(lib_id)
                full_path = root / rel
                if not full_path.is_file() or full_path.is_symlink():
                    unresolved.append(
                        {
                            "library_id": lib_id,
                            "relative_path": rel,
                            "reason": "missing_local_file",
                        }
                    )
                    continue
                key = (lib_id, rel)
                if key in seen_candidates:
                    deduplicated_count += 1
                else:
                    seen_candidates.add(key)
                    candidates.append(key)

        elif scope_type == "reading_list":
            assert reading_list_id is not None
            listing = self._fetch_reading_list(reading_list_id)
            reading_list_meta = {
                "id": listing["id"],
                "title": listing.get("title", f"Reading list {reading_list_id}"),
                "item_count": len(listing.get("items") or []),
            }
            for index, raw_item in enumerate(listing.get("items") or []):
                chapter_id = raw_item.get("chapterId")
                series_name = raw_item.get("seriesName")
                chapter_num = raw_item.get("chapterNumber")
                if raw_item.get("chapter_error"):
                    unresolved.append(
                        {
                            "index": index,
                            "chapter_id": chapter_id,
                            "series_name": series_name,
                            "chapter_number": chapter_num,
                            "reason": str(raw_item["chapter_error"]),
                        }
                    )
                    continue
                files = raw_item.get("files")
                if not isinstance(files, list) or not files:
                    unresolved.append(
                        {
                            "index": index,
                            "chapter_id": chapter_id,
                            "series_name": series_name,
                            "chapter_number": chapter_num,
                            "reason": "missing_chapter_file",
                        }
                    )
                    continue
                resolved_local: list[tuple[str, str]] = []
                mapping_reasons: set[str] = set()
                for file_entry in files:
                    if not isinstance(file_entry, dict):
                        continue
                    file_path = file_entry.get("filePath")
                    if not isinstance(file_path, str) or not file_path.strip():
                        mapping_reasons.add("missing_chapter_file")
                        continue
                    matches, err = self._map_kavita_file_to_library(file_path, libraries)
                    if err:
                        mapping_reasons.add(err)
                        continue
                    for match_lib, match_rel in matches:
                        root = self.jobs.library_root(match_lib)
                        candidate_path = root / match_rel
                        if candidate_path.is_file() and not candidate_path.is_symlink():
                            if (match_lib, match_rel) not in resolved_local:
                                resolved_local.append((match_lib, match_rel))
                        else:
                            mapping_reasons.add("missing_local_file")
                if len(resolved_local) == 1:
                    key = resolved_local[0]
                    if key in seen_candidates:
                        deduplicated_count += 1
                    else:
                        seen_candidates.add(key)
                        candidates.append(key)
                elif len(resolved_local) > 1:
                    unresolved.append(
                        {
                            "index": index,
                            "chapter_id": chapter_id,
                            "series_name": series_name,
                            "chapter_number": chapter_num,
                            "reason": "ambiguous_match",
                            "matches": [
                                {"library_id": lib_id, "relative_path": rel}
                                for lib_id, rel in resolved_local
                            ],
                        }
                    )
                else:
                    reason = (
                        "missing_local_file"
                        if "missing_local_file" in mapping_reasons
                        else next(iter(sorted(mapping_reasons)), "unmapped_library_root")
                    )
                    unresolved.append(
                        {
                            "index": index,
                            "chapter_id": chapter_id,
                            "series_name": series_name,
                            "chapter_number": chapter_num,
                            "reason": reason,
                        }
                    )

        eligible: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for lib_id, rel in candidates:
            inv_item = inventories.get(lib_id, {}).get(rel)
            if inv_item is None:
                skipped.append(
                    {"library_id": lib_id, "relative_path": rel, "reason": "not_in_inventory"}
                )
                continue
            try:
                fp = scheduling.fingerprint(roots[lib_id] / rel)
                fp_json = _fingerprint_json(fp)
            except OSError:
                unresolved.append(
                    {
                        "library_id": lib_id,
                        "relative_path": rel,
                        "reason": "missing_local_file",
                    }
                )
                continue
            if inv_item["processed_fingerprint"] == fp_json:
                skipped.append(
                    {
                        "library_id": lib_id,
                        "relative_path": rel,
                        "reason": "already_processed",
                    }
                )
                continue
            status = inv_item["status"]
            if status == "settling":
                skipped.append({"library_id": lib_id, "relative_path": rel, "reason": "settling"})
                continue
            if status not in ("ready", "verified"):
                skipped.append(
                    {
                        "library_id": lib_id,
                        "relative_path": rel,
                        "reason": f"inventory_{status}",
                    }
                )
                continue
            if inv_item["active_tag_job"]:
                skipped.append(
                    {
                        "library_id": lib_id,
                        "relative_path": rel,
                        "reason": "active_forgetag_job",
                    }
                )
                continue
            if max_archives is not None and len(eligible) >= max_archives:
                skipped.append(
                    {
                        "library_id": lib_id,
                        "relative_path": rel,
                        "reason": "max_archives_limit",
                    }
                )
                continue
            eligible.append(
                {
                    "library_id": lib_id,
                    "relative_path": rel,
                    "fingerprint": fp_json,
                }
            )

        selection_revision = hashlib.sha256(
            json.dumps([mode, p_hash, eligible], sort_keys=True).encode("utf-8")
        ).hexdigest()
        return {
            "scope_type": scope_type,
            "library_id": library_id,
            "mode": mode,
            "selection_revision": selection_revision,
            "profile": resolved_profile.model_dump(mode="json"),
            "profile_hash": p_hash,
            "max_archives": max_archives,
            "reading_list": reading_list_meta,
            "total_candidates": len(candidates),
            "deduplicated_count": deduplicated_count,
            "eligible_count": len(eligible),
            "skipped_count": len(skipped),
            "unresolved_count": len(unresolved),
            "eligible": eligible,
            "skipped": skipped,
            "unresolved": unresolved,
        }

    def create_batch(
        self,
        *,
        scope_type: SelectionScopeType,
        library_id: str | None = None,
        archives: list[dict[str, str]] | None = None,
        series: list[str] | None = None,
        reading_list_id: int | None = None,
        mode: BatchMode = "preview",
        profile: OptimizeProfileSettings | Mapping[str, Any] | None = None,
        max_archives: int | None = None,
        keep_originals: bool = False,
        confirm_write: bool = False,
        expected_count: int | None = None,
        selection_revision: str | None = None,
        scan_libraries: bool = True,
        inventory_max_age: float = 0,
    ) -> dict[str, Any]:
        """Persist a manual ForgeOptimize batch after explicit scope and write checks."""
        if mode == "write" and confirm_write is not True:
            raise PermissionError(
                "Starting an optimization write batch requires explicit confirm_write=True"
            )
        preview = self.preview_selection(
            scope_type=scope_type,
            library_id=library_id,
            archives=archives,
            series=series,
            reading_list_id=reading_list_id,
            mode=mode,
            profile=profile,
            max_archives=max_archives,
            scan_libraries=scan_libraries,
            inventory_max_age=inventory_max_age,
        )
        if expected_count is not None and expected_count != preview["eligible_count"]:
            raise ValueError(
                "Eligible archive count changed since preview "
                f"({expected_count} != {preview['eligible_count']})"
            )

        if selection_revision is not None and selection_revision != preview["selection_revision"]:
            raise ValueError("Optimization selection changed. Preview it again before starting.")

        now = self._clock()
        batch_id = uuid.uuid4().hex
        scope_payload = {
            "scope_type": scope_type,
            "library_id": library_id,
            "archives": archives,
            "series": series,
            "reading_list_id": reading_list_id,
            "reading_list": preview["reading_list"],
        }
        eligible_items = preview["eligible"]
        initial_status: BatchStatus = "queued" if eligible_items else "completed"

        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO optimize_batches (
                    id, source, library_id, scope_type, scope_json, mode,
                    profile_json, profile_hash, keep_originals, max_archives,
                    status, total_items, eligible_items, skipped_items, unresolved_items,
                    completed_items, failed_items, review_items, unresolved_json,
                    created, updated
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    batch_id,
                    "manual",
                    library_id,
                    scope_type,
                    json.dumps(scope_payload, sort_keys=True),
                    mode,
                    json.dumps(preview["profile"], sort_keys=True),
                    preview["profile_hash"],
                    1 if keep_originals else 0,
                    max_archives,
                    initial_status,
                    preview["total_candidates"],
                    preview["eligible_count"],
                    preview["skipped_count"],
                    preview["unresolved_count"],
                    0,
                    0,
                    0,
                    json.dumps(preview["unresolved"][:200]),
                    now,
                    now,
                ),
            )
            for item in eligible_items:
                db.execute(
                    """INSERT INTO optimize_batch_items (
                        batch_id, library_id, relative_path, priority, status,
                        source_fingerprint, created, updated
                    ) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        batch_id,
                        item["library_id"],
                        item["relative_path"],
                        _PRIORITY_MANUAL,
                        "queued",
                        item["fingerprint"],
                        now,
                        now,
                    ),
                )
        logger.info(
            "ForgeOptimize manual batch %s created: scope=%s mode=%s "
            "eligible=%d skipped=%d unresolved=%d",
            batch_id[:12],
            scope_type,
            mode,
            preview["eligible_count"],
            preview["skipped_count"],
            preview["unresolved_count"],
        )
        return self.get_batch(batch_id)

    def pause_batch(self, batch_id: str) -> dict[str, Any]:
        """Pause queued items in a batch while allowing any active atomic write to finish."""
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM optimize_batches WHERE id=?", (batch_id,)
            ).fetchone()
            if row is None:
                raise KeyError("Unknown optimization batch")
            if row["status"] in ("completed", "cancelled", "failed"):
                raise ValueError("Completed or cancelled batches cannot be paused")
            db.execute(
                "UPDATE optimize_batches SET status='paused', updated=? WHERE id=?",
                (now, batch_id),
            )
            db.execute(
                """UPDATE optimize_batch_items SET status='paused', updated=?
                WHERE batch_id=? AND status='queued'""",
                (now, batch_id),
            )
        return self.get_batch(batch_id)

    def resume_batch(self, batch_id: str) -> dict[str, Any]:
        """Resume a paused batch without repeating completed items."""
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM optimize_batches WHERE id=?", (batch_id,)
            ).fetchone()
            if row is None:
                raise KeyError("Unknown optimization batch")
            if row["status"] != "paused":
                raise ValueError("Only paused batches can be resumed")
            db.execute(
                """UPDATE optimize_batch_items SET status='queued', updated=?
                WHERE batch_id=? AND status='paused'""",
                (now, batch_id),
            )
            remaining = db.execute(
                """SELECT COUNT(*) FROM optimize_batch_items
                WHERE batch_id=? AND status IN ('queued','running')""",
                (batch_id,),
            ).fetchone()[0]
            next_status: BatchStatus = "queued" if remaining > 0 else "completed"
            db.execute(
                "UPDATE optimize_batches SET status=?, updated=? WHERE id=?",
                (next_status, now, batch_id),
            )
        return self.get_batch(batch_id)

    def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        """Cancel queued/paused items in a batch; request cooperative cancel on running jobs."""
        now = self._clock()
        running_job_ids: list[str] = []
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM optimize_batches WHERE id=?", (batch_id,)
            ).fetchone()
            if row is None:
                raise KeyError("Unknown optimization batch")
            db.execute(
                """UPDATE optimize_batch_items SET status='cancelled', updated=?
                WHERE batch_id=? AND status IN ('queued','paused')""",
                (now, batch_id),
            )
            running_rows = db.execute(
                """SELECT job_id FROM optimize_batch_items
                WHERE batch_id=? AND status='running' AND job_id IS NOT NULL""",
                (batch_id,),
            ).fetchall()
            running_job_ids = [r["job_id"] for r in running_rows]
            db.execute(
                "UPDATE optimize_batches SET status='cancelled', updated=? WHERE id=?",
                (now, batch_id),
            )
        for job_id in running_job_ids:
            try:
                self.jobs.cancel(job_id)
            except KeyError:
                pass
        return self.get_batch(batch_id)

    def _serialize_batch(self, row: Any, *, include_items: bool = False) -> dict[str, Any]:
        with self.jobs._connect() as db:
            counts = {
                r["status"]: r["cnt"]
                for r in db.execute(
                    """SELECT status, COUNT(*) AS cnt FROM optimize_batch_items
                    WHERE batch_id=? GROUP BY status""",
                    (row["id"],),
                ).fetchall()
            }
            items_list: list[dict[str, Any]] | None = None
            if include_items:
                item_rows = db.execute(
                    """SELECT library_id, relative_path, job_id, priority, status, reason,
                    bytes_before, bytes_after, bytes_saved, original_kept, created, updated
                    FROM optimize_batch_items WHERE batch_id=?
                    ORDER BY priority DESC, created ASC, relative_path ASC LIMIT 500""",
                    (row["id"],),
                ).fetchall()
                items_list = [
                    {
                        "library_id": r["library_id"],
                        "relative_path": r["relative_path"],
                        "job_id": r["job_id"],
                        "priority": r["priority"],
                        "status": r["status"],
                        "reason": r["reason"],
                        "bytes_before": r["bytes_before"],
                        "bytes_after": r["bytes_after"],
                        "bytes_saved": r["bytes_saved"],
                        "original_kept": bool(r["original_kept"]),
                        "created": r["created"],
                        "updated": r["updated"],
                    }
                    for r in item_rows
                ]
        result = {
            "id": row["id"],
            "source": row["source"],
            "library_id": row["library_id"],
            "scope_type": row["scope_type"],
            "scope": json.loads(row["scope_json"]),
            "mode": row["mode"],
            "profile": json.loads(row["profile_json"]),
            "profile_hash": row["profile_hash"],
            "keep_originals": bool(row["keep_originals"]),
            "max_archives": row["max_archives"],
            "status": row["status"],
            "total_items": row["total_items"],
            "eligible_items": row["eligible_items"],
            "skipped_items": row["skipped_items"] + counts.get("skipped", 0),
            "unresolved_items": row["unresolved_items"],
            "completed_items": counts.get("completed", 0),
            "failed_items": counts.get("failed", 0),
            "review_items": counts.get("review", 0),
            "queued_items": counts.get("queued", 0),
            "paused_items": counts.get("paused", 0),
            "running_items": counts.get("running", 0),
            "unresolved": json.loads(row["unresolved_json"]) if row["unresolved_json"] else [],
            "created": row["created"],
            "updated": row["updated"],
        }
        if include_items:
            result["items"] = items_list or []
        return result

    def get_batch(self, batch_id: str, *, include_items: bool = True) -> dict[str, Any]:
        with self.jobs._connect() as db:
            row = db.execute("SELECT * FROM optimize_batches WHERE id=?", (batch_id,)).fetchone()
        if row is None:
            raise KeyError("Unknown optimization batch")
        return self._serialize_batch(row, include_items=include_items)

    def list_batches(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if not 1 <= limit <= 200:
            raise ValueError("Invalid batch limit")
        with self.jobs._connect() as db:
            rows = db.execute(
                "SELECT * FROM optimize_batches ORDER BY created DESC, id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._serialize_batch(row, include_items=False) for row in rows]

    def recover_on_startup(self) -> int:
        """Reconcile interrupted running items after restart without replaying writes."""
        now = self._clock()
        recovered = 0
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT batch_id, library_id, relative_path, job_id
                FROM optimize_batch_items WHERE status='running'"""
            ).fetchall()
            for row in rows:
                batch = db.execute(
                    "SELECT mode FROM optimize_batches WHERE id=?", (row["batch_id"],)
                ).fetchone()
                new_status = "review" if batch and batch["mode"] == "write" else "queued"
                db.execute(
                    """UPDATE optimize_batch_items
                    SET status=?, reason='interrupted', updated=?
                    WHERE batch_id=? AND library_id=? AND relative_path=?""",
                    (new_status, now, row["batch_id"], row["library_id"], row["relative_path"]),
                )
                recovered += 1
        return recovered

    def reconcile_observers(
        self, *, scan_libraries: bool = True, inventory_max_age: float = 0
    ) -> dict[str, Any]:
        """Reconcile per-library Observer mode toggles, backfill, and new arrivals.

        - Enabling ForgeOptimize alone schedules nothing.
        - Turning Observer mode off stops new scheduling and pauses queued work while
          allowing any active atomic write to finish safely.
        - On restart, resumes saved queue and reconciles arrivals without restarting backfill.
        - New arrivals enqueue at higher priority than backfill so they run while backlog drains.
        """
        cfg = self._current_settings()
        module_enabled = bool(cfg.get("modules", {}).get("forgeoptimize", False))
        libraries = self._ensure_libraries_registered(cfg)
        observers_cfg = (cfg.get("optimize") or {}).get("observers") or {}
        settle = float(cfg.get("settle_seconds", 300))
        now = self._clock()

        enqueued_backfill = 0
        enqueued_arrivals = 0
        paused_libraries: list[str] = []

        # Pause active observer batches for libraries whose observer is disabled or module is off.
        with self.jobs._connect() as db:
            active_obs_batches = db.execute(
                """SELECT id, library_id, mode, profile_hash, keep_originals
                FROM optimize_batches
                WHERE source='observer' AND status IN ('queued','running')"""
            ).fetchall()

        for batch in active_obs_batches:
            lib_id = batch["library_id"]
            obs_raw = observers_cfg.get(lib_id) if module_enabled else None
            obs = LibraryObserverSettings.model_validate(obs_raw) if obs_raw else None
            if not module_enabled or obs is None or not obs.enabled:
                self.pause_batch(batch["id"])
                if lib_id:
                    paused_libraries.append(lib_id)
                continue
            # If mode, profile, or write authorization changed, pause old observer batch safely.
            obs_hash = profile_fingerprint(obs.profile)
            if (
                batch["mode"] != obs.mode
                or batch["profile_hash"] != obs_hash
                or bool(batch["keep_originals"]) != bool(obs.keep_originals)
                or (obs.mode == "write" and not obs.write_authorized)
            ):
                self.pause_batch(batch["id"])
                if lib_id:
                    paused_libraries.append(lib_id)

        if not module_enabled:
            return {
                "enabled": False,
                "enqueued_backfill": 0,
                "enqueued_arrivals": 0,
                "paused_libraries": paused_libraries,
            }

        for lib_id, obs_raw in observers_cfg.items():
            if lib_id not in libraries:
                continue
            obs = LibraryObserverSettings.model_validate(obs_raw)
            if not obs.enabled:
                continue
            if obs.mode == "write" and not obs.write_authorized:
                continue
            if obs.mode == "write" and obs.profile.mode == "lossy" and not obs.profile.allow_lossy:
                continue

            p_hash = profile_fingerprint(obs.profile)
            if scan_libraries:
                try:
                    self.jobs.scan_library(
                        lib_id, settle=settle, return_items=False, max_age=inventory_max_age
                    )
                except (KeyError, OSError, RuntimeError, ValueError):
                    continue

            inv = self._inventory_map(lib_id, profile_hash=p_hash, mode=obs.mode)
            with self.jobs._connect() as db:
                state = db.execute(
                    "SELECT * FROM optimize_observer_state WHERE library_id=?", (lib_id,)
                ).fetchone()

            # Detect whether this is a first backfill or a profile/mode change.
            needs_backfill = (
                state is None
                or not bool(state["backfill_completed"])
                or state["last_profile_hash"] != p_hash
                or state["last_mode"] != obs.mode
            )

            # Reuse an existing matching observer batch if present (paused or active).
            batch_id: str | None = None
            with self.jobs._connect() as db:
                existing_batch = db.execute(
                    """SELECT id, status FROM optimize_batches
                    WHERE source='observer' AND library_id=?
                    AND mode=? AND profile_hash=? AND keep_originals=?
                    AND status IN ('queued','running','paused')
                    ORDER BY created DESC LIMIT 1""",
                    (lib_id, obs.mode, p_hash, 1 if obs.keep_originals else 0),
                ).fetchone()
            if existing_batch is not None:
                batch_id = existing_batch["id"]
                if existing_batch["status"] == "paused":
                    self.resume_batch(batch_id)

            priority = _PRIORITY_OBSERVER_BACKFILL if needs_backfill else _PRIORITY_OBSERVER_ARRIVAL

            existing_items = {}
            if batch_id is not None:
                with self.jobs._connect() as db:
                    existing_items = {
                        row["relative_path"]: row
                        for row in db.execute(
                            """SELECT relative_path, status, source_fingerprint
                            FROM optimize_batch_items WHERE batch_id=? AND library_id=?""",
                            (batch_id, lib_id),
                        )
                    }

            new_items: list[tuple[str, str]] = []
            for rel, item in inv.items():
                stored_fp = item["fingerprint"]
                if item["status"] not in ("ready", "verified") or not stored_fp:
                    continue
                if item["active_tag_job"]:
                    continue
                fp_json = _fingerprint_json(scheduling.Fingerprint(**json.loads(stored_fp)))
                if item["processed_fingerprint"] == fp_json:
                    continue
                already = existing_items.get(rel)
                if already is not None and (
                    already["status"] in ("queued", "running")
                    or (
                        already["status"] in ("completed", "skipped")
                        and already["source_fingerprint"] == fp_json
                    )
                ):
                    continue
                new_items.append((rel, fp_json))

            if new_items:
                if batch_id is None:
                    batch_id = uuid.uuid4().hex
                    with self.jobs._connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(
                            """INSERT INTO optimize_batches (
                                id, source, library_id, scope_type, scope_json, mode,
                                profile_json, profile_hash, keep_originals, max_archives,
                                status, total_items, eligible_items, skipped_items,
                                unresolved_items, completed_items, failed_items, review_items,
                                unresolved_json, created, updated
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                batch_id,
                                "observer",
                                lib_id,
                                "observer",
                                json.dumps({"scope_type": "observer", "library_id": lib_id}),
                                obs.mode,
                                json.dumps(obs.profile.model_dump(mode="json"), sort_keys=True),
                                p_hash,
                                1 if obs.keep_originals else 0,
                                None,
                                "queued",
                                len(new_items),
                                len(new_items),
                                0,
                                0,
                                0,
                                0,
                                0,
                                "[]",
                                now,
                                now,
                            ),
                        )
                with self.jobs._connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    for rel, fp_json in new_items:
                        db.execute(
                            """INSERT INTO optimize_batch_items (
                                batch_id, library_id, relative_path, priority, status,
                                source_fingerprint, created, updated
                            ) VALUES (?,?,?,?,?,?,?,?)
                            ON CONFLICT(batch_id, library_id, relative_path) DO UPDATE SET
                                priority=excluded.priority,
                                status='queued',
                                source_fingerprint=excluded.source_fingerprint,
                                reason=NULL,
                                updated=excluded.updated""",
                            (batch_id, lib_id, rel, priority, "queued", fp_json, now, now),
                        )
                    db.execute(
                        """UPDATE optimize_batches
                        SET status=CASE WHEN status='completed' THEN 'queued' ELSE status END,
                            total_items=(
                                SELECT COUNT(*) FROM optimize_batch_items WHERE batch_id=?
                            ),
                            eligible_items=(
                                SELECT COUNT(*) FROM optimize_batch_items WHERE batch_id=?
                            ),
                            updated=?
                        WHERE id=?""",
                        (batch_id, batch_id, now, batch_id),
                    )
                if needs_backfill:
                    enqueued_backfill += len(new_items)
                else:
                    enqueued_arrivals += len(new_items)

            with self.jobs._connect() as db:
                db.execute(
                    """INSERT INTO optimize_observer_state
                    (library_id, backfill_completed, backfill_batch_id, last_reconciled_at,
                     last_profile_hash, last_mode, updated)
                    VALUES (?,1,?,?,?,?,?)
                    ON CONFLICT(library_id) DO UPDATE SET
                        backfill_completed=1,
                        backfill_batch_id=COALESCE(
                            excluded.backfill_batch_id,
                            optimize_observer_state.backfill_batch_id
                        ),
                        last_reconciled_at=excluded.last_reconciled_at,
                        last_profile_hash=excluded.last_profile_hash,
                        last_mode=excluded.last_mode,
                        updated=excluded.updated""",
                    (lib_id, batch_id, now, p_hash, obs.mode, now),
                )

        return {
            "enabled": True,
            "enqueued_backfill": enqueued_backfill,
            "enqueued_arrivals": enqueued_arrivals,
            "paused_libraries": paused_libraries,
        }

    def _observer_still_authorized(self, batch_row: Any) -> bool:
        if batch_row["source"] != "observer":
            return True
        cfg = self._current_settings()
        if not cfg.get("modules", {}).get("forgeoptimize", False):
            return False
        obs_raw = (cfg.get("optimize") or {}).get("observers", {}).get(batch_row["library_id"])
        if not obs_raw:
            return False
        obs = LibraryObserverSettings.model_validate(obs_raw)
        if not obs.enabled:
            return False
        if obs.mode != batch_row["mode"]:
            return False
        if obs.mode == "write" and not obs.write_authorized:
            return False
        if profile_fingerprint(obs.profile) != batch_row["profile_hash"]:
            return False
        return True

    def _maybe_finalize_batch(self, batch_id: str) -> None:
        now = self._clock()
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM optimize_batches WHERE id=?", (batch_id,)
            ).fetchone()
            if row is None or row["status"] in ("paused", "cancelled"):
                return
            remaining = db.execute(
                """SELECT COUNT(*) FROM optimize_batch_items
                WHERE batch_id=? AND status IN ('queued','running','paused')""",
                (batch_id,),
            ).fetchone()[0]
            if remaining == 0:
                db.execute(
                    "UPDATE optimize_batches SET status='completed', updated=? WHERE id=?",
                    (now, batch_id),
                )

    def run_next_item(self) -> dict[str, Any] | None:
        """Execute at most one queued ForgeOptimize item through Core JobStore + JSON Flow."""
        if not self.is_enabled():
            return None

        with self.jobs._connect() as db:
            candidates = db.execute(
                """SELECT i.batch_id, i.library_id, i.relative_path, i.priority,
                    b.source, b.mode, b.profile_json, b.profile_hash, b.keep_originals,
                    b.library_id AS batch_library_id
                FROM optimize_batch_items i
                JOIN optimize_batches b ON b.id = i.batch_id
                WHERE b.status IN ('queued','running') AND i.status = 'queued'
                ORDER BY i.priority DESC, i.created ASC, i.library_id ASC, i.relative_path ASC
                LIMIT 50"""
            ).fetchall()

        if not candidates:
            return None

        for candidate in candidates:
            batch_id = candidate["batch_id"]
            lib_id = candidate["library_id"]
            rel = candidate["relative_path"]
            mode: BatchMode = candidate["mode"]
            p_hash = candidate["profile_hash"]

            if not self._observer_still_authorized(candidate):
                self.pause_batch(batch_id)
                continue

            if self._has_active_forgetag_job(lib_id, rel):
                # Defer until ForgeTag finishes any applicable work on this archive.
                continue

            try:
                root = self.jobs.library_root(lib_id)
                path = root / rel
                if not path.is_file() or path.is_symlink():
                    now = self._clock()
                    with self.jobs._connect() as db:
                        db.execute(
                            """UPDATE optimize_batch_items
                            SET status='failed', reason='missing_local_file', updated=?
                            WHERE batch_id=? AND library_id=? AND relative_path=?""",
                            (now, batch_id, lib_id, rel),
                        )
                    self._maybe_finalize_batch(batch_id)
                    return {
                        "batch_id": batch_id,
                        "library_id": lib_id,
                        "relative_path": rel,
                        "status": "failed",
                    }
                live_fp = scheduling.fingerprint(path)
                live_fp_json = _fingerprint_json(live_fp)
            except (KeyError, OSError, ValueError):
                now = self._clock()
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE optimize_batch_items
                        SET status='failed', reason='archive_unavailable', updated=?
                        WHERE batch_id=? AND library_id=? AND relative_path=?""",
                        (now, batch_id, lib_id, rel),
                    )
                self._maybe_finalize_batch(batch_id)
                return {
                    "batch_id": batch_id,
                    "library_id": lib_id,
                    "relative_path": rel,
                    "status": "failed",
                }

            if self._is_already_processed(lib_id, rel, p_hash, mode, live_fp_json):
                now = self._clock()
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE optimize_batch_items
                        SET status='skipped', reason='already_processed', updated=?
                        WHERE batch_id=? AND library_id=? AND relative_path=?""",
                        (now, batch_id, lib_id, rel),
                    )
                self._maybe_finalize_batch(batch_id)
                return {
                    "batch_id": batch_id,
                    "library_id": lib_id,
                    "relative_path": rel,
                    "status": "skipped",
                }

            profile_dict = json.loads(candidate["profile_json"])
            flow = Flow(
                schema_version=1,
                id="forgeoptimize-batch",
                version=1,
                steps=[
                    Step(
                        id="optimize",
                        plugin="optimize.images",
                        settings={
                            **profile_dict,
                            "keep_originals": bool(candidate["keep_originals"]),
                        },
                    )
                ],
            )
            self._registry.validate(flow)
            job_kind = (
                OPTIMIZE_OBSERVER_KIND
                if candidate["source"] == "observer"
                else OPTIMIZE_MANUAL_KIND
            )

            try:
                job = self.jobs.enqueue(
                    lib_id,
                    rel,
                    job_kind,
                    {"flow": flow.model_dump(mode="json"), "batch_id": batch_id},
                    mode=mode,
                    authorized=(mode == "write"),
                    max_attempts=1,
                )
            except ValueError as exc:
                # Source not settled in inventory yet; defer if settling, otherwise mark review.
                if "not settled" in str(exc).lower():
                    continue
                now = self._clock()
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE optimize_batch_items
                        SET status='review', reason='enqueue_rejected', updated=?
                        WHERE batch_id=? AND library_id=? AND relative_path=?""",
                        (now, batch_id, lib_id, rel),
                    )
                self._maybe_finalize_batch(batch_id)
                return {
                    "batch_id": batch_id,
                    "library_id": lib_id,
                    "relative_path": rel,
                    "status": "review",
                }

            now = self._clock()
            with self.jobs._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """UPDATE optimize_batches
                    SET status=CASE WHEN status='queued' THEN 'running' ELSE status END, updated=?
                    WHERE id=?""",
                    (now, batch_id),
                )
                db.execute(
                    """UPDATE optimize_batch_items
                    SET status='running', job_id=?, updated=?
                    WHERE batch_id=? AND library_id=? AND relative_path=?""",
                    (job.id, now, batch_id, lib_id, rel),
                )

            handlers = {
                OPTIMIZE_MANUAL_KIND: self._registry.run,
                OPTIMIZE_OBSERVER_KIND: self._registry.run,
            }
            with self.jobs.worker() as worker:
                done = worker.run_one(handlers, kinds=OPTIMIZE_JOB_KINDS)

            if done is None:
                # Archive lock held by another worker (e.g., ForgeTag); revert to queued.
                self.jobs.cancel(job.id)
                with self.jobs._connect() as db:
                    db.execute(
                        """UPDATE optimize_batch_items
                        SET status='queued', job_id=NULL, updated=?
                        WHERE batch_id=? AND library_id=? AND relative_path=?""",
                        (self._clock(), batch_id, lib_id, rel),
                    )
                continue

            step = _step_result(done)
            action = step.get("action")
            item_status: str
            reason = step.get("reason") or done.error
            if done.status == "completed":
                if action == "skipped":
                    item_status = "skipped"
                elif action == "failed":
                    item_status = "failed"
                else:
                    item_status = "completed"
                # Record post-operation fingerprint so unchanged archives are skipped next time.
                try:
                    post_fp_json = _fingerprint_json(scheduling.fingerprint(path))
                except OSError:
                    post_fp_json = live_fp_json
                if item_status in ("completed", "skipped"):
                    self._record_processed(
                        lib_id,
                        rel,
                        p_hash,
                        mode,
                        post_fp_json,
                        target_sha256=step.get("sha256"),
                        outcome=str(action or item_status),
                    )
            elif done.status == "review":
                item_status = "review"
            elif done.status == "cancelled":
                item_status = "cancelled"
            else:
                item_status = "failed"

            finished_at = self._clock()
            with self.jobs._connect() as db:
                db.execute(
                    """UPDATE optimize_batch_items
                    SET status=?, reason=?, bytes_before=?, bytes_after=?, bytes_saved=?,
                        original_kept=?, updated=?
                    WHERE batch_id=? AND library_id=? AND relative_path=?""",
                    (
                        item_status,
                        reason,
                        step.get("bytes_before"),
                        step.get("bytes_after"),
                        step.get("bytes_saved"),
                        1 if step.get("original_kept") else 0,
                        finished_at,
                        batch_id,
                        lib_id,
                        rel,
                    ),
                )
            self._maybe_finalize_batch(batch_id)
            return {
                "batch_id": batch_id,
                "job_id": done.id,
                "library_id": lib_id,
                "relative_path": rel,
                "status": item_status,
                "action": action,
                "reason": reason,
            }

        return None

    def status_summary(self) -> dict[str, Any]:
        """Return operational status for ForgeOptimize controls and dashboard."""
        cfg = self._current_settings()
        enabled = bool(cfg.get("modules", {}).get("forgeoptimize", False))
        opt_cfg = cfg.get("optimize") or {}
        observers_cfg = opt_cfg.get("observers") or {}
        with self.jobs._connect() as db:
            obs_states = {
                r["library_id"]: {
                    "backfill_completed": bool(r["backfill_completed"]),
                    "backfill_batch_id": r["backfill_batch_id"],
                    "last_reconciled_at": r["last_reconciled_at"],
                }
                for r in db.execute("SELECT * FROM optimize_observer_state").fetchall()
            }
            active_batches = db.execute(
                "SELECT COUNT(*) FROM optimize_batches WHERE status IN ('queued','running')"
            ).fetchone()[0]
            paused_batches = db.execute(
                "SELECT COUNT(*) FROM optimize_batches WHERE status='paused'"
            ).fetchone()[0]
            queued_items = db.execute(
                """SELECT COUNT(*) FROM optimize_batch_items i
                JOIN optimize_batches b ON b.id = i.batch_id
                WHERE b.status IN ('queued','running') AND i.status='queued'"""
            ).fetchone()[0]
            running_items = db.execute(
                "SELECT COUNT(*) FROM optimize_batch_items WHERE status='running'"
            ).fetchone()[0]

        observers: list[dict[str, Any]] = []
        for lib in cfg.get("libraries") or []:
            lib_id = lib["id"]
            raw = observers_cfg.get(lib_id)
            obs = LibraryObserverSettings.model_validate(raw) if raw else LibraryObserverSettings()
            st = obs_states.get(lib_id) or {}
            observers.append(
                {
                    "library_id": lib_id,
                    "enabled": obs.enabled,
                    "mode": obs.mode,
                    "write_authorized": obs.write_authorized,
                    "keep_originals": obs.keep_originals,
                    "profile": obs.profile.model_dump(mode="json"),
                    "backfill_completed": st.get("backfill_completed", False),
                    "backfill_batch_id": st.get("backfill_batch_id"),
                    "last_reconciled_at": st.get("last_reconciled_at"),
                }
            )

        return {
            "enabled": enabled,
            "worker_concurrency": int(opt_cfg.get("worker_concurrency", 1)),
            "default_profile": opt_cfg.get(
                "default_profile", OptimizeProfileSettings().model_dump(mode="json")
            ),
            "active_batches": active_batches,
            "paused_batches": paused_batches,
            "queued_items": queued_items,
            "running_items": running_items,
            "observers": observers,
        }
