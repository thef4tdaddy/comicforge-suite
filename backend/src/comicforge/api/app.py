import logging
import os
from importlib.metadata import version
from pathlib import Path

from fastapi import FastAPI

from comicforge.api.settings import settings_router
from comicforge.core.config import Settings
from comicforge.core.logging import configure_logging


def create_app(settings: Settings | None = None, *, state_directory: Path | None = None) -> FastAPI:
    application_settings = settings or Settings.from_environment()
    configure_logging(application_settings)
    logging.getLogger("comicforge").info("Application initialized")
    application = FastAPI(title="ComicForge")
    state = state_directory or Path(
        os.environ.get("COMICFORGE_STATE_DIR", str(Path.home() / ".local/state/comicforge"))
    )
    external = os.environ.get("COMICFORGE_SECRETS_DIR")
    application.include_router(settings_router(state, Path(external) if external else None))

    @application.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/api/version")
    def application_version() -> dict[str, str]:
        return {"name": "ComicForge", "version": version("comicforge-suite")}

    return application


app = create_app()
