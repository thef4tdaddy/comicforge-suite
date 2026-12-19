import logging
from importlib.metadata import version

from fastapi import FastAPI

from comicforge.core.config import Settings
from comicforge.core.logging import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    application_settings = settings or Settings.from_environment()
    configure_logging(application_settings)
    logging.getLogger("comicforge").info("Application initialized")
    application = FastAPI(title="ComicForge")

    @application.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/api/version")
    def application_version() -> dict[str, str]:
        return {"name": "ComicForge", "version": version("comicforge-suite")}

    return application


app = create_app()
