"""Serve the prerendered Svelte application and backend from one container."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.types import Scope

from comicforge.api.app import create_app


class PrerenderedPages(StaticFiles):
    async def get_response(self, path: str, scope: Scope):
        # API routes must retain the normal 404, never receive a static HTML fallback.
        if path.split("/", 1)[0] == "api":
            raise HTTPException(status_code=404)
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404 or Path(path).suffix:
                raise
            # adapter-static emits e.g. settings.html for the /settings route.
            return await super().get_response(path.rstrip("/") + ".html", scope)


def create_container_app(frontend: Path = Path("/app/frontend")) -> FastAPI:
    application = create_app()
    application.mount("/", PrerenderedPages(directory=frontend, html=True), name="frontend")
    return application
