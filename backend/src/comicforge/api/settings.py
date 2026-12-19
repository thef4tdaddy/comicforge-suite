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

    @router.post("/test/{integration}")
    def test_connection(integration: str, request: Request):
        registry = authorize(request)
        if integration not in ("kapowarr", "kavita"):
            raise HTTPException(404, "Integration unavailable")
        config = registry.snapshot()["settings"][integration]
        try:
            key = registry.credential(f"{integration}_api_key")
            if not config["url"] or not key:
                raise HTTPException(422, "Save endpoint and credential first")
            if integration == "kapowarr":
                from comicforge.integrations.kapowarr import KapowarrClient

                KapowarrClient(config["url"], key, timeout=5).list_volumes()
            else:
                from comicforge.integrations.kavita import KavitaClient

                result = KavitaClient(config["url"], key, timeout=5).check_connection()
                if result["status"] != "connected":
                    return response({"status": "unavailable"})
            return response({"status": "connected"})
        except HTTPException:
            raise
        except (ValueError, OSError, RuntimeError):
            return response({"status": "unavailable"})

    return router
