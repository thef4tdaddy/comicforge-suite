"""Persistent runtime settings; bootstrap and job state remain separate concerns."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Mapping
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from comicforge.core.jobs import JobStore

SecretName = Literal[
    "kapowarr_api_key",
    "kavita_api_key",
    "comicvine_api_key",
    "discord_webhook",
    "webhook_token",
]
SECRET_NAMES = (
    "kapowarr_api_key",
    "kavita_api_key",
    "comicvine_api_key",
    "discord_webhook",
    "webhook_token",
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Library(StrictModel):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
    root: Annotated[str, Field(min_length=1, max_length=4096)]
    kapowarr_root: Annotated[str | None, Field(max_length=4096)] = None
    kavita_root: Annotated[str | None, Field(max_length=4096)] = None
    kapowarr_volume_ids: list[Annotated[int, Field(gt=0)]] | None = None

    @field_validator("kapowarr_root", "kavita_root")
    @classmethod
    def valid_mapping_root(cls, value: str | None) -> str | None:
        if value is None:
            return value
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("Mapped library roots must be absolute and contained")
        return str(path)

    @field_validator("kapowarr_volume_ids")
    @classmethod
    def unique_volume_ids(cls, values: list[int] | None) -> list[int] | None:
        if values is not None and len(set(values)) != len(values):
            raise ValueError("Duplicate volume filter")
        return values


class Integration(StrictModel):
    url: Annotated[str, Field(max_length=2048)] = ""
    enabled: bool = False
    confirmed_identity: Annotated[str | None, Field(max_length=256)] = None

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        if not value:
            return value
        part = urlsplit(value)
        if (
            part.scheme not in ("http", "https")
            or not part.hostname
            or part.username is not None
            or part.password is not None
            or part.query
            or part.fragment
            or any(c.isspace() for c in value)
        ):
            raise ValueError("Invalid integration endpoint")
        part.port
        return value.rstrip("/")

    @field_validator("confirmed_identity")
    @classmethod
    def safe_identity(cls, value: str | None) -> str | None:
        if value is not None and (
            not value or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValueError("Invalid confirmed identity")
        return value

    @model_validator(mode="after")
    def enabled_requires_url(self):
        if self.enabled and not self.url:
            raise ValueError("Enabled integration requires endpoint")
        return self


class ModuleEnablement(StrictModel):
    forgetag: bool = False
    forgeoptimize: bool = False
    forgeaudit: bool = False
    forgelists: bool = False
    forgesync: bool = False


class RetentionSettings(StrictModel):
    mode: Literal["off", "preview", "write"] = "off"
    minimum_age_days: Annotated[int, Field(ge=1, le=36500)] = 30
    keep_list_id: Annotated[int | None, Field(gt=0)] = None
    interval_seconds: Annotated[int, Field(ge=60, le=604800)] = 86400
    max_deletions_per_cycle: Annotated[int, Field(ge=1, le=100)] = 5


class OptimizeProfileSettings(StrictModel):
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

    @model_validator(mode="after")
    def lossy_requires_opt_in(self):
        if self.mode == "lossy" and not self.allow_lossy:
            raise ValueError("Lossy optimization requires explicit allow_lossy opt-in")
        return self


class LibraryObserverSettings(StrictModel):
    enabled: bool = False
    mode: Literal["preview", "write"] = "preview"
    write_authorized: bool = False
    keep_originals: bool = False
    profile: OptimizeProfileSettings = Field(default_factory=OptimizeProfileSettings)

    @model_validator(mode="after")
    def write_requires_authorization(self):
        if self.mode == "write" and not self.write_authorized:
            raise ValueError("Observer write mode requires explicit write_authorized confirmation")
        return self


class OptimizeSettings(StrictModel):
    observer_scan_interval_seconds: Annotated[int, Field(ge=60, le=3600)] = 300
    archive_pause_seconds: Annotated[int, Field(ge=0, le=60)] = 2
    worker_concurrency: Annotated[int, Field(ge=1, le=4)] = 1
    default_profile: OptimizeProfileSettings = Field(default_factory=OptimizeProfileSettings)
    observers: dict[str, LibraryObserverSettings] = Field(default_factory=dict)


class RuntimeSettings(StrictModel):
    libraries: Annotated[list[Library], Field(max_length=100)] = Field(default_factory=list)
    settle_seconds: Annotated[int, Field(ge=0, le=86400)] = 300
    poll_seconds: Annotated[int, Field(ge=60, le=86400)] = 300
    reconcile_seconds: Annotated[int | None, Field(ge=60, le=604800)] = 3600
    concurrency: Annotated[int, Field(ge=1, le=16)] = 1
    processing_mode: Literal["preview", "write"] = "preview"
    convert_cbr: bool = False
    remove_cbr_source: bool = False
    modules: ModuleEnablement = Field(default_factory=ModuleEnablement)
    discord_enabled: bool = False
    retention: RetentionSettings = Field(default_factory=RetentionSettings)
    optimize: OptimizeSettings = Field(default_factory=OptimizeSettings)
    kapowarr: Integration = Field(default_factory=Integration)
    kavita: Integration = Field(default_factory=Integration)

    @model_validator(mode="after")
    def unique_libraries(self):
        library_ids = {lib.id for lib in self.libraries}
        if len(library_ids) != len(self.libraries):
            raise ValueError("Duplicate library ID")
        unknown_observers = set(self.optimize.observers) - library_ids
        if unknown_observers:
            raise ValueError("Observer configuration references unknown library ID")
        for field in ("root", "kapowarr_root", "kavita_root"):
            roots = [
                Path(getattr(library, field))
                for library in self.libraries
                if getattr(library, field) is not None
            ]
            for index, root in enumerate(roots):
                if any(
                    root.is_relative_to(other) or other.is_relative_to(root)
                    for other in roots[:index]
                ):
                    raise ValueError("Mapped roots cannot overlap")
        if self.remove_cbr_source and not self.convert_cbr:
            raise ValueError("CBR source removal requires CBR conversion")
        return self


@dataclass(frozen=True)
class SettingsCycleSnapshot:
    revision: int
    settings: dict
    credentials: Mapping[str, SecretStr | None]
    confirmed_identities: Mapping[str, str]


class SettingsUpdate(StrictModel):
    revision: Annotated[int, Field(ge=0)]
    settings: RuntimeSettings
    secrets: dict[SecretName, SecretStr | None] = Field(default_factory=dict)

    @field_validator("secrets")
    @classmethod
    def safe_secret(cls, values):
        for value in values.values():
            if value is None:
                continue
            text = value.get_secret_value()
            if not text or len(text) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in text):
                raise ValueError("Invalid credential")
        return values


def processing_disabled_reasons(
    settings_dict: Mapping[str, Any], credentials: Mapping[str, str]
) -> list[str]:
    """Explain clearly why automated ForgeTag processing is currently disabled."""
    reasons: list[str] = []
    if not settings_dict.get("libraries"):
        reasons.append("No comic libraries are configured.")
    modules = settings_dict.get("modules") or {}
    if not modules.get("forgetag"):
        reasons.append("ForgeTag module is disabled.")
    kap = settings_dict.get("kapowarr") or {}
    if not kap.get("enabled"):
        reasons.append("Kapowarr integration is disabled.")
    if not kap.get("url"):
        reasons.append("Kapowarr server URL is not configured.")
    if credentials.get("kapowarr_api_key", "missing") == "missing":
        reasons.append("Kapowarr API key is not configured.")
    return reasons


class SettingsConflict(ValueError):
    """A concurrent change or unsafe library remap needs a new reviewed request."""


class SettingsStore:
    """Versioned tables within Core's existing SQLite database.

    Credentials are stored in the owner-only database (not encrypted at rest).
    Protect the state volume, WAL and backups. Optional mounted secret files
    override saved values and are not writable through the settings API.
    """

    def __init__(self, jobs: JobStore, external_secrets: Path | None = None):
        self.jobs = jobs
        self.external_secrets = external_secrets
        with jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS settings (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                schema_version INTEGER NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS setting_secrets (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS integration_verifications (
                integration TEXT PRIMARY KEY,
                verified INTEGER NOT NULL DEFAULT 0,
                detected_identity TEXT,
                identity_status TEXT,
                last_tested_at REAL NOT NULL,
                config_fingerprint TEXT,
                settings_revision INTEGER
            )""")
            iv_cols = {
                r[1] for r in db.execute("PRAGMA table_info(integration_verifications)").fetchall()
            }
            if "config_fingerprint" not in iv_cols:
                db.execute(
                    "ALTER TABLE integration_verifications ADD COLUMN config_fingerprint TEXT"
                )
            if "settings_revision" not in iv_cols:
                db.execute(
                    "ALTER TABLE integration_verifications ADD COLUMN settings_revision INTEGER"
                )
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES (1,1,0,?)",
                (RuntimeSettings().model_dump_json(),),
            )
            if db.execute("SELECT schema_version FROM settings").fetchone()[0] != 1:
                raise ValueError("Unknown settings schema")
        jobs._settings_credential_reader = self._credential_in_db
        jobs._settings_external_secrets_configured = external_secrets is not None

    def _external(self, name: str) -> Path | None:
        if name not in SECRET_NAMES:
            raise ValueError("Unknown credential")
        if not self.external_secrets:
            return None
        path = self.external_secrets / name
        if not path.is_file() or path.is_symlink():
            return None
        return path

    def credential(self, name: str) -> str | None:
        """Internal only. Never include this value in a public result."""
        path = self._external(name)
        if path:
            with path.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("External credential too large")
            return raw.decode().strip() or None
        with self.jobs._connect() as db:
            row = db.execute("SELECT value FROM setting_secrets WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def credential_source(self, name: SecretName) -> Literal["external", "configured", "missing"]:
        if self._external(name) is not None:
            return "external"
        with self.jobs._connect() as db:
            row = db.execute("SELECT 1 FROM setting_secrets WHERE name=?", (name,)).fetchone()
        return "configured" if row else "missing"

    def _credential_in_db(self, db, name: str) -> str | None:
        path = self._external(name)
        if path:
            with path.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("External credential too large")
            return raw.decode().strip() or None
        row = db.execute("SELECT value FROM setting_secrets WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _integration_secret_name(integration: str) -> SecretName:
        mapping: dict[str, SecretName] = {
            "kapowarr": "kapowarr_api_key",
            "kavita": "kavita_api_key",
            "discord": "discord_webhook",
        }
        if integration not in mapping:
            raise ValueError("Unknown integration")
        return mapping[integration]

    @staticmethod
    def _secret_to_integration(name: str) -> str | None:
        return {
            "kapowarr_api_key": "kapowarr",
            "kavita_api_key": "kavita",
            "discord_webhook": "discord",
        }.get(name)

    def integration_fingerprint(
        self,
        integration: str,
        settings_dict: Mapping[str, Any] | None = None,
        credential_value: str | None = None,
    ) -> str:
        """Compute a secret-safe SHA-256 fingerprint for an integration's active config."""
        secret_name = self._integration_secret_name(integration)
        cfg = settings_dict if settings_dict is not None else self.snapshot()["settings"]
        cred = (
            credential_value
            if credential_value is not None
            else (self.credential(secret_name) or "")
        )
        cred_hash = hashlib.sha256(cred.encode("utf-8")).hexdigest() if cred else ""
        if integration in ("kapowarr", "kavita"):
            section = cfg.get(integration) or {}
            payload = {
                "integration": integration,
                "url": section.get("url") or "",
                "confirmed_identity": section.get("confirmed_identity"),
                "cred_hash": cred_hash,
            }
        else:
            payload = {
                "integration": "discord",
                "cred_hash": cred_hash,
            }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def set_secret(self, name: SecretName, value: str) -> None:
        if name not in SECRET_NAMES:
            raise ValueError("Unknown credential")
        if self._external(name) is not None:
            raise ValueError("Externally managed credentials cannot be modified")
        if not value or len(value) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Invalid credential")
        integration = self._secret_to_integration(name)
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO setting_secrets VALUES (?,?)
                ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                (name, value),
            )
            if integration is not None:
                db.execute(
                    "DELETE FROM integration_verifications WHERE integration=?",
                    (integration,),
                )

    def generate_secret_if_absent(
        self, name: SecretName, generator: Callable[[], str]
    ) -> tuple[str, bool]:
        """Atomically generate and store a secret only if none is currently configured."""
        if name not in SECRET_NAMES:
            raise ValueError("Unknown credential")
        if self._external(name) is not None:
            raise ValueError("Externally managed credentials cannot be modified")
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM setting_secrets WHERE name=?", (name,)).fetchone()
            if row is not None and row[0]:
                return row[0], False
            value = generator()
            if not value or len(value) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise ValueError("Invalid credential")
            db.execute(
                """INSERT INTO setting_secrets VALUES (?,?)
                ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                (name, value),
            )
            return value, True

    def record_integration_verification(
        self,
        integration: str,
        *,
        verified: bool,
        detected_identity: str | None = None,
        identity_status: str | None = None,
        expected_revision: int | None = None,
        expected_fingerprint: str | None = None,
    ) -> bool:
        secret_name = self._integration_secret_name(integration)
        now = self.jobs.clock()
        effective_verified = bool(verified) and identity_status != "mismatch"
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision, data FROM settings WHERE singleton=1").fetchone()
            current_revision = int(row["revision"])
            current_cfg = RuntimeSettings.model_validate_json(row["data"]).model_dump(mode="json")
            current_cred = self._credential_in_db(db, secret_name) or ""
            current_fp = self.integration_fingerprint(integration, current_cfg, current_cred)
            if expected_revision is not None and current_revision != expected_revision:
                return False
            if expected_fingerprint is not None and current_fp != expected_fingerprint:
                return False
            db.execute(
                """INSERT INTO integration_verifications (
                    integration, verified, detected_identity, identity_status,
                    last_tested_at, config_fingerprint, settings_revision
                ) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(integration) DO UPDATE SET
                    verified=excluded.verified,
                    detected_identity=excluded.detected_identity,
                    identity_status=excluded.identity_status,
                    last_tested_at=excluded.last_tested_at,
                    config_fingerprint=excluded.config_fingerprint,
                    settings_revision=excluded.settings_revision""",
                (
                    integration,
                    1 if effective_verified else 0,
                    detected_identity,
                    identity_status,
                    now,
                    current_fp,
                    current_revision,
                ),
            )
            return True

    def integration_verifications(self) -> dict[str, dict[str, Any]]:
        with self.jobs._connect() as db:
            db.execute("BEGIN")
            settings_row = db.execute("SELECT data FROM settings WHERE singleton=1").fetchone()
            cfg = RuntimeSettings.model_validate_json(settings_row["data"]).model_dump(mode="json")
            rows = db.execute("SELECT * FROM integration_verifications").fetchall()
            result: dict[str, dict[str, Any]] = {}
            for r in rows:
                name = r["integration"]
                if name not in ("kapowarr", "kavita", "discord"):
                    continue
                stored_fp = r["config_fingerprint"]
                if stored_fp is None:
                    # Legacy row from before config_fingerprint existed: keep data intact,
                    # but never treat it as verified against current credentials.
                    result[name] = {
                        "verified": False,
                        "detected_identity": r["detected_identity"],
                        "identity_status": r["identity_status"],
                        "last_tested_at": r["last_tested_at"],
                    }
                    continue
                cred = self._credential_in_db(db, self._integration_secret_name(name)) or ""
                if stored_fp != self.integration_fingerprint(name, cfg, cred):
                    continue
                result[name] = {
                    "verified": bool(r["verified"]) and r["identity_status"] != "mismatch",
                    "detected_identity": r["detected_identity"],
                    "identity_status": r["identity_status"],
                    "last_tested_at": r["last_tested_at"],
                }
            return result

    def _snapshot(self, db) -> dict:
        row = db.execute("SELECT revision,data FROM settings").fetchone()
        config = RuntimeSettings.model_validate_json(row["data"])
        # Registered libraries are authoritative; never overwrite roots used by existing jobs.
        configured = {library.id: library for library in config.libraries}
        config.libraries = [
            configured[r["id"]].model_copy(update={"root": r["root"]})
            if r["id"] in configured
            else Library(id=r["id"], root=r["root"])
            for r in db.execute("SELECT id,root FROM libraries ORDER BY id")
        ]
        present = {r[0] for r in db.execute("SELECT name FROM setting_secrets")}
        creds = {
            n: "external" if self._external(n) else "configured" if n in present else "missing"
            for n in SECRET_NAMES
        }
        settings_dict = config.model_dump(mode="json")
        disabled_reasons = processing_disabled_reasons(settings_dict, creds)
        return {
            "schema_version": 1,
            "revision": row["revision"],
            "settings": settings_dict,
            "credentials": creds,
            "setup_complete": bool(config.libraries),
            "disabled_reasons": disabled_reasons,
        }

    def snapshot(self) -> dict:
        with self.jobs._connect() as db:
            db.execute("BEGIN")
            return self._snapshot(db)

    def cycle_snapshot(
        self, confirmed_identities: Mapping[str, str] | None = None
    ) -> SettingsCycleSnapshot:
        """Read a single settings revision and its credentials for one processing cycle."""
        identities = dict(confirmed_identities or {})
        if set(identities) - {"kapowarr", "kavita"} or any(
            not isinstance(value, str)
            or not value
            or len(value) > 256
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
            for value in identities.values()
        ):
            raise ValueError("Invalid confirmed integration identity")
        with self.jobs._connect() as db:
            db.execute("BEGIN")
            snapshot = self._snapshot(db)
            for name in ("kapowarr", "kavita"):
                identity = snapshot["settings"][name]["confirmed_identity"]
                if identity is not None:
                    identities.setdefault(name, identity)
            credentials = {}
            for name in SECRET_NAMES:
                external = self._external(name)
                if external:
                    with external.open("rb") as stream:
                        raw = stream.read(4097)
                    if len(raw) > 4096:
                        raise ValueError("External credential too large")
                    value = raw.decode().strip() or None
                else:
                    row = db.execute(
                        "SELECT value FROM setting_secrets WHERE name=?", (name,)
                    ).fetchone()
                    value = row[0] if row else None
                credentials[name] = SecretStr(value) if value is not None else None
            return SettingsCycleSnapshot(
                revision=snapshot["revision"],
                settings=snapshot["settings"],
                credentials=credentials,
                confirmed_identities=identities,
            )

    def enqueue(
        self,
        library_id: str,
        relative_path: str,
        kind: str,
        payload: Mapping[str, Any],
        *,
        mode: Literal["preview", "write"] | None = None,
        authorized: bool = False,
        confirmed_identities: Mapping[str, str] | None = None,
        max_attempts: int = 3,
        cycle: SettingsCycleSnapshot | None = None,
    ):
        """Queue a job with its nonsecret settings revision and confirmed identities pinned."""
        cycle = cycle or self.cycle_snapshot(confirmed_identities)
        configured_mode = cycle.settings["processing_mode"]
        selected_mode = mode or configured_mode
        if selected_mode not in ("preview", "write"):
            raise ValueError("Invalid processing mode")
        if selected_mode == "write" and (configured_mode != "write" or authorized is not True):
            raise PermissionError("Write jobs require configured write mode and authorization")
        library = next(
            (item for item in cycle.settings["libraries"] if item["id"] == library_id), None
        )
        if library is None:
            raise KeyError("Unknown library")
        configured_identities = {
            name: cycle.settings[name]["confirmed_identity"]
            for name in ("kapowarr", "kavita")
            if cycle.settings[name]["confirmed_identity"] is not None
        }
        if dict(cycle.confirmed_identities) != configured_identities:
            raise ValueError("Confirmed identities must be saved before queueing")
        if selected_mode == "write":
            verifications = self.integration_verifications()
            for name in ("kapowarr", "kavita"):
                if verifications.get(name, {}).get("identity_status") == "mismatch":
                    raise ValueError(
                        f"Integration identity mismatch for {name} blocks write operations"
                    )
        integration_fps: dict[str, str] = {}
        external_credentials: list[str] = []
        for name in ("kapowarr", "kavita"):
            secret_name = self._integration_secret_name(name)
            if self._external(secret_name) is not None:
                external_credentials.append(name)
            secret_val = cycle.credentials.get(secret_name)
            integration_fps[name] = self.integration_fingerprint(
                name,
                cycle.settings,
                secret_val.get_secret_value() if secret_val is not None else "",
            )
        pin = {
            "revision": cycle.revision,
            "settings": cycle.settings,
            "library_id": library_id,
            "library_root": library["root"],
            "confirmed_identities": dict(cycle.confirmed_identities),
            "integration_fingerprints": integration_fps,
            "external_integration_credentials": external_credentials,
            "requires_credential_reader": self.external_secrets is not None,
        }
        return self.jobs.enqueue(
            library_id,
            relative_path,
            kind,
            payload,
            mode=selected_mode,
            authorized=authorized,
            max_attempts=max_attempts,
            settings_pin=pin,
        )

    def translate_path(self, library_id: str, source: str, target: str, value: str) -> str:
        """Translate an absolute path between a library's configured application roots."""
        if source not in ("comicforge", "kapowarr", "kavita") or target not in (
            "comicforge",
            "kapowarr",
            "kavita",
        ):
            raise ValueError("Unknown path mapping")
        library = next(
            (item for item in self.snapshot()["settings"]["libraries"] if item["id"] == library_id),
            None,
        )
        if library is None:
            raise KeyError("Unknown library")
        roots = {
            "comicforge": library["root"],
            "kapowarr": library["kapowarr_root"],
            "kavita": library["kavita_root"],
        }
        source_root, target_root = roots[source], roots[target]
        if not source_root or not target_root:
            raise ValueError("Path mapping is not configured")
        path = Path(value)
        root = Path(source_root)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("Mapped path must be absolute and contained")
        try:
            relative = path.relative_to(root)
        except ValueError:
            raise ValueError("Path is outside the configured source root") from None
        local_path = (
            path
            if source == "comicforge"
            else Path(target_root).joinpath(relative)
            if target == "comicforge"
            else None
        )
        if local_path is not None:
            local_root = Path(library["root"]).resolve(strict=True)
            if not local_path.resolve(strict=False).is_relative_to(local_root):
                raise ValueError("Mapped path resolves outside the ComicForge root")
            current = local_root
            for part in relative.parts:
                current /= part
                if current.is_symlink():
                    raise ValueError("Mapped path contains a symlink")
        return str(Path(target_root).joinpath(relative))

    def update(self, change: SettingsUpdate) -> dict:
        config = change.settings
        # Canonicalize and validate all roots before beginning the DB transaction.
        roots: dict[str, Path] = {}
        for library in config.libraries:
            raw = Path(library.root)
            if not raw.is_absolute() or raw.is_symlink():
                raise ValueError("Library root must be an absolute directory")
            path = raw.resolve(strict=True)
            if (
                not path.is_dir()
                or path == Path(path.anchor)
                or path.is_relative_to(self.jobs.directory)
                or self.jobs.directory.is_relative_to(path)
                or any(path.is_relative_to(p) or p.is_relative_to(path) for p in roots.values())
            ):
                raise ValueError("Invalid or overlapping library roots")
            roots[library.id] = path
        for library in config.libraries:
            for mapped_root in (library.kapowarr_root, library.kavita_root):
                if mapped_root is not None and Path(mapped_root) == Path(Path(mapped_root).anchor):
                    raise ValueError("Mapped library root must be a dedicated directory")
        if any(self._external(name) for name in change.secrets):
            raise ValueError("Externally managed credentials cannot be modified")
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT revision FROM settings").fetchone()[0] != change.revision:
                raise SettingsConflict("Settings changed; reload before saving")
            existing_data = db.execute("SELECT data FROM settings WHERE singleton=1").fetchone()[0]
            if config.retention.mode != "off":
                has_audit = db.execute(
                    """SELECT 1 FROM sqlite_master
                    WHERE type='table' AND name='legacy_migration_audit'"""
                ).fetchone()
                if has_audit is not None:
                    cols = {
                        r[1]
                        for r in db.execute("PRAGMA table_info(legacy_migration_audit)").fetchall()
                    }
                    if "verification_status" in cols:
                        incomplete = db.execute(
                            """SELECT 1 FROM legacy_migration_audit
                            WHERE verification_status != 'verified'
                            AND resolved_at IS NULL LIMIT 1"""
                        ).fetchone()
                        if incomplete is not None:
                            raise ValueError(
                                "Cannot enable retention while legacy migration is incomplete"
                            )
            for row in db.execute("SELECT id,root FROM libraries"):
                if roots.get(row["id"]) != Path(row["root"]):
                    raise SettingsConflict("Existing library roots cannot be removed or remapped")
            for library_id, root in roots.items():
                db.execute(
                    "INSERT OR IGNORE INTO libraries(id,root) VALUES (?,?)",
                    (library_id, str(root)),
                )
            for name, value in change.secrets.items():
                if value is None:
                    db.execute("DELETE FROM setting_secrets WHERE name=?", (name,))
                else:
                    db.execute(
                        """INSERT INTO setting_secrets VALUES (?,?)
                        ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                        (name, value.get_secret_value()),
                    )
            data = config.model_copy(
                update={
                    "libraries": [
                        config_library.model_copy(update={"root": str(roots[config_library.id])})
                        for config_library in config.libraries
                    ]
                }
            ).model_dump_json()
            if data == existing_data and not change.secrets:
                return self._snapshot(db)
            previous_cfg = RuntimeSettings.model_validate_json(existing_data).model_dump(
                mode="json"
            )
            new_cfg = config.model_dump(mode="json")
            invalidated: set[str] = set()
            for name in ("kapowarr", "kavita"):
                old_sec = previous_cfg.get(name) or {}
                new_sec = new_cfg.get(name) or {}
                if old_sec.get("url") != new_sec.get("url") or old_sec.get(
                    "confirmed_identity"
                ) != new_sec.get("confirmed_identity"):
                    invalidated.add(name)
            for secret_name in change.secrets:
                mapped = self._secret_to_integration(secret_name)
                if mapped is not None:
                    invalidated.add(mapped)
            for name in invalidated:
                db.execute("DELETE FROM integration_verifications WHERE integration=?", (name,))
            revision = change.revision + 1
            db.execute("UPDATE settings SET revision=?,data=?", (revision, data))
            for row in db.execute(
                "SELECT id,payload FROM jobs WHERE mode='write' AND status='queued'"
            ).fetchall():
                try:
                    pin = json.loads(row["payload"]).get("__settings_pin")
                except (TypeError, ValueError):
                    pin = None
                if pin is not None and (
                    not isinstance(pin, dict) or pin.get("revision") != revision
                ):
                    db.execute(
                        """UPDATE jobs SET status='review',owner=NULL,updated=?,
                        error='settings_changed' WHERE id=? AND status='queued'""",
                        (self.jobs.clock(), row["id"]),
                    )
            for row in db.execute(
                "SELECT id,payload FROM jobs WHERE mode='write' AND status='running'"
            ).fetchall():
                try:
                    pin = json.loads(row["payload"]).get("__settings_pin")
                except (TypeError, ValueError):
                    pin = None
                if pin is not None and (
                    not isinstance(pin, dict) or pin.get("revision") != revision
                ):
                    db.execute(
                        "UPDATE jobs SET cancel_requested=1,updated=? WHERE id=?",
                        (self.jobs.clock(), row["id"]),
                    )
            return self._snapshot(db)


def admin_token(directory: Path) -> str:
    """Generate a random bootstrap bearer token, readable only by the local owner."""
    path = directory / "admin-token"
    if not path.exists():
        fd, name = tempfile.mkstemp(prefix=".admin-", dir=directory)
        temp = Path(name)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(secrets.token_urlsafe(48))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, path)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError("Unsafe admin credential permissions")
        token = stream.read(256).strip()
    if len(token) < 32:
        raise ValueError("Invalid admin credential")
    return token


def token_matches(directory: Path, presented: str) -> bool:
    return hmac.compare_digest(admin_token(directory).encode(), presented.encode())


def export_settings(store: SettingsStore) -> str:
    """Portable configuration without credentials; import uses normal validated update."""
    current = store.snapshot()
    return json.dumps(
        {"schema_version": 1, "settings": current["settings"]}, indent=2, allow_nan=False
    )
