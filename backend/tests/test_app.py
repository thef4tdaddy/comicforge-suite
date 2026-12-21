import json
import logging
from importlib.metadata import version

import pytest
from fastapi.testclient import TestClient

from comicforge.api.app import app, create_app
from comicforge.core.config import Settings
from comicforge.core.logging import JsonFormatter


def test_app_starts_with_default_settings() -> None:
    application = create_app(Settings())

    with TestClient(application) as client:
        response = client.get("/api/health")

    assert application.title == "ComicForge"
    assert response.status_code == 200


def test_settings_are_loaded_and_validated_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("COMICFORGE_LOG_LEVEL", "debug")
    assert Settings.from_environment().log_level == "DEBUG"

    monkeypatch.setenv("COMICFORGE_LOG_LEVEL", "verbose")
    with pytest.raises(ValueError):
        Settings.from_environment()


def test_health_endpoint() -> None:
    with TestClient(app) as client:
        response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_version_endpoint_uses_package_metadata() -> None:
    with TestClient(app) as client:
        response = client.get("/api/version")

    assert response.status_code == 200
    assert response.json() == {
        "name": "ComicForge",
        "version": version("comicforge-suite"),
        "channel": "local",
    }


def test_version_endpoint_reports_valid_build_metadata_and_sanitizes_invalid(
    monkeypatch,
) -> None:
    sha = "a" * 40
    monkeypatch.setenv("COMICFORGE_BUILD_CHANNEL", "preview")
    monkeypatch.setenv("COMICFORGE_BUILD_REVISION", sha)
    with TestClient(create_app(Settings())) as client:
        response = client.get("/api/version")
    assert response.status_code == 200
    assert response.json() == {
        "name": "ComicForge",
        "version": version("comicforge-suite"),
        "channel": "preview",
        "revision": sha,
    }

    monkeypatch.setenv("COMICFORGE_BUILD_CHANNEL", "nightly")
    monkeypatch.setenv("COMICFORGE_BUILD_REVISION", "not-a-sha")
    with TestClient(create_app(Settings())) as client:
        fallback = client.get("/api/version")
    assert fallback.status_code == 200
    assert fallback.json() == {
        "name": "ComicForge",
        "version": version("comicforge-suite"),
        "channel": "local",
    }


def test_json_logging_omits_unapproved_record_fields() -> None:
    record = logging.LogRecord(
        "comicforge", logging.INFO, __file__, 1, "Application initialized", (), None
    )
    record.api_token = "not-for-output"

    log_entry = json.loads(JsonFormatter().format(record))

    assert set(log_entry) == {"timestamp", "level", "logger", "message"}
    assert log_entry["message"] == "Application initialized"
    assert "api_token" not in log_entry
