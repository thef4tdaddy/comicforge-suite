from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore, admin_token


def unlock(client, state):
    assert client.get("/api/settings").status_code == 401
    token = admin_token(state)
    return {"Authorization": f"Bearer {token}"}


def test_settings_persistence_auth_and_redaction(tmp_path):
    state = tmp_path / "state"
    library = tmp_path / "library"
    library.mkdir()
    api = TestClient(create_app(state_directory=state))
    headers = unlock(api, state)
    initial = api.get("/api/settings", headers=headers).json()
    assert initial["revision"] == 0 and not initial["setup_complete"]
    settings = initial["settings"]
    settings["libraries"] = [{"id": "comics", "root": str(library)}]
    settings["settle_seconds"] = 120
    settings["write_mode"] = True
    settings["convert_cbr"] = True
    settings["remove_cbr_source"] = True
    payload = {"revision": 0, "settings": settings, "secrets": {"kapowarr_api_key": "secret-test"}}
    result = api.put("/api/settings", headers=headers, json=payload)
    assert result.status_code == 200
    assert "secret-test" not in result.text
    assert result.json()["credentials"]["kapowarr_api_key"] == "configured"
    assert JobStore(state).library_root("comics") == library
    api = TestClient(create_app(state_directory=state))
    result = api.get("/api/settings", headers=headers)
    assert result.json()["settings"]["settle_seconds"] == 120
    assert result.json()["settings"]["write_mode"] is True
    assert result.json()["settings"]["remove_cbr_source"] is True
    assert "secret-test" not in api.get("/api/settings/export", headers=headers).text
    assert api.put("/api/settings", headers=headers, json=payload).status_code == 409
    assert SettingsStore(JobStore(state)).credential("kapowarr_api_key") == "secret-test"
    assert state.stat().st_mode & 0o077 == 0


def test_invalid_update_atomic_and_no_echo(tmp_path):
    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))
    headers = unlock(client, state)
    initial = client.get("/api/settings", headers=headers).json()
    config = initial["settings"]
    config["concurrency"] = 1000
    payload = {"revision": 0, "settings": config, "secrets": {"kavita_api_key": "private"}}
    result = client.put("/api/settings", headers=headers, json=payload)
    assert result.status_code == 422 and "private" not in result.text
    assert client.get("/api/settings", headers=headers).json()["revision"] == 0


def test_cbr_removal_requires_conversion_permission(tmp_path):
    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))
    headers = unlock(client, state)
    config = client.get("/api/settings", headers=headers).json()["settings"]
    config["remove_cbr_source"] = True
    result = client.put(
        "/api/settings", headers=headers, json={"revision": 0, "settings": config}
    )
    assert result.status_code == 422
    assert client.get("/api/settings", headers=headers).json()["revision"] == 0


def test_external_secret_read_only(tmp_path, monkeypatch):
    external = tmp_path / "secrets"
    external.mkdir()
    (external / "kavita_api_key").write_text("external-secret")
    monkeypatch.setenv("COMICFORGE_SECRETS_DIR", str(external))
    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))
    headers = unlock(client, state)
    current = client.get("/api/settings", headers=headers).json()
    assert current["credentials"]["kavita_api_key"] == "external"
    response = client.put(
        "/api/settings",
        headers=headers,
        json={"revision": 0, "settings": current["settings"], "secrets": {"kavita_api_key": None}},
    )
    assert response.status_code == 422
    assert (
        SettingsStore(JobStore(state), external).credential("kavita_api_key") == "external-secret"
    )


def test_existing_root_cannot_be_remapped(tmp_path):
    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))
    headers = unlock(client, state)
    library = tmp_path / "books"
    library.mkdir()
    JobStore(state).register_library("comics", library)
    current = client.get("/api/settings", headers=headers).json()
    assert current["settings"]["libraries"]
    current["settings"]["libraries"] = []
    response = client.put(
        "/api/settings", headers=headers, json={"revision": 0, "settings": current["settings"]}
    )
    assert response.status_code == 409


def test_admin_token_has_safe_permissions(tmp_path):
    path = Path(tmp_path)
    token = admin_token(path)
    assert admin_token(path) == token
    (path / "admin-token").chmod(0o644)
    with pytest.raises(ValueError):
        admin_token(path)


def test_connection_checks_explicit_and_credential_safe(tmp_path, monkeypatch):
    from comicforge.integrations.kapowarr import KapowarrClient

    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))
    headers = unlock(client, state)
    calls = []

    def check(self):
        calls.append(True)
        raise RuntimeError("private API credential or URL")

    monkeypatch.setattr(KapowarrClient, "list_volumes", check)
    config = client.get("/api/settings", headers=headers).json()["settings"]
    config["kapowarr"]["url"] = "http://example.invalid"
    saved = client.put(
        "/api/settings",
        headers=headers,
        json={"revision": 0, "settings": config, "secrets": {"kapowarr_api_key": "secret"}},
    )
    assert saved.status_code == 200 and not calls
    assert client.post("/api/settings/test/kapowarr").status_code == 401
    result = client.post("/api/settings/test/kapowarr", headers=headers)
    assert calls == [True] and result.json() == {"status": "unavailable"}
    assert "private" not in result.text
