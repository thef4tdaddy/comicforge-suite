import json
import logging
from datetime import datetime, timezone

from comicforge.core.config import Settings


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            }
        )


def configure_logging(settings: Settings) -> None:
    logger = logging.getLogger("comicforge")
    logger.setLevel(settings.log_level)
    logger.propagate = False

    if not any(getattr(handler, "_comicforge_json", False) for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        handler._comicforge_json = True
        logger.addHandler(handler)
