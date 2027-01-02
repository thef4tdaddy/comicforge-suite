"""Filesystem-first inventory and durable single-host jobs (issue #7).

Core owns scheduling and persistence; module handlers own domain operations and
must use the shared archive transaction for writes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import time
import unicodedata
import uuid
import zipfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from itertools import batched
from pathlib import Path
from typing import Any, Literal

from comicforge.core import archive, scheduling

SCHEMA_VERSION = 3
MAX_JSON = 64 * 1024
ARCHIVES = {".cbz", ".cbr"}
_INVENTORY_BATCH_SIZE = 128
JobMode = Literal["preview", "write"]
JobStatus = Literal["queued", "running", "completed", "failed", "review", "cancelled"]
OutcomeStatus = Literal["completed", "review"]

SCHEMA = (
    """CREATE TABLE libraries (
        id TEXT PRIMARY KEY, root TEXT NOT NULL UNIQUE, scan_revision INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE inventory (
        library_id TEXT NOT NULL REFERENCES libraries(id), relative_path TEXT NOT NULL,
        fingerprint TEXT, first_seen REAL, status TEXT NOT NULL, digest TEXT, reason TEXT,
        PRIMARY KEY(library_id, relative_path)
    )""",
    """CREATE TABLE jobs (
        id TEXT PRIMARY KEY, library_id TEXT NOT NULL REFERENCES libraries(id),
        relative_path TEXT NOT NULL, resource TEXT NOT NULL, kind TEXT NOT NULL,
        mode TEXT NOT NULL CHECK(mode IN ('preview','write')), payload TEXT NOT NULL,
        expected TEXT NOT NULL, settings_revision INTEGER, status TEXT NOT NULL CHECK(status IN
        ('queued','running','completed','failed','review','cancelled')),
        created REAL NOT NULL, available REAL NOT NULL, updated REAL NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
        owner TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
        result TEXT, error TEXT, idempotency_key TEXT
    )""",
    """CREATE UNIQUE INDEX one_running_per_archive ON jobs(resource)
        WHERE status = 'running'""",
    "CREATE INDEX eligible_jobs ON jobs(status, available, created)",
    """CREATE UNIQUE INDEX unique_job_idempotency_key ON jobs(idempotency_key)
        WHERE idempotency_key IS NOT NULL""",
    """CREATE TABLE publication_events (
        job_id TEXT PRIMARY KEY REFERENCES jobs(id), library_id TEXT NOT NULL,
        relative_path TEXT NOT NULL, state TEXT NOT NULL
        CHECK(state IN ('intent','pending','review')),
        created REAL NOT NULL, updated REAL NOT NULL, result TEXT
    )""",
)


def _json(value: Any) -> str:
    result = json.dumps(value, allow_nan=False, separators=(",", ":"))
    if len(result.encode()) > MAX_JSON:
        raise ValueError("Job data exceeds size limit")
    return result


def _fp(value: str) -> scheduling.Fingerprint:
    return scheduling.Fingerprint(**json.loads(value))


def _relative(root: Path, value: str | Path) -> tuple[Path, str]:
    relative = Path(value)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError("Archive path must be relative to its library")
    path = root / relative
    for parent in (path, *path.parents):
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError("Symlink in archive path")
    if not path.resolve().is_relative_to(root) or path.suffix.lower() not in ARCHIVES:
        raise ValueError("Unsupported or unsafe archive path")
    return path, relative.as_posix()


@dataclass(frozen=True)
class InventoryItem:
    library_id: str
    relative_path: str
    status: str
    fingerprint: scheduling.Fingerprint | None
    digest: str | None
    reason: str | None


@dataclass(frozen=True)
class Job:
    id: str
    library_id: str
    relative_path: str
    kind: str
    mode: JobMode
    payload: dict[str, Any]
    expected: scheduling.Fingerprint
    settings_revision: int | None
    status: JobStatus
    attempts: int
    max_attempts: int
    cancel_requested: bool
    result: dict[str, Any] | None
    error: str | None
    created: float | None = None
    updated: float | None = None


@dataclass(frozen=True)
class JobOutcome:
    status: OutcomeStatus
    result: dict[str, Any]


class RetryJob(Exception):
    """Handler asserts a transient failure before any publication."""


class ReviewJob(Exception):
    """Handler needs operator review rather than another automatic attempt."""


class CancelledJob(Exception):
    """Raised at a cooperative safe point before publication."""


class JobStore:
    def __init__(self, state_directory: Path, *, clock: Callable[[], float] = time.time):
        self.directory = state_directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "core.sqlite3"
        self.archive_state = self.directory / "archive-state"
        self.clock = clock
        self._recent_scans: dict[str, tuple[float, float, bool]] = {}
        self._settings_credential_reader: Callable[[sqlite3.Connection, str], str | None] | None = (
            None
        )
        self._settings_external_secrets_configured = False
        if self.path.is_symlink():
            raise ValueError("Unsafe database path")
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 1:
                db.execute("ALTER TABLE jobs ADD COLUMN idempotency_key TEXT")
                db.execute(
                    """CREATE UNIQUE INDEX unique_job_idempotency_key ON jobs(idempotency_key)
                    WHERE idempotency_key IS NOT NULL"""
                )
                db.execute("ALTER TABLE jobs ADD COLUMN settings_revision INTEGER")
                db.execute(SCHEMA[-1])
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 2:
                db.execute("ALTER TABLE jobs ADD COLUMN settings_revision INTEGER")
                db.execute(SCHEMA[-1])
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise ValueError("Unsupported Core database schema")
            db.execute("CREATE INDEX IF NOT EXISTS job_history_order ON jobs(created DESC, id)")
        os.chmod(self.path, 0o600)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def register_library(self, library_id: str, root: Path) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", library_id):
            raise ValueError("Invalid library identifier")
        if not root.is_absolute() or root.is_symlink():
            raise ValueError("Library root must be an absolute regular directory")
        root = root.resolve(strict=True)
        if not root.is_dir() or root == Path(root.anchor):
            raise ValueError("Library root must be a dedicated directory")
        if self.directory.is_relative_to(root) or root.is_relative_to(self.directory):
            raise ValueError("Core state and library roots must be separate")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT id, root FROM libraries").fetchall()
            for row in rows:
                other = Path(row["root"])
                if row["id"] == library_id and root == other:
                    return
                if (
                    row["id"] == library_id
                    or root.is_relative_to(other)
                    or other.is_relative_to(root)
                ):
                    raise ValueError("Library identifier or root overlaps existing library")
            db.execute("INSERT INTO libraries(id,root) VALUES (?,?)", (library_id, str(root)))

    def library_root(self, library_id: str) -> Path:
        with self._connect() as db:
            row = db.execute("SELECT root FROM libraries WHERE id=?", (library_id,)).fetchone()
        if row is None:
            raise KeyError("Unknown library")
        root = Path(row["root"])
        if not root.is_dir() or root.is_symlink() or root.resolve(strict=True) != root:
            raise ValueError("Library root unavailable or changed")
        return root

    @staticmethod
    def _inventory_scan_paths(directory: Path) -> Iterator[Path]:
        """Walk one entry at a time, propagating directory traversal failures."""
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    yield from JobStore._inventory_scan_paths(Path(entry.path))
                elif (
                    not entry.name.startswith(".comicforge-")
                    and Path(entry.name).suffix.lower() in ARCHIVES
                    and not (entry.is_symlink() and entry.is_dir())
                ):
                    yield Path(entry.path)

    @staticmethod
    def _inventory_observation(
        root: Path,
        relative: str,
        previous: sqlite3.Row | None,
        *,
        settle: float,
        inspect: bool,
        now: float,
    ) -> tuple:
        current = None
        first_seen = None
        digest = None
        reason = None
        status = "review"
        try:
            path, _ = _relative(root, relative)
            current = scheduling.fingerprint(path)
            old = None
            if (
                previous is not None
                and previous["fingerprint"]
                and previous["first_seen"] is not None
                and previous["status"] != "missing"
            ):
                old = scheduling.Observation(_fp(previous["fingerprint"]), previous["first_seen"])
            decision = scheduling.observe(current, old, "inventory", now=now, settle=settle)
            first_seen = decision.observation.first_seen
            status = decision.status
            if decision.status == "ready" and inspect and path.suffix.lower() == ".cbz":
                snapshot = archive.inspect_archive(path, root)
                if scheduling.fingerprint(path) != current:
                    raise ValueError("Source changed during scan")
                digest = snapshot.source.digest
                status = "verified"
            elif (
                decision.status == "ready"
                and previous is not None
                and previous["fingerprint"] == _json(asdict(current))
                and previous["status"] in ("verified", "review")
            ):
                status, digest, reason = (
                    previous["status"],
                    previous["digest"],
                    previous["reason"],
                )
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, struct.error) as exc:
            status, reason = "review", type(exc).__name__

        return (
            relative,
            _json(asdict(current)) if current else None,
            first_seen,
            status,
            digest,
            reason,
        )

    def scan_library(
        self,
        library_id: str,
        *,
        settle: float = 300,
        inspect: bool = False,
        return_items: bool = True,
        max_age: float = 0,
        stopping: Callable[[], bool] | None = None,
    ) -> list[InventoryItem]:
        """Stage read-only observations, then publish a complete scan atomically.

        The scheduler uses return_items=False. Returning all inventory items is
        retained for callers that explicitly need the compatibility list.
        max_age lets callers reuse a recent completed scan from this store.
        """
        if not math.isfinite(settle) or settle < 0:
            raise ValueError("Invalid settling interval")

        def check_cancelled() -> None:
            if stopping is not None and stopping():
                raise RuntimeError("Inventory scan cancelled")

        check_cancelled()
        recent = self._recent_scans.get(library_id)
        if recent is not None and max_age > 0:
            completed_at, previous_settle, inspected = recent
            if (
                time.monotonic() - completed_at < max_age
                and previous_settle == settle
                and (not inspect or inspected)
            ):
                return self.inventory(library_id) if return_items else []

        now = self.clock()
        with self._connect() as db:
            db.execute("PRAGMA temp_store=FILE")
            db.execute("BEGIN")
            registered = db.execute(
                "SELECT root, scan_revision FROM libraries WHERE id=?", (library_id,)
            ).fetchone()
            if registered is None:
                raise KeyError("Unknown library")
            root = Path(registered["root"])
            revision = registered["scan_revision"]
            has_settings = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
            ).fetchone()
            saved_revision = (
                db.execute("SELECT revision FROM settings WHERE singleton=1").fetchone()
                if has_settings
                else None
            )
            db.commit()

            # A connection-local, disk-backed table avoids keeping the full walk,
            # prior inventory, or missing-path set in Python. Closing the
            # connection discards it on success, failure, or cancellation.
            db.execute("""CREATE TEMP TABLE inventory_scan_stage (
                relative_path TEXT PRIMARY KEY, fingerprint TEXT, first_seen REAL,
                status TEXT NOT NULL, digest TEXT, reason TEXT
            ) WITHOUT ROWID""")
            check_cancelled()
            with closing(self._inventory_scan_paths(root)) as paths:
                for batch in batched(paths, _INVENTORY_BATCH_SIZE):
                    check_cancelled()
                    relatives = [path.relative_to(root).as_posix() for path in batch]
                    placeholders = ",".join("?" for _ in relatives)
                    previous = {
                        row["relative_path"]: row
                        for row in db.execute(
                            "SELECT * FROM inventory WHERE library_id=? "
                            f"AND relative_path IN ({placeholders})",
                            (library_id, *relatives),
                        )
                    }
                    records = []
                    for relative in relatives:
                        check_cancelled()
                        records.append(
                            self._inventory_observation(
                                root,
                                relative,
                                previous.get(relative),
                                settle=settle,
                                inspect=inspect,
                                now=now,
                            )
                        )
                    db.executemany("INSERT INTO inventory_scan_stage VALUES (?,?,?,?,?,?)", records)
                    db.commit()

            check_cancelled()
            db.execute("BEGIN IMMEDIATE")
            check_cancelled()
            if (
                has_settings
                and saved_revision
                != db.execute("SELECT revision FROM settings WHERE singleton=1").fetchone()
            ):
                raise RuntimeError("Settings changed during inventory scan; retry")
            changed = db.execute(
                "UPDATE libraries SET scan_revision=scan_revision+1 WHERE id=? AND scan_revision=?",
                (library_id, revision),
            ).rowcount
            if changed != 1:
                raise RuntimeError("Inventory changed during scan; retry")
            db.execute(
                """INSERT INTO inventory
                SELECT ?, relative_path, fingerprint, first_seen, status, digest, reason
                FROM inventory_scan_stage WHERE 1
                ON CONFLICT(library_id,relative_path) DO UPDATE SET
                fingerprint=excluded.fingerprint, first_seen=excluded.first_seen,
                status=excluded.status,digest=excluded.digest,reason=excluded.reason
                WHERE inventory.fingerprint IS NOT excluded.fingerprint
                   OR inventory.first_seen IS NOT excluded.first_seen
                   OR inventory.status IS NOT excluded.status
                   OR inventory.digest IS NOT excluded.digest
                   OR inventory.reason IS NOT excluded.reason""",
                (library_id,),
            )
            db.execute(
                """UPDATE inventory SET status='missing', digest=NULL, reason=NULL
                WHERE library_id=? AND status<>'missing' AND NOT EXISTS (
                    SELECT 1 FROM inventory_scan_stage stage
                    WHERE stage.relative_path=inventory.relative_path
                )""",
                (library_id,),
            )
            check_cancelled()
        self._recent_scans[library_id] = (time.monotonic(), settle, inspect)
        return self.inventory(library_id) if return_items else []

    def inventory_batch(
        self, library_id: str, relative_paths: list[str] | set[str] | tuple[str, ...]
    ) -> dict[str, InventoryItem]:
        """Load only a bounded batch of inventory rows for one library from SQLite."""
        paths = list(dict.fromkeys(relative_paths))
        if not paths:
            return {}
        result: dict[str, InventoryItem] = {}
        with self._connect() as db:
            for start in range(0, len(paths), 200):
                chunk = paths[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"SELECT * FROM inventory WHERE library_id=? "
                    f"AND relative_path IN ({placeholders})",
                    [library_id, *chunk],
                ).fetchall()
                for row in rows:
                    item = InventoryItem(
                        row["library_id"],
                        row["relative_path"],
                        row["status"],
                        _fp(row["fingerprint"]) if row["fingerprint"] else None,
                        row["digest"],
                        row["reason"],
                    )
                    result[item.relative_path] = item
        return result

    def inventory(self, library_id: str) -> list[InventoryItem]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM inventory WHERE library_id=? ORDER BY relative_path", (library_id,)
            ).fetchall()
        return [
            InventoryItem(
                row["library_id"],
                row["relative_path"],
                row["status"],
                _fp(row["fingerprint"]) if row["fingerprint"] else None,
                row["digest"],
                row["reason"],
            )
            for row in rows
        ]

    def enqueue(
        self,
        library_id: str,
        relative_path: str,
        kind: str,
        payload: Mapping[str, Any],
        *,
        mode: JobMode = "preview",
        authorized: bool = False,
        settings_revision: int | None = None,
        max_attempts: int = 3,
        idempotency_key: str | None = None,
        settings_pin: Mapping[str, Any] | None = None,
    ) -> Job:
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", kind):
            raise ValueError("Invalid job kind")
        if (
            mode not in ("preview", "write")
            or (
                settings_revision is not None
                and (type(settings_revision) is not int or settings_revision < 0)
            )
            or (settings_revision is not None and mode != "write")
            or type(max_attempts) is not int
            or not 1 <= max_attempts <= 10
        ):
            raise ValueError("Invalid job mode or retry limit")
        if mode == "write" and authorized is not True:
            raise PermissionError("Write jobs require explicit authorization")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not re.fullmatch(r"[a-f0-9]{64}", idempotency_key)
        ):
            raise ValueError("Invalid job idempotency key")
        root = self.library_root(library_id)
        path, relative = _relative(root, relative_path)
        expected = scheduling.fingerprint(path)
        resource = unicodedata.normalize("NFC", str(path)).casefold()
        job_id = uuid.uuid4().hex
        now = self.clock()
        job_payload = dict(payload)
        if "__settings_pin" in job_payload:
            raise ValueError("Reserved settings pin key")
        if settings_pin is not None:
            job_payload["__settings_pin"] = dict(settings_pin)
        serialized_payload = _json(job_payload)
        expected_json = _json(asdict(expected))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if settings_revision is not None:
                settings = db.execute(
                    "SELECT revision,data FROM settings WHERE singleton=1"
                ).fetchone()
                if (
                    settings is None
                    or settings["revision"] != settings_revision
                    or json.loads(settings["data"]).get("processing_mode") != "write"
                ):
                    raise ValueError("Write settings are not saved at the requested revision")
            if settings_pin is not None:
                current = self._settings_snapshot(db)
                identities = (
                    {
                        name: current["settings"][name]["confirmed_identity"]
                        for name in ("kapowarr", "kavita")
                        if current["settings"][name]["confirmed_identity"] is not None
                    }
                    if current
                    else {}
                )
                if (
                    current is None
                    or current["revision"] != settings_pin.get("revision")
                    or current["settings"] != settings_pin.get("settings")
                    or identities != settings_pin.get("confirmed_identities")
                    or settings_pin.get("library_id") != library_id
                    or settings_pin.get("library_root") != str(root)
                ):
                    raise RuntimeError("Settings changed before job was queued")
            elif mode == "write":
                current = self._settings_snapshot(db)
                if current is not None:
                    identities = {
                        name: current["settings"][name]["confirmed_identity"]
                        for name in ("kapowarr", "kavita")
                        if current["settings"][name]["confirmed_identity"] is not None
                    }
                    job_payload["__settings_pin"] = {
                        "revision": current["revision"],
                        "settings": current["settings"],
                        "library_id": library_id,
                        "library_root": str(root),
                        "confirmed_identities": identities,
                        "integration_fingerprints": self._integration_fingerprints(
                            db, current["settings"]
                        ),
                        "requires_credential_reader": self._settings_external_secrets_configured,
                    }
                    serialized_payload = _json(job_payload)
            if idempotency_key is not None:
                existing = db.execute(
                    "SELECT * FROM jobs WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    if (
                        existing["library_id"] != library_id
                        or existing["relative_path"] != relative
                        or existing["kind"] != kind
                        or existing["mode"] != mode
                        or existing["payload"] != serialized_payload
                        or existing["expected"] != expected_json
                    ):
                        raise ValueError("Job idempotency key was reused for different work")
                    return self._job(existing)
            if mode == "write":
                current = db.execute(
                    """SELECT status,fingerprint FROM inventory
                    WHERE library_id=? AND relative_path=?""",
                    (library_id, relative),
                ).fetchone()
                if (
                    current is None
                    or current["status"] not in ("ready", "verified")
                    or _fp(current["fingerprint"]) != expected
                ):
                    raise ValueError("Write source is not settled; scan again")
            db.execute(
                """INSERT INTO jobs(id,library_id,relative_path,resource,kind,mode,payload,
                expected,settings_revision,status,created,available,updated,max_attempts,
                idempotency_key)
                VALUES (?,?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)""",
                (
                    job_id,
                    library_id,
                    relative,
                    resource,
                    kind,
                    mode,
                    serialized_payload,
                    expected_json,
                    settings_revision,
                    now,
                    now,
                    now,
                    max_attempts,
                    idempotency_key,
                ),
            )
        return self.get(job_id)

    @staticmethod
    def _settings_snapshot(db) -> dict[str, Any] | None:
        try:
            row = db.execute("SELECT revision,data FROM settings WHERE singleton=1").fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        from comicforge.core.settings import Library, RuntimeSettings

        config = RuntimeSettings.model_validate_json(row["data"])
        libraries = db.execute("SELECT id,root FROM libraries ORDER BY id").fetchall()
        configured = {library.id: library for library in config.libraries}
        config.libraries = [
            configured[item["id"]].model_copy(update={"root": item["root"]})
            if item["id"] in configured
            else Library(id=item["id"], root=item["root"])
            for item in libraries
        ]
        return {
            "revision": row["revision"],
            "settings": config.model_dump(mode="json"),
        }

    def _integration_fingerprints(
        self, db: sqlite3.Connection, settings: Mapping[str, Any]
    ) -> dict[str, str]:
        fingerprints = {}
        for name in ("kapowarr", "kavita"):
            secret_key = f"{name}_api_key"
            if self._settings_credential_reader is not None:
                cred = self._settings_credential_reader(db, secret_key)
            else:
                row = db.execute(
                    "SELECT value FROM setting_secrets WHERE name=?", (secret_key,)
                ).fetchone()
                cred = row["value"] if row else None
            cred_hash = hashlib.sha256(cred.encode("utf-8")).hexdigest() if cred else ""
            section = settings.get(name) or {}
            payload = json.dumps(
                {
                    "integration": name,
                    "url": section.get("url") or "",
                    "confirmed_identity": section.get("confirmed_identity"),
                    "cred_hash": cred_hash,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            fingerprints[name] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return fingerprints

    def settings_pin_is_current(self, job: Job) -> bool:
        if job.mode != "write" or "__settings_pin" not in job.payload:
            return True
        pin = job.payload["__settings_pin"]
        if not isinstance(pin, dict):
            return False
        with self._connect() as db:
            db.execute("BEGIN")
            current = self._settings_snapshot(db)
            root = db.execute("SELECT root FROM libraries WHERE id=?", (job.library_id,)).fetchone()
            if not current or not root:
                return False
            # Revalidate integration identity status and credential fingerprints at publish time.
            has_iv = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='integration_verifications'"
            ).fetchone()
            if has_iv is not None:
                mismatched = db.execute(
                    """SELECT integration FROM integration_verifications
                    WHERE integration IN ('kapowarr', 'kavita')
                    AND identity_status = 'mismatch' LIMIT 1"""
                ).fetchone()
                if mismatched is not None:
                    return False
            pinned_fps = pin.get("integration_fingerprints")
            if not isinstance(pinned_fps, dict) or set(pinned_fps) != {"kapowarr", "kavita"}:
                return False
            if self._settings_credential_reader is None and (
                pin.get("requires_credential_reader") or pin.get("external_integration_credentials")
            ):
                return False
            try:
                if pinned_fps != self._integration_fingerprints(db, current["settings"]):
                    return False
            except (OSError, ValueError, sqlite3.Error):
                return False
        identities = {
            name: current["settings"][name]["confirmed_identity"]
            for name in ("kapowarr", "kavita")
            if current["settings"][name]["confirmed_identity"] is not None
        }
        return bool(
            current["revision"] == pin.get("revision")
            and current["settings"] == pin.get("settings")
            and identities == pin.get("confirmed_identities")
            and root["root"] == pin.get("library_root")
            and pin.get("library_id") == job.library_id
        )

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(
            row["id"],
            row["library_id"],
            row["relative_path"],
            row["kind"],
            row["mode"],
            json.loads(row["payload"]),
            _fp(row["expected"]),
            row["settings_revision"],
            row["status"],
            row["attempts"],
            row["max_attempts"],
            bool(row["cancel_requested"]),
            json.loads(row["result"]) if row["result"] else None,
            row["error"],
            row["created"],
            row["updated"],
        )

    def get(self, job_id: str) -> Job:
        with self._connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError("Unknown job")
        return self._job(row)

    def list_jobs(
        self,
        *,
        limit: int = 100,
        library_id: str | None = None,
        status: str | None = None,
        search: str | None = None,
        offset: int = 0,
    ) -> list[Job]:
        if not 1 <= limit <= 1000 or offset < 0:
            raise ValueError("Invalid job list limit")
        conditions = []
        args = []
        for column, value in (("library_id", library_id), ("status", status)):
            if value:
                conditions.append(f"{column}=?")
                args.append(value)
        needle = search.strip().casefold() if search else ""
        with self._connect() as db:
            if needle:
                db.create_function("cf_casefold", 1, str.casefold, deterministic=True)
                conditions.append(
                    "(instr(cf_casefold(relative_path), ?) > 0 OR instr(cf_casefold(kind), ?) > 0)"
                )
                args.extend((needle, needle))
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            sql = f"SELECT * FROM jobs{where} ORDER BY created DESC,id LIMIT ? OFFSET ?"
            return [self._job(row) for row in db.execute(sql, (*args, limit, offset))]

    def query_inventory(
        self,
        *,
        library_id: str | None = None,
        status: str | None = None,
        search: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Bounded, snapshot-consistent read-only query over local library inventory."""
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Invalid pagination bounds")
        clauses: list[str] = []
        params: list[Any] = []
        if library_id:
            clauses.append("library_id=?")
            params.append(library_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if search and search.strip():
            clauses.append("LOWER(relative_path) LIKE ?")
            params.append(f"%{search.strip().casefold()}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as db:
            db.execute("BEGIN")
            total = db.execute(f"SELECT COUNT(*) FROM inventory {where}", params).fetchone()[0]
            rows = db.execute(
                f"""SELECT library_id, relative_path, status, digest, reason
                FROM inventory {where}
                ORDER BY library_id, relative_path LIMIT ? OFFSET ?""",
                [*params, limit, offset],
            ).fetchall()
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": [
                {
                    "library_id": r["library_id"],
                    "relative_path": r["relative_path"],
                    "status": r["status"],
                    "digest": r["digest"],
                    "reason": r["reason"],
                }
                for r in rows
            ],
        }

    def cancel(self, job_id: str) -> Job:
        with self._connect() as db:
            db.execute(
                """UPDATE jobs SET cancel_requested=1,
                status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,updated=?
                WHERE id=? AND status IN ('queued','running')""",
                (self.clock(), job_id),
            )
        return self.get(job_id)

    @contextmanager
    def _worker_lock(self, *, exclusive: bool) -> Iterator[None]:
        import fcntl

        fd = os.open(self.directory / "workers.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def worker(self) -> Iterator[Worker]:
        """Hold shared process ownership while executing or claiming jobs."""
        with self._worker_lock(exclusive=False):
            worker = Worker(self, uuid.uuid4().hex)
            try:
                yield worker
            finally:
                worker.active = False

    def recover_interrupted(self) -> int:
        """Run only when no worker session is active. Never replay uncertain writes."""
        with self._worker_lock(exclusive=True), self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            changed = db.execute(
                """UPDATE jobs SET status=CASE
                WHEN mode='write' THEN 'review'
                WHEN cancel_requested=1 THEN 'cancelled'
                WHEN attempts>=max_attempts THEN 'failed' ELSE 'queued' END,
                owner=NULL,available=?,updated=?,error='interrupted'
                WHERE status='running'""",
                (now, now),
            ).rowcount
            db.execute(
                """UPDATE publication_events SET state='review',updated=?
                WHERE state='intent' AND job_id IN
                (SELECT id FROM jobs WHERE status='review' AND error='interrupted')""",
                (now,),
            )
            return changed

    def publication_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return durable downstream refresh intents and their verified outcomes."""
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid publication event limit")
        with self._connect() as db:
            rows = db.execute(
                """SELECT job_id,library_id,relative_path,state,created,updated,result
                FROM publication_events ORDER BY created,job_id LIMIT ?""",
                (limit,),
            ).fetchall()
        return [
            {
                "job_id": row["job_id"],
                "library_id": row["library_id"],
                "relative_path": row["relative_path"],
                "state": row["state"],
                "created": row["created"],
                "updated": row["updated"],
                "result": json.loads(row["result"]) if row["result"] else None,
            }
            for row in rows
        ]

    def _assert_write_settings(self, revision: int) -> None:
        with self._connect() as db:
            row = db.execute("SELECT revision,data FROM settings WHERE singleton=1").fetchone()
        if (
            row is None
            or row["revision"] != revision
            or json.loads(row["data"]).get("processing_mode") != "write"
        ):
            raise ReviewJob("Saved write settings changed; review the job again")

    def _persist_publication_intent(self, job: Job) -> None:
        if job.settings_revision is not None:
            self._assert_write_settings(job.settings_revision)
        now = self.clock()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT library_id,relative_path FROM publication_events WHERE job_id=?",
                (job.id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["library_id"] != job.library_id
                    or existing["relative_path"] != job.relative_path
                ):
                    raise RuntimeError("Publication intent does not match job")
                return
            db.execute(
                """INSERT INTO publication_events
                (job_id,library_id,relative_path,state,created,updated)
                VALUES (?,?,?,'intent',?,?)""",
                (job.id, job.library_id, job.relative_path, now, now),
            )

    def _claim(self, owner: str, kinds: tuple[str, ...] | None = None) -> Job | None:
        if kinds is not None and (
            not isinstance(kinds, tuple)
            or not kinds
            or any(
                not isinstance(kind, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", kind)
                for kind in kinds
            )
        ):
            raise ValueError("Invalid job kind filter")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            kind_filter = ""
            values: tuple[Any, ...] = (now,)
            if kinds is not None:
                kind_filter = "AND candidate.kind IN (" + ",".join("?" for _ in kinds) + ")"
                values += kinds
            row = db.execute(
                f"""SELECT * FROM jobs AS candidate
                WHERE status='queued' AND available<=? AND attempts<max_attempts
                {kind_filter}
                AND NOT EXISTS(SELECT 1 FROM jobs active
                    WHERE active.resource=candidate.resource AND active.status='running')
                ORDER BY created,id LIMIT 1""",
                values,
            ).fetchone()
            if row is None:
                return None
            db.execute(
                """UPDATE jobs SET status='running',owner=?,attempts=attempts+1,updated=?
                WHERE id=?""",
                (owner, now, row["id"]),
            )
            return self._job(db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())

    def _finish(
        self,
        owner: str,
        job_id: str,
        status: JobStatus,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        delay: float = 0,
    ) -> Job:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            changed = db.execute(
                """UPDATE jobs SET status=CASE WHEN ?='queued' AND cancel_requested=1
                THEN 'cancelled' ELSE ? END,result=?,error=?,owner=NULL,
                available=?,updated=? WHERE id=? AND owner=? AND status='running'""",
                (
                    status,
                    status,
                    _json(result) if result is not None else None,
                    error,
                    now + delay,
                    now,
                    job_id,
                    owner,
                ),
            ).rowcount
            if changed != 1:
                raise RuntimeError("Job ownership lost")
            event_state = "pending" if status == "completed" else "review"
            db.execute(
                """UPDATE publication_events SET state=?,result=?,updated=?
                WHERE job_id=? AND state='intent'""",
                (event_state, _json(result) if result is not None else None, now, job_id),
            )
        return self.get(job_id)


@dataclass
class JobContext:
    store: JobStore
    job: Job
    root: Path
    path: Path
    publishing: bool = False

    @property
    def state_directory(self) -> Path:
        """Shared directory for all archive primitive locks and metadata backups."""
        return self.store.archive_state

    def safe_point(self) -> None:
        if not self.store.settings_pin_is_current(self.job):
            raise ReviewJob("Runtime settings changed while queued")
        if self.store.get(self.job.id).cancel_requested:
            raise CancelledJob

    def before_publish(self) -> None:
        """Trusted handlers call before invoking any filesystem mutation."""
        if self.job.mode != "write":
            raise PermissionError("Preview job cannot publish")
        if self.job.settings_revision is not None:
            self.store._assert_write_settings(self.job.settings_revision)
        self.safe_point()
        path, _ = _relative(self.root, self.job.relative_path)
        if (
            path.stat(follow_symlinks=False).st_nlink != 1
            or scheduling.fingerprint(path) != self.job.expected
        ):
            raise ReviewJob("Source changed")
        self.store._persist_publication_intent(self.job)
        self.publishing = True

    def inspect(self) -> archive.ArchiveSnapshot:
        return archive.inspect_archive(self.path, self.root)

    def plan_metadata(self, values: Mapping[str, str]) -> archive.MetadataPlan:
        self.safe_point()
        return archive.plan_metadata(self.path, self.root, values)

    def apply_metadata(self, plan: archive.MetadataPlan) -> archive.WriteResult:
        if plan.path != self.path:
            raise ReviewJob("Plan refers to a different archive")
        self.before_publish()
        return archive.apply_metadata(plan, self.root, self.state_directory, write=True)

    def restore_metadata(self, write_result: archive.WriteResult) -> archive.WriteResult:
        """Restore original ComicInfo.xml bytes only; does not restore original zip bytes."""
        if write_result.path != self.path:
            raise ReviewJob("Rollback refers to a different archive")
        self.before_publish()
        return archive.restore_metadata(write_result, self.root, self.state_directory, write=True)


class Worker:
    def __init__(self, store: JobStore, owner: str):
        self.store = store
        self.owner = owner
        self.active = True

    def claim(self, *, kinds: tuple[str, ...] | None = None) -> Job | None:
        if not self.active:
            raise RuntimeError("Worker session ended")
        return self.store._claim(self.owner, kinds)

    def run_one(
        self,
        handlers: Mapping[str, Callable[[JobContext], JobOutcome]],
        *,
        kinds: tuple[str, ...] | None = None,
    ) -> Job | None:
        job = self.claim(kinds=kinds)
        if job is None:
            return None
        context = None
        try:
            root = self.store.library_root(job.library_id)
            path, _ = _relative(root, job.relative_path)
            if not self.store.settings_pin_is_current(job):
                raise ReviewJob("Runtime settings changed while queued")
            if scheduling.fingerprint(path) != job.expected:
                raise ReviewJob("Source changed while queued")
            context = JobContext(self.store, job, root, path)
            context.safe_point()
            if job.settings_revision is not None:
                self.store._assert_write_settings(job.settings_revision)
            if job.kind not in handlers:
                raise ReviewJob("Unknown job kind")
            outcome = handlers[job.kind](context)
            if outcome.status not in ("completed", "review") or not isinstance(
                outcome.result, dict
            ):
                raise ValueError("Invalid handler outcome")
            if not context.publishing:
                context.safe_point()
            return self.store._finish(self.owner, job.id, outcome.status, result=outcome.result)
        except CancelledJob:
            status = "review" if context and context.publishing else "cancelled"
            return self.store._finish(self.owner, job.id, status, error="cancel_requested")
        except ReviewJob:
            return self.store._finish(self.owner, job.id, "review", error="review_required")
        except RetryJob:
            if context and context.publishing:
                return self.store._finish(self.owner, job.id, "review", error="uncertain_write")
            if self.store.get(job.id).cancel_requested:
                return self.store._finish(self.owner, job.id, "cancelled", error="cancel_requested")
            if job.attempts >= job.max_attempts:
                return self.store._finish(self.owner, job.id, "failed", error="retry_limit")
            delay = scheduling.next_delay(True, [], scheduling.PendingWork(), job.mode, failed=True)
            return self.store._finish(
                self.owner, job.id, "queued", error="retry_pending", delay=delay or 300
            )
        except Exception:
            # No exception text (may contain API credentials/private paths) enters the queue.
            status = "review" if job.mode == "write" else "failed"
            return self.store._finish(self.owner, job.id, status, error="handler_failed")
