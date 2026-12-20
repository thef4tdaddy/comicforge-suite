"""Persistent local administrator accounts, sessions, and automation credentials."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import secrets
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from comicforge.core.jobs import JobStore
from comicforge.core.settings import admin_token, token_matches

_HASHER = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
SESSION_SECONDS = 12 * 3600
REMEMBER_SECONDS = 30 * 86400
_WINDOW_SECONDS = 300
_MAX_ATTEMPTS = 10


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class RateLimited(Exception):
    pass


class AdminAuth:
    def __init__(self, jobs: JobStore) -> None:
        self.jobs = jobs
        with jobs._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS admin_account (
                id INTEGER PRIMARY KEY CHECK(id=1), username TEXT NOT NULL,
                password_hash TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS admin_sessions (
                digest TEXT PRIMARY KEY, expires REAL NOT NULL, remembered INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS admin_api_keys (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, digest TEXT NOT NULL UNIQUE,
                created REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS admin_login_limit (
                id INTEGER PRIMARY KEY CHECK(id=1), started REAL NOT NULL, attempts INTEGER NOT NULL
            )""")

        if self.account() is None:
            admin_token(jobs.directory)

    def account(self) -> str | None:
        with self.jobs._connect() as db:
            row = db.execute("SELECT username FROM admin_account WHERE id=1").fetchone()
        return row["username"] if row is not None else None

    def _reserve_attempt(self) -> None:
        now = self.jobs.clock()
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT started,attempts FROM admin_login_limit WHERE id=1").fetchone()
            if row is None or now - row["started"] >= _WINDOW_SECONDS or now < row["started"]:
                db.execute("INSERT OR REPLACE INTO admin_login_limit VALUES (1,?,1)", (now,))
            elif row["attempts"] >= _MAX_ATTEMPTS:
                raise RateLimited
            else:
                db.execute("UPDATE admin_login_limit SET attempts=attempts+1 WHERE id=1")

    def enroll(self, username: str, password: str, bootstrap: str) -> None:
        if self.account() is not None:
            raise FileExistsError
        self._reserve_attempt()
        if not token_matches(self.jobs.directory, bootstrap):
            raise PermissionError
        if secrets.compare_digest(password.encode("utf-8"), bootstrap.encode("utf-8")):
            raise ValueError("Choose a new password")
        encoded = _HASHER.hash(password)
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute(
                "INSERT OR IGNORE INTO admin_account VALUES (1,?,?)", (username, encoded)
            )
            if result.rowcount != 1:
                raise FileExistsError
            db.execute("DELETE FROM admin_login_limit")

    def _new_session(self, db, remembered: bool) -> str:
        secret = secrets.token_urlsafe(32)
        now = self.jobs.clock()
        db.execute("DELETE FROM admin_sessions WHERE expires<=?", (now,))
        db.execute(
            "INSERT INTO admin_sessions VALUES (?,?,?)",
            (
                _digest(secret),
                now + (REMEMBER_SECONDS if remembered else SESSION_SECONDS),
                remembered,
            ),
        )
        return secret

    def login(self, username: str, password: str, remembered: bool) -> str:
        self._reserve_attempt()
        with self.jobs._connect() as db:
            row = db.execute(
                "SELECT username,password_hash FROM admin_account WHERE id=1"
            ).fetchone()
        if row is None:
            raise PermissionError
        encoded = row["password_hash"]
        try:
            valid = _HASHER.verify(encoded, password)
        except (VerificationError, InvalidHashError):
            valid = False
        if not valid or username != row["username"]:
            raise PermissionError
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                db.execute("SELECT password_hash FROM admin_account WHERE id=1").fetchone()[0]
                != encoded
            ):
                raise PermissionError
            secret = self._new_session(db, remembered)
            db.execute("DELETE FROM admin_login_limit")
        return secret

    def session(self, secret: str) -> bool:
        if len(secret) != 43:
            return False
        with self.jobs._connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM admin_sessions WHERE digest=? AND expires>?",
                    (_digest(secret), self.jobs.clock()),
                ).fetchone()
                is not None
            )

    def logout(self, secret: str) -> None:
        if len(secret) == 43:
            with self.jobs._connect() as db:
                db.execute("DELETE FROM admin_sessions WHERE digest=?", (_digest(secret),))

    def change_password(self, session: str, old: str, new: str) -> tuple[str, bool]:
        self._reserve_attempt()
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT password_hash, remembered FROM admin_account JOIN admin_sessions
                ON digest=? WHERE id=1 AND expires>?""",
                (_digest(session), self.jobs.clock()),
            ).fetchone()
        if row is None:
            raise PermissionError
        try:
            valid = _HASHER.verify(row["password_hash"], old)
        except (VerificationError, InvalidHashError):
            valid = False
        if not valid:
            raise PermissionError
        encoded = _HASHER.hash(new)
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute(
                """UPDATE admin_account SET password_hash=? WHERE id=1 AND password_hash=?
                AND EXISTS (SELECT 1 FROM admin_sessions WHERE digest=? AND expires>?)""",
                (encoded, row["password_hash"], _digest(session), self.jobs.clock()),
            )
            if result.rowcount != 1:
                raise PermissionError
            db.execute("DELETE FROM admin_sessions")
            db.execute("DELETE FROM admin_login_limit")
            remembered = bool(row["remembered"])
            return self._new_session(db, remembered), remembered

    def bearer(self, secret: str) -> bool:
        if not secret or len(secret) > 256:
            return False
        with self.jobs._connect() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM admin_account WHERE id=1").fetchone() is None:
                return token_matches(self.jobs.directory, secret)
            if not secret.startswith("cf_api_") or len(secret) != 50:
                return False
            return (
                db.execute(
                    "SELECT 1 FROM admin_api_keys WHERE digest=?", (_digest(secret),)
                ).fetchone()
                is not None
            )

    def keys(self) -> list[dict]:
        with self.jobs._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT id,label,created FROM admin_api_keys ORDER BY created,id"
                )
            ]

    def create_key(self, label: str) -> str:
        secret = "cf_api_" + secrets.token_urlsafe(32)
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM admin_api_keys").fetchone()[0] >= 20:
                raise ValueError("Revoke a key before creating another one")
            db.execute(
                "INSERT INTO admin_api_keys VALUES (?,?,?,?)",
                (secrets.token_hex(12), label, _digest(secret), self.jobs.clock()),
            )
        return secret

    def revoke_key(self, key_id: str) -> None:
        with self.jobs._connect() as db:
            db.execute("DELETE FROM admin_api_keys WHERE id=?", (key_id,))

    def recover_password(self, password: str) -> None:
        if self.account() is None:
            raise LookupError("No administrator has been enrolled")
        encoded = _HASHER.hash(password)
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE admin_account SET password_hash=? WHERE id=1", (encoded,))
            db.execute("DELETE FROM admin_sessions")
            db.execute("DELETE FROM admin_login_limit")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reset the local ComicForge administrator password"
    )
    parser.add_argument("--state-dir", type=Path, default=Path("/config/core"))
    args = parser.parse_args()
    if not (args.state_dir / "core.sqlite3").is_file():
        parser.error("state directory does not contain core.sqlite3")
    password = getpass.getpass("New password: ")
    if not 12 <= len(password) <= 128 or password != getpass.getpass("Confirm password: "):
        parser.error("Passwords must match and contain 12 to 128 characters")
    auth = AdminAuth(JobStore(args.state_dir))
    try:
        auth.recover_password(password)
    except LookupError as error:
        parser.error(str(error))
    print(f"Password reset for {auth.account()}. Existing browser sessions were signed out.")


if __name__ == "__main__":
    main()
