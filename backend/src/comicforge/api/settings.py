"""Authenticated settings endpoints; credentials never enter response bodies."""

from __future__ import annotations

import hashlib
import logging
import os
import secrets as py_secrets
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from comicforge.api.auth import authorize_admin
from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsConflict, SettingsStore, SettingsUpdate

logger = logging.getLogger("comicforge.settings")


def _mask_token(token: str) -> str:
    if len(token) <= 8:
        return "••••••••"
    return f"{token[:4]}••••{token[-4:]}"


def settings_router(
    directory: Path,
    external_secrets: Path | None = None,
    *,
    on_settings_changed: Callable[[], None] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/settings", tags=["settings"])

    @lru_cache(maxsize=1)
    def store() -> SettingsStore:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise ValueError("Unsafe state directory")
        # The database, admin credential and WAL must be private even during initialization.
        directory.chmod(0o700)
        return SettingsStore(JobStore(directory), external_secrets)

    def authorize(request: Request) -> SettingsStore:
        try:
            registry = store()
            authorize_admin(request)
            return registry
        except (OSError, ValueError):
            raise HTTPException(503, "Settings storage unavailable") from None

    def response(value: dict) -> JSONResponse:
        return JSONResponse(value, headers={"Cache-Control": "no-store"})

    @router.get("")
    def get_settings(request: Request):
        return response(authorize(request).snapshot())

    @router.put("")
    async def save_settings(request: Request):
        registry = authorize(request)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 64 * 1024:
                raise HTTPException(413, "Settings request too large")
        try:
            change = SettingsUpdate.model_validate_json(raw)
            updated = registry.update(change)
            if on_settings_changed is not None:
                on_settings_changed()
            return response(updated)
        except SettingsConflict:
            raise HTTPException(
                409, "Settings changed or a registered library cannot be remapped"
            ) from None
        except (ValidationError, ValueError, OSError):
            # Pydantic errors can embed input including credentials; never echo them.
            raise HTTPException(422, "Invalid settings; check values and library paths") from None

    @router.get("/export")
    def export(request: Request):
        snapshot = authorize(request).snapshot()
        return response({"schema_version": 1, "settings": snapshot["settings"]})

    @router.get("/webhook")
    def get_webhook_status(request: Request):
        registry = authorize(request)
        source = registry.credential_source("webhook_token")
        token = registry.credential("webhook_token")
        verified = False
        last_received_at = None
        with registry.jobs._connect() as db:
            has_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_lifecycle'"
            ).fetchone()
            if has_table is not None:
                row = db.execute(
                    """SELECT webhook_token_hash, webhook_verified_at
                    FROM runtime_lifecycle WHERE singleton=1"""
                ).fetchone()
                if row is not None and token and len(token) >= 24:
                    expected = hashlib.sha256(token.encode("utf-8")).hexdigest()
                    if row["webhook_token_hash"] == expected:
                        verified = True
                        last_received_at = row["webhook_verified_at"]
        return response(
            {
                "configured": bool(token),
                "source": source,
                "masked_token": _mask_token(token) if token else None,
                "verified": verified,
                "last_received_at": last_received_at,
                "endpoint_path_template": "/hooks/<webhook-token>",
            }
        )

    @router.post("/webhook/reveal")
    def reveal_webhook_token(request: Request):
        registry = authorize(request)
        token = registry.credential("webhook_token")
        if not token:
            raise HTTPException(404, "Webhook token is not configured")
        return response(
            {
                "token": token,
                "masked_token": _mask_token(token),
                "endpoint_path": f"/hooks/{token}",
            }
        )

    @router.post("/webhook/generate")
    def generate_webhook_token(request: Request):
        registry = authorize(request)
        if registry.credential_source("webhook_token") == "external":
            raise HTTPException(409, "Webhook token is managed externally")
        token, generated = registry.generate_secret_if_absent(
            "webhook_token", lambda: py_secrets.token_urlsafe(32)
        )
        if generated:
            logger.info("Generated new inbound webhook token")
            if on_settings_changed is not None:
                on_settings_changed()
        return response(
            {
                "generated": generated,
                "token": token,
                "masked_token": _mask_token(token),
                "endpoint_path": f"/hooks/{token}",
            }
        )

    @router.post("/webhook/rotate")
    def rotate_webhook_token(request: Request):
        registry = authorize(request)
        if registry.credential_source("webhook_token") == "external":
            raise HTTPException(409, "Webhook token is managed externally")
        token = py_secrets.token_urlsafe(32)
        registry.set_secret("webhook_token", token)
        with registry.jobs._connect() as db:
            has_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_lifecycle'"
            ).fetchone()
            if has_table is not None:
                db.execute(
                    """UPDATE runtime_lifecycle
                    SET webhook_token_hash=NULL, webhook_verified_at=NULL
                    WHERE singleton=1"""
                )
        logger.info("Rotated inbound webhook token")
        if on_settings_changed is not None:
            on_settings_changed()
        return response(
            {
                "rotated": True,
                "token": token,
                "masked_token": _mask_token(token),
                "endpoint_path": f"/hooks/{token}",
            }
        )

    @router.post("/test/discord")
    def test_discord(request: Request):
        registry = authorize(request)
        snap = registry.snapshot()
        tested_revision = snap["revision"]
        try:
            webhook_url = registry.credential("discord_webhook")
        except (ValueError, OSError):
            registry.record_integration_verification(
                "discord", verified=False, expected_revision=tested_revision
            )
            return response({"status": "unavailable", "reason": "discord_delivery_failed"})
        if not webhook_url:
            raise HTTPException(422, "Save Discord webhook URL first")
        tested_fp = registry.integration_fingerprint("discord", snap["settings"], webhook_url)
        try:
            from comicforge.core.notifications.discord import DiscordNotifier

            sent = DiscordNotifier(registry.jobs.directory, webhook_url).send(
                "ComicForge test notification: Discord webhook delivery is working."
            )
            persisted = registry.record_integration_verification(
                "discord",
                verified=bool(sent),
                expected_revision=tested_revision,
                expected_fingerprint=tested_fp,
            )
            if not persisted:
                return response({"status": "stale", "reason": "settings_changed_during_test"})
            if sent:
                logger.info("Discord test notification delivered")
                return response({"status": "sent"})
            logger.warning("Discord test notification delivery failed")
            return response({"status": "unavailable", "reason": "discord_delivery_failed"})
        except Exception as exc:
            if hasattr(exc, "close"):
                exc.close()
            registry.record_integration_verification(
                "discord",
                verified=False,
                expected_revision=tested_revision,
                expected_fingerprint=tested_fp,
            )
            logger.warning("Discord test notification failed (%s)", type(exc).__name__)
            return response({"status": "unavailable", "reason": "discord_delivery_failed"})

    @router.get("/retention/keep-lists")
    def retention_keep_lists(request: Request, list_id: int | None = Query(default=None, ge=1)):
        from comicforge.integrations.kavita import KavitaClient, KavitaError

        registry = authorize(request)
        snap = registry.snapshot()
        config = snap["settings"]["kavita"]
        try:
            key = registry.credential("kavita_api_key")
            if not config["enabled"] or not config["url"] or not key:
                raise HTTPException(422, "Save an enabled Kavita connection first")
            client = KavitaClient(config["url"], key, timeout=5)
            if list_id is not None:
                validated_list_id = int(list_id)
                if validated_list_id < 1:
                    raise HTTPException(422, "Keep list ID must be a positive integer")
                result = {"verified": client.verify_keep_list(validated_list_id)}
            else:
                result = {"lists": client.reading_lists()}
            if registry.snapshot()["revision"] != snap["revision"]:
                raise HTTPException(409, "Settings changed during the Kavita check")
            return response(result)
        except (KavitaError, OSError, ValueError):
            raise HTTPException(502, "Could not read Kavita reading lists") from None

    @router.post("/test/{integration}")
    def test_connection(integration: str, request: Request):
        registry = authorize(request)
        if integration not in ("kapowarr", "kavita"):
            raise HTTPException(404, "Integration unavailable")
        snap = registry.snapshot()
        tested_revision = snap["revision"]
        config = snap["settings"][integration]
        confirmed_identity: str | None = config.get("confirmed_identity")
        detected_identity: str | None = None
        accessible_libraries: int | None = None
        tested_fp: str | None = None
        try:
            key = registry.credential(f"{integration}_api_key")
            if not config["url"] or not key:
                raise HTTPException(422, "Save endpoint and credential first")
            tested_fp = registry.integration_fingerprint(integration, snap["settings"], key)
            if integration == "kapowarr":
                from comicforge.integrations.kapowarr import KapowarrAPIError, KapowarrClient

                client = KapowarrClient(config["url"], key, timeout=5)
                client.list_volumes()
                try:
                    identity_info = client.detect_identity()
                    if isinstance(identity_info, dict):
                        raw_id = identity_info.get("detected_identity")
                        detected_identity = raw_id if isinstance(raw_id, str) and raw_id else None
                except (KapowarrAPIError, ValueError, OSError, RuntimeError):
                    detected_identity = None
            else:
                from comicforge.integrations.kavita import KavitaClient, KavitaError

                client = KavitaClient(config["url"], key, timeout=5)
                result = client.check_connection()
                if result["status"] != "connected":
                    registry.record_integration_verification(
                        "kavita",
                        verified=False,
                        expected_revision=tested_revision,
                        expected_fingerprint=tested_fp,
                    )
                    return response({"status": "unavailable"})
                libs = result.get("accessible_libraries")
                accessible_libraries = libs if type(libs) is int else None
                try:
                    identity_info = client.detect_identity()
                    if isinstance(identity_info, dict):
                        raw_id = identity_info.get("detected_identity")
                        detected_identity = raw_id if isinstance(raw_id, str) and raw_id else None
                except (KavitaError, ValueError, OSError, RuntimeError):
                    detected_identity = None
            if detected_identity is None:
                identity_status = "unknown"
            elif confirmed_identity is None:
                identity_status = "unconfirmed"
            elif detected_identity == confirmed_identity:
                identity_status = "matched"
            else:
                identity_status = "mismatch"
            persisted = registry.record_integration_verification(
                integration,
                verified=identity_status != "mismatch",
                detected_identity=detected_identity,
                identity_status=identity_status,
                expected_revision=tested_revision,
                expected_fingerprint=tested_fp,
            )
            if not persisted:
                return response({"status": "stale", "reason": "settings_changed_during_test"})
            logger.info(
                "Integration connection verified: integration=%s identity_status=%s",
                integration,
                identity_status,
            )
            return response(
                {
                    "status": "connected",
                    "detected_identity": detected_identity,
                    "confirmed_identity": confirmed_identity,
                    "identity_status": identity_status,
                    "accessible_libraries": accessible_libraries,
                }
            )
        except HTTPException:
            raise
        except (ValueError, OSError, RuntimeError):
            registry.record_integration_verification(
                integration,
                verified=False,
                expected_revision=tested_revision,
                expected_fingerprint=tested_fp,
            )
            logger.warning("Integration connection check unavailable: integration=%s", integration)
            return response({"status": "unavailable"})

    return router
