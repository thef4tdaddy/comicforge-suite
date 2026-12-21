from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.settings import (
    RuntimeSettings,
    SettingsStore,
    SettingsUpdate,
    admin_token,
)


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
    settings["reconcile_seconds"] = None
    settings["discord_enabled"] = True
    settings["modules"]["forgetag"] = True
    settings["retention"]["minimum_age_days"] = 90
    payload = {
        "revision": 0,
        "settings": settings,
        "secrets": {
            "kapowarr_api_key": "secret-test",
            "discord_webhook": "discord-webhook-test",
            "webhook_token": "webhook-secret-test",
        },
    }
    result = api.put("/api/settings", headers=headers, json=payload)
    assert result.status_code == 200
    assert (
        "secret-test" not in result.text
        and "discord-webhook-test" not in result.text
        and "webhook-secret-test" not in result.text
    )
    assert result.json()["credentials"]["kapowarr_api_key"] == "configured"
    assert result.json()["credentials"]["discord_webhook"] == "configured"
    assert result.json()["credentials"]["webhook_token"] == "configured"
    assert JobStore(state).library_root("comics") == library
    api = TestClient(create_app(state_directory=state))
    result = api.get("/api/settings", headers=headers)
    assert result.json()["settings"]["settle_seconds"] == 120
    assert result.json()["settings"]["reconcile_seconds"] is None
    assert result.json()["settings"]["discord_enabled"]
    assert result.json()["settings"]["modules"]["forgetag"]
    assert result.json()["settings"]["retention"]["minimum_age_days"] == 90
    export_text = api.get("/api/settings/export", headers=headers).text
    assert "secret-test" not in export_text
    assert "discord-webhook-test" not in export_text
    assert "webhook-secret-test" not in export_text
    assert api.put("/api/settings", headers=headers, json=payload).status_code == 409
    assert SettingsStore(JobStore(state)).credential("kapowarr_api_key") == "secret-test"
    assert SettingsStore(JobStore(state)).credential("discord_webhook") == "discord-webhook-test"
    assert SettingsStore(JobStore(state)).credential("webhook_token") == "webhook-secret-test"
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


def test_runtime_defaults_and_destructive_settings_are_independent():
    settings = RuntimeSettings()
    assert settings.processing_mode == "preview"
    assert settings.reconcile_seconds == 3600
    assert settings.modules.model_dump() == {
        "forgetag": False,
        "forgeoptimize": False,
        "forgeaudit": False,
        "forgelists": False,
        "forgesync": False,
    }
    assert settings.retention.mode == "off"
    assert not settings.convert_cbr and not settings.remove_cbr_source
    with pytest.raises(ValueError, match="requires CBR conversion"):
        RuntimeSettings(convert_cbr=False, remove_cbr_source=True)


def test_path_translation_and_ambiguous_mappings_are_rejected(tmp_path):
    state = tmp_path / "state"
    library = tmp_path / "books"
    library.mkdir()
    jobs = JobStore(state)
    store = SettingsStore(jobs)
    initial = store.snapshot()
    settings = initial["settings"]
    settings["libraries"] = [
        {
            "id": "comics",
            "root": str(library),
            "kapowarr_root": "/kapowarr/comics",
            "kavita_root": "/kavita/comics",
            "kapowarr_volume_ids": [2, 4],
        }
    ]
    saved = store.update(
        SettingsUpdate(revision=0, settings=RuntimeSettings.model_validate(settings))
    )
    assert saved["settings"]["libraries"][0]["kapowarr_volume_ids"] == [2, 4]
    assert (
        store.translate_path("comics", "kapowarr", "kavita", "/kapowarr/comics/series/book.cbz")
        == "/kavita/comics/series/book.cbz"
    )
    with pytest.raises(ValueError, match="outside"):
        store.translate_path("comics", "kapowarr", "kavita", "/kapowarr/elsewhere/book.cbz")
    outside = tmp_path / "outside"
    outside.mkdir()
    (library / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="outside|symlink"):
        store.translate_path("comics", "comicforge", "kavita", str(library / "linked" / "book.cbz"))
    with pytest.raises(ValueError):
        RuntimeSettings.model_validate(
            {
                "libraries": [
                    {
                        "id": "one",
                        "root": str(library),
                        "kapowarr_root": "/remote/books",
                    },
                    {
                        "id": "two",
                        "root": str(tmp_path / "second"),
                        "kapowarr_root": "/remote/books/sub",
                    },
                ]
            }
        )
    with pytest.raises(ValueError):
        RuntimeSettings.model_validate(
            {"libraries": [{"id": "bad", "root": str(library), "kavita_root": "relative"}]}
        )


def test_cycle_snapshot_and_stale_write_job_go_to_review(tmp_path):
    state = tmp_path / "state"
    library = tmp_path / "books"
    library.mkdir()
    (library / "book.cbz").write_bytes(b"test archive")
    jobs = JobStore(state)
    jobs.register_library("comics", library)
    store = SettingsStore(jobs)
    initial = store.snapshot()
    config = RuntimeSettings.model_validate(initial["settings"])
    config = config.model_copy(
        update={
            "processing_mode": "write",
            "kapowarr": config.kapowarr.model_copy(update={"confirmed_identity": "account-1"}),
        }
    )
    store.update(
        SettingsUpdate(
            revision=initial["revision"],
            settings=config,
            secrets={"kapowarr_api_key": "cycle-secret"},
        )
    )
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=False)
    cycle = store.cycle_snapshot({"kapowarr": "account-1"})
    assert cycle.revision == 1
    assert cycle.credentials["kapowarr_api_key"].get_secret_value() == "cycle-secret"
    job = store.enqueue(
        "comics",
        "book.cbz",
        "tag",
        {"title": "New"},
        mode="write",
        authorized=True,
        cycle=cycle,
    )
    assert "__settings_pin" in job.payload
    assert job.payload["__settings_pin"]["confirmed_identities"] == {"kapowarr": "account-1"}
    assert "cycle-secret" not in repr(job.payload)
    config = RuntimeSettings.model_validate(store.snapshot()["settings"])
    config = config.model_copy(
        update={"kapowarr": config.kapowarr.model_copy(update={"confirmed_identity": "account-2"})}
    )
    store.update(
        SettingsUpdate(
            revision=1,
            settings=config,
            secrets={"kapowarr_api_key": "rotated-secret"},
        )
    )
    assert jobs.get(job.id).status == "review"


def test_write_mode_requires_setting_and_explicit_authorization(tmp_path):
    state = tmp_path / "state"
    library = tmp_path / "books"
    library.mkdir()
    (library / "book.cbz").write_bytes(b"test archive")
    jobs = JobStore(state)
    jobs.register_library("comics", library)
    store = SettingsStore(jobs)
    jobs.scan_library("comics", settle=0)
    with pytest.raises(PermissionError):
        store.enqueue("comics", "book.cbz", "tag", {}, mode="write", authorized=True)
    current = store.snapshot()
    config = RuntimeSettings.model_validate(current["settings"]).model_copy(
        update={"processing_mode": "write"}
    )
    store.update(SettingsUpdate(revision=current["revision"], settings=config))
    with pytest.raises(PermissionError):
        store.enqueue("comics", "book.cbz", "tag", {}, mode="write")


def test_flow_write_jobs_pin_settings_and_pause_on_change(tmp_path):
    from pydantic import BaseModel

    from comicforge.core.flows import Flow, FlowStore, Plugin, Registry, Step

    class EmptySettings(BaseModel):
        pass

    state = tmp_path / "state"
    library = tmp_path / "books"
    library.mkdir()
    (library / "book.cbz").write_bytes(b"test archive")
    jobs = JobStore(state)
    jobs.register_library("comics", library)
    store = SettingsStore(jobs)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=False)

    registry = Registry(
        {"noop_write": Plugin(EmptySettings, lambda ctx, cfg: {"ok": True}, mutates=True)}
    )
    flows = FlowStore(jobs, registry)
    flows.save(Flow(id="tag-flow", version=1, steps=[Step(id="s1", plugin="noop_write")]))
    flows.assign("comics", "tag-flow", 1)

    job = flows.enqueue("comics", "book.cbz", mode="write", authorized=True)
    assert "__settings_pin" in job.payload
    assert job.payload["__settings_pin"]["revision"] == 0

    current = store.snapshot()
    updated = RuntimeSettings.model_validate(current["settings"]).model_copy(
        update={"settle_seconds": 120}
    )
    store.update(SettingsUpdate(revision=current["revision"], settings=updated))
    assert jobs.get(job.id).status == "review"
