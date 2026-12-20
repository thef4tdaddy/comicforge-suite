"""Authenticated settings endpoints; credentials never enter response bodies."""

from __future__ import annotations

import os
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsConflict, SettingsStore, SettingsUpdate, token_matches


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
            authorization = request.headers.get("authorization", "")
            token = (
                authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
            )
            if not token_matches(registry.jobs.directory, token):
                raise HTTPException(401, "Admin authorization required")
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

    @router.post("/test/discord")
    def test_discord(request: Request):
        registry = authorize(request)
        try:
            webhook_url = registry.credential("discord_webhook")
        except (ValueError, OSError):
            return response({"status": "unavailable", "reason": "discord_delivery_failed"})
        if not webhook_url:
            raise HTTPException(422, "Save Discord webhook URL first")
        try:
            from comicforge.core.notifications.discord import DiscordNotifier

            sent = DiscordNotifier(registry.jobs.directory, webhook_url).send(
                "ComicForge test notification: Discord webhook delivery is working."
            )
            if sent:
                return response({"status": "sent"})
            return response({"status": "unavailable", "reason": "discord_delivery_failed"})
        except Exception as exc:
            if hasattr(exc, "close"):
                exc.close()
            return response({"status": "unavailable", "reason": "discord_delivery_failed"})

    @router.post("/test/{integration}")
    def test_connection(integration: str, request: Request):
        registry = authorize(request)
        if integration not in ("kapowarr", "kavita"):
            raise HTTPException(404, "Integration unavailable")
        config = registry.snapshot()["settings"][integration]
        confirmed_identity: str | None = config.get("confirmed_identity")
        detected_identity: str | None = None
        accessible_libraries: int | None = None
        try:
            key = registry.credential(f"{integration}_api_key")
            if not config["url"] or not key:
                raise HTTPException(422, "Save endpoint and credential first")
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
            return response({"status": "unavailable"})

    return router
