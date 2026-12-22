import logging
import os
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from comicforge.api.auth import admin_auth_router
from comicforge.api.operations import operations_router
from comicforge.api.optimize import optimize_router
from comicforge.api.settings import settings_router
from comicforge.core.admin_auth import AdminAuth
from comicforge.core.config import Settings
from comicforge.core.jobs import JobStore
from comicforge.core.lifecycle import DynamicImportWebhook, RuntimeLifecycle
from comicforge.core.logging import configure_logging
from comicforge.core.operations import OperationsService
from comicforge.core.settings import SettingsStore


class _LazyWebhookMount:
    """Mount /hooks without creating state directories until a request arrives."""

    def __init__(self, get_lifecycle: Callable[[], RuntimeLifecycle]) -> None:
        self._get_lifecycle = get_lifecycle

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        webhook = DynamicImportWebhook(self._get_lifecycle())
        await webhook(scope, receive, send)


def create_app(
    settings: Settings | None = None,
    *,
    state_directory: Path | None = None,
    start_lifecycle: bool = False,
    reconciler_factory: Callable[..., Any] | None = None,
    client_factory: Callable[..., Any] | None = None,
    kavita_factory: Callable[..., Any] | None = None,
    notifier_factory: Callable[..., Any] | None = None,
    retention_mappings_provider: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> FastAPI:
    application_settings = settings or Settings.from_environment()
    configure_logging(application_settings)
    try:
        release_version = version("comicforge-suite")
    except PackageNotFoundError:
        release_version = "dev"
    channel = os.environ.get("COMICFORGE_BUILD_CHANNEL", "local")
    if channel not in {"preview", "release", "local"}:
        channel = "local"
    revision = os.environ.get("COMICFORGE_BUILD_REVISION", "")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        revision = ""
    logging.getLogger("comicforge").info(
        "ComicForge %s starting (channel=%s, revision=%s)",
        release_version,
        channel,
        revision[:12] or "unavailable",
    )
    state = state_directory or Path(
        os.environ.get("COMICFORGE_STATE_DIR", str(Path.home() / ".local/state/comicforge"))
    )
    external_env = os.environ.get("COMICFORGE_SECRETS_DIR")
    external = Path(external_env) if external_env else None
    lifecycle_holder: list[RuntimeLifecycle] = []

    @lru_cache(maxsize=1)
    def get_lifecycle() -> RuntimeLifecycle:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if state.is_symlink() or state.stat().st_uid != os.getuid():
            raise ValueError("Unsafe state directory")
        state.chmod(0o700)
        jobs = JobStore(state, clock=clock) if clock is not None else JobStore(state)
        store = SettingsStore(jobs, external)
        service = RuntimeLifecycle(
            jobs,
            store,
            reconciler_factory=reconciler_factory,
            client_factory=client_factory,
            kavita_factory=kavita_factory,
            notifier_factory=notifier_factory,
            retention_mappings_provider=retention_mappings_provider,
            clock=clock,
        )
        lifecycle_holder.append(service)
        return service

    @lru_cache(maxsize=1)
    def get_ops() -> OperationsService:
        lifecycle = get_lifecycle()
        return OperationsService(
            lifecycle.jobs,
            lifecycle.settings,
            lifecycle,
            lifecycle.deliveries,
            notifier_factory=notifier_factory,
        )

    @lru_cache(maxsize=1)
    def get_admin_auth() -> AdminAuth:
        return AdminAuth(get_lifecycle().jobs)

    def _wake_on_settings_change() -> None:
        if lifecycle_holder:
            lifecycle_holder[0].wake("settings_changed")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_lifecycle:
            get_admin_auth()
            get_lifecycle().start()
        try:
            yield
        finally:
            if lifecycle_holder:
                lifecycle_holder[0].stop()

    application = FastAPI(title="ComicForge", lifespan=lifespan)
    application.state.get_lifecycle = get_lifecycle
    application.state.get_ops = get_ops
    application.state.get_admin_auth = get_admin_auth
    application.include_router(admin_auth_router())
    application.include_router(
        settings_router(state, external, on_settings_changed=_wake_on_settings_change)
    )
    application.include_router(operations_router(get_ops))
    application.include_router(optimize_router(get_lifecycle))
    application.mount("/hooks", _LazyWebhookMount(get_lifecycle), name="hooks")

    @application.get("/api/health")
    def health() -> JSONResponse:
        if lifecycle_holder:
            code, payload = lifecycle_holder[0].readiness()
            status_val = "ok" if payload["status"] == "ok" else "degraded"
            return JSONResponse(
                {"status": status_val},
                status_code=code,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            {"status": "ok"}, status_code=200, headers={"Cache-Control": "no-store"}
        )

    @application.get("/api/health/live")
    def health_live() -> JSONResponse:
        return JSONResponse(
            {"status": "ok"}, status_code=200, headers={"Cache-Control": "no-store"}
        )

    @application.get("/api/health/ready")
    def health_ready() -> JSONResponse:
        try:
            service = lifecycle_holder[0] if lifecycle_holder else get_lifecycle()
            code, payload = service.readiness()
        except Exception:
            code = 503
            payload = {
                "status": "unhealthy",
                "ready": False,
                "storage": "unavailable",
                "scheduler": "unknown",
                "cycle_status": "unknown",
            }
        return JSONResponse(payload, status_code=code, headers={"Cache-Control": "no-store"})

    @application.get("/api/version")
    def application_version() -> dict[str, str]:
        build = {"name": "ComicForge", "version": release_version, "channel": channel}
        if revision:
            build["revision"] = revision
        return build

    return application


app = create_app()
