"""Serve the prerendered Svelte application and backend from one container."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.types import Scope

from comicforge.api.app import create_app


class PrerenderedPages(StaticFiles):
    async def get_response(self, path: str, scope: Scope):
        # API and webhook routes must retain normal 404/403, never a static HTML fallback.
        if path.split("/", 1)[0] in ("api", "hooks"):
            raise HTTPException(status_code=404)
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404 or Path(path).suffix:
                raise
            # adapter-static emits e.g. settings.html for the /settings route.
            return await super().get_response(path.rstrip("/") + ".html", scope)


def create_container_app(
    frontend: Path = Path("/app/frontend"),
    *,
    state_directory: Path | None = None,
    start_lifecycle: bool = True,
    client_factory: Callable[..., Any] | None = None,
    kavita_factory: Callable[..., Any] | None = None,
    notifier_factory: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> FastAPI:
    application = create_app(
        state_directory=state_directory,
        start_lifecycle=start_lifecycle,
        client_factory=client_factory,
        kavita_factory=kavita_factory,
        notifier_factory=notifier_factory,
        clock=clock,
    )
    application.mount("/", PrerenderedPages(directory=frontend, html=True), name="frontend")
    return application
