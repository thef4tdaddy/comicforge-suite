"""Persistent runtime settings; bootstrap and job state remain separate concerns."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import stat
import tempfile
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from comicforge.core.jobs import JobStore

SecretName = Literal["kapowarr_api_key", "kavita_api_key", "comicvine_api_key", "discord_webhook"]
SECRET_NAMES = ("kapowarr_api_key", "kavita_api_key", "comicvine_api_key", "discord_webhook")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Library(StrictModel):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
    root: Annotated[str, Field(min_length=1, max_length=4096)]


class Integration(StrictModel):
    url: Annotated[str, Field(max_length=2048)] = ""
    enabled: bool = False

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

    @model_validator(mode="after")
    def enabled_requires_url(self):
        if self.enabled and not self.url:
            raise ValueError("Enabled integration requires endpoint")
        return self


class RuntimeSettings(StrictModel):
    libraries: Annotated[list[Library], Field(max_length=100)] = Field(default_factory=list)
    settle_seconds: Annotated[int, Field(ge=0, le=86400)] = 300
    poll_seconds: Annotated[int, Field(ge=60, le=86400)] = 300
    reconcile_seconds: Annotated[int, Field(ge=60, le=604800)] = 3600
    concurrency: Annotated[int, Field(ge=1, le=16)] = 1
    write_mode: bool = False
    convert_cbr: bool = False
    remove_cbr_source: bool = False
    kapowarr: Integration = Field(default_factory=Integration)
    kavita: Integration = Field(default_factory=Integration)

    @model_validator(mode="after")
    def source_removal_requires_conversion(self):
        if self.remove_cbr_source and not self.convert_cbr:
            raise ValueError("CBR source removal requires conversion to be enabled")
        return self

    @model_validator(mode="after")
    def unique_libraries(self):
        if len({lib.id for lib in self.libraries}) != len(self.libraries):
            raise ValueError("Duplicate library ID")
        return self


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
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES (1,1,0,?)",
                (RuntimeSettings().model_dump_json(),),
            )
            if db.execute("SELECT schema_version FROM settings").fetchone()[0] != 1:
                raise ValueError("Unknown settings schema")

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

    def _snapshot(self, db) -> dict:
        row = db.execute("SELECT revision,data FROM settings").fetchone()
        config = RuntimeSettings.model_validate_json(row["data"])
        # Registered libraries are authoritative; never overwrite roots used by existing jobs.
        config.libraries = [
            Library(id=r["id"], root=r["root"])
            for r in db.execute("SELECT id,root FROM libraries ORDER BY id")
        ]
        present = {r[0] for r in db.execute("SELECT name FROM setting_secrets")}
        return {
            "schema_version": 1,
            "revision": row["revision"],
            "settings": config.model_dump(mode="json"),
            "credentials": {
                n: "external" if self._external(n) else "configured" if n in present else "missing"
                for n in SECRET_NAMES
            },
            "setup_complete": bool(config.libraries),
        }

    def snapshot(self) -> dict:
        with self.jobs._connect() as db:
            db.execute("BEGIN")
            return self._snapshot(db)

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
        if any(self._external(name) for name in change.secrets):
            raise ValueError("Externally managed credentials cannot be modified")
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT revision FROM settings").fetchone()[0] != change.revision:
                raise SettingsConflict("Settings changed; reload before saving")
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
                update={"libraries": [Library(id=k, root=str(v)) for k, v in roots.items()]}
            ).model_dump_json()
            db.execute("UPDATE settings SET revision=revision+1,data=?", (data,))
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
