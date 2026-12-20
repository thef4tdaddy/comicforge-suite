"""Structured JSON logging with quiet routine access and progress logs."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

from comicforge.core.config import Settings

_QUIET_PROBE_RE = re.compile(
    r'"GET (?:/api/(?:health(?:/live|/ready)?|version|'
    r'ops/(?:dashboard|jobs|deliveries|retention))|/_app/version\.json)'
    r'(?:\?[^"]*)? HTTP/[^"]*" (?:2\d\d|3\d\d)\b'
)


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


class QuietProbeAccessFilter(logging.Filter):
    """Suppress repetitive successful probe and polling access log lines; keep errors."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if _QUIET_PROBE_RE.search(message):
            return False
        return True


class QuietProgressFilter(logging.Filter):
    """Keep per-batch detail available in debug without flooding normal Docker logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.INFO and getattr(record, "event", None) in {
            "reconcile_progress",
            "retention_progress",
        }:
            return logging.getLogger("comicforge").isEnabledFor(logging.DEBUG)
        return True


def configure_logging(settings: Settings) -> None:
    logger = logging.getLogger("comicforge")
    logger.setLevel(settings.log_level)
    logger.propagate = False

    if not any(getattr(handler, "_comicforge_json", False) for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        handler.addFilter(QuietProgressFilter())
        handler._comicforge_json = True
        logger.addHandler(handler)

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(flt, QuietProbeAccessFilter) for flt in access_logger.filters):
        access_logger.addFilter(QuietProbeAccessFilter())
