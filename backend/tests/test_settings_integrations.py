"""Tests for Discord test notifications (#103) and integration identity detection (#104)."""

from __future__ import annotations

import io
import json
import urllib.error
from unittest.mock import patch

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.settings import RuntimeSettings, SettingsStore, SettingsUpdate, admin_token
from comicforge.integrations.kapowarr import KapowarrAPIError, KapowarrClient
from comicforge.integrations.kavita import KavitaClient, KavitaError
from comicforge.modules.audit.retention import _account_scope


class _SequenceOpener:
    def __init__(self, *responses):
        self._responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        response = next(self._responses)
        if isinstance(response, BaseException):
            raise response
        return io.BytesIO(json.dumps({"result": response}).encode("utf-8"))


class _KavitaResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200, headers: dict | None = None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {}


def _unlock(client: TestClient, state) -> dict[str, str]:
    assert client.get("/api/settings").status_code == 401
    token = admin_token(state)
    return {"Authorization": f"Bearer {token}"}


def test_discord_test_endpoint_requires_auth_and_saved_webhook(tmp_path):
    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))

    assert client.post("/api/settings/test/discord").status_code == 401

    headers = _unlock(client, state)
    missing = client.post("/api/settings/test/discord", headers=headers)
    assert missing.status_code == 422
    assert missing.json() == {"detail": "Save Discord webhook URL first"}


def test_discord_test_endpoint_sent_and_redacted_failure(tmp_path, monkeypatch):
    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))
    headers = _unlock(client, state)
    secret_webhook = "https://discord.com/api/webhooks/123456789/super-secret-token"

    initial = client.get("/api/settings", headers=headers).json()
    saved = client.put(
        "/api/settings",
        headers=headers,
        json={
            "revision": initial["revision"],
            "settings": initial["settings"],
            "secrets": {"discord_webhook": secret_webhook},
        },
    )
    assert saved.status_code == 200

    sent_messages: list[str] = []

    def ok_send(self, content: str, *, card=None) -> bool:
        assert self._webhook_url == secret_webhook
        sent_messages.append(content)
        return True

    monkeypatch.setattr(DiscordNotifier, "send", ok_send)
    ok_res = client.post("/api/settings/test/discord", headers=headers)
    assert ok_res.status_code == 200
    assert ok_res.headers.get("cache-control") == "no-store"
    assert ok_res.json() == {"status": "sent"}
    assert len(sent_messages) == 1
    assert "test notification" in sent_messages[0].lower()
    assert secret_webhook not in ok_res.text

    def failing_send(self, content: str, *, card=None) -> bool:
        raise urllib.error.HTTPError(
            secret_webhook,
            401,
            f"Unauthorized for {secret_webhook}",
            {},
            io.BytesIO(secret_webhook.encode("utf-8")),
        )

    monkeypatch.setattr(DiscordNotifier, "send", failing_send)
    fail_res = client.post("/api/settings/test/discord", headers=headers)
    assert fail_res.status_code == 200
    assert fail_res.headers.get("cache-control") == "no-store"
    assert fail_res.json() == {"status": "unavailable", "reason": "discord_delivery_failed"}
    assert secret_webhook not in fail_res.text
    assert "super-secret-token" not in fail_res.text


def test_kapowarr_detect_identity_real_id_and_no_fabrication():
    opener = _SequenceOpener(
        {"version": "v1.2.0", "database_version": 42, "instance_id": "kap-inst-99"},
        {"version": "v1.2.0", "database_version": 42},
        {"version": "v1.2.0", "instance_id": True, "id": "bad\ncontrol"},
    )
    client = KapowarrClient("http://kapowarr:5656", "secret-key", opener=opener)

    with_id = client.detect_identity()
    assert with_id == {
        "detected_identity": "kap-inst-99",
        "version": "v1.2.0",
        "database_version": "42",
    }

    without_id = client.detect_identity()
    assert without_id == {
        "detected_identity": None,
        "version": "v1.2.0",
        "database_version": "42",
    }

    unsafe = client.detect_identity()
    assert unsafe["detected_identity"] is None

    urls = [req.full_url.partition("?")[0] for req, _ in opener.requests]
    assert urls == ["http://kapowarr:5656/api/system/about"] * 3
    assert all(req.get_method() == "GET" for req, _ in opener.requests)


def test_kavita_detect_identity_user_fallback_and_no_fabrication():
    client = KavitaClient("http://kavita:5000", "secret-key")

    with patch("urllib.request.build_opener") as build:
        build.return_value.open.return_value = _KavitaResponse(b'{"id": 7, "username": "alice"}')
        res = client.detect_identity()
    assert res == {
        "detected_identity": "alice (id:7)",
        "source": "Users/myself",
        "username": "alice",
        "user_id": "7",
    }

    with patch.object(
        client,
        "_request",
        side_effect=[
            KavitaError("not found", http_status=404),
            ({"username": "bob"}, {}),
        ],
    ):
        res_account = client.detect_identity()
    assert res_account["detected_identity"] == "bob"
    assert res_account["source"] == "Account"

    with patch.object(
        client,
        "_request",
        side_effect=[
            KavitaError("not found", http_status=404),
            KavitaError("not found", http_status=404),
            ({"installId": "srv-uuid-1", "kavitaVersion": "0.8.4"}, {}),
        ],
    ):
        res_server = client.detect_identity()
    assert res_server["detected_identity"] == "server:srv-uuid-1"
    assert res_server["source"] == "Server/server-info"

    with patch.object(
        client,
        "_request",
        side_effect=[
            ({"unexpected": "shape"}, {}),
            KavitaError("forbidden", http_status=403),
            ({"kavitaVersion": "0.8.4"}, {}),
        ],
    ):
        res_unknown = client.detect_identity()
    assert res_unknown["detected_identity"] is None


def test_settings_test_kapowarr_identity_states(tmp_path, monkeypatch):
    state = tmp_path / "state"
    client = TestClient(create_app(state_directory=state))
    headers = _unlock(client, state)

    def save_kapowarr(confirmed_identity: str | None) -> None:
        snap = client.get("/api/settings", headers=headers).json()
        snap["settings"]["kapowarr"]["url"] = "http://kapowarr.local:5656"
        snap["settings"]["kapowarr"]["confirmed_identity"] = confirmed_identity
        res = client.put(
            "/api/settings",
            headers=headers,
            json={
                "revision": snap["revision"],
                "settings": snap["settings"],
                "secrets": {"kapowarr_api_key": "kap-secret"},
            },
        )
        assert res.status_code == 200

    monkeypatch.setattr(KapowarrClient, "list_volumes", lambda self: [{"id": 1}])

    # 1. Detected but unconfirmed
    save_kapowarr(None)
    monkeypatch.setattr(
        KapowarrClient,
        "detect_identity",
        lambda self: {"detected_identity": "kap-inst-1", "version": "1.0", "database_version": "5"},
    )
    res = client.post("/api/settings/test/kapowarr", headers=headers)
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-store"
    assert res.json() == {
        "status": "connected",
        "detected_identity": "kap-inst-1",
        "confirmed_identity": None,
        "identity_status": "unconfirmed",
        "accessible_libraries": None,
    }

    # 2. Matched
    save_kapowarr("kap-inst-1")
    res = client.post("/api/settings/test/kapowarr", headers=headers)
    assert res.json() == {
        "status": "connected",
        "detected_identity": "kap-inst-1",
        "confirmed_identity": "kap-inst-1",
        "identity_status": "matched",
        "accessible_libraries": None,
    }

    # 3. Mismatch (fail closed)
    monkeypatch.setattr(
        KapowarrClient,
        "detect_identity",
        lambda self: {"detected_identity": "kap-inst-2", "version": "1.0", "database_version": "5"},
    )
    res = client.post("/api/settings/test/kapowarr", headers=headers)
    assert res.json() == {
        "status": "connected",
        "detected_identity": "kap-inst-2",
        "confirmed_identity": "kap-inst-1",
        "identity_status": "mismatch",
        "accessible_libraries": None,
    }

    # 4. Unknown (server doesn't expose ID or about endpoint fails -> never fabricated)
    def about_unavailable(self):
        raise KapowarrAPIError("Kapowarr GET /api/system/about: HTTP 404")

    monkeypatch.setattr(KapowarrClient, "detect_identity", about_unavailable)
    res = client.post("/api/settings/test/kapowarr", headers=headers)
    assert res.json() == {
        "status": "connected",
        "detected_identity": None,
        "confirmed_identity": "kap-inst-1",
        "identity_status": "unknown",
        "accessible_libraries": None,
    }


def test_settings_test_kavita_identity_states_and_account_scope_safety(tmp_path, monkeypatch):
    state = tmp_path / "state"
    library = tmp_path / "comics"
    library.mkdir()
    (library / "issue.cbz").write_bytes(b"archive")

    client = TestClient(create_app(state_directory=state))
    headers = _unlock(client, state)

    def save_kavita(confirmed_identity: str | None) -> None:
        snap = client.get("/api/settings", headers=headers).json()
        snap["settings"]["kavita"]["url"] = "http://kavita.local:5000"
        snap["settings"]["kavita"]["confirmed_identity"] = confirmed_identity
        res = client.put(
            "/api/settings",
            headers=headers,
            json={
                "revision": snap["revision"],
                "settings": snap["settings"],
                "secrets": {"kavita_api_key": "kav-secret"},
            },
        )
        assert res.status_code == 200

    monkeypatch.setattr(
        KavitaClient,
        "check_connection",
        lambda self: {"status": "connected", "accessible_libraries": 3},
    )

    # 1. Unconfirmed
    save_kavita(None)
    monkeypatch.setattr(
        KavitaClient,
        "detect_identity",
        lambda self: {
            "detected_identity": "alice (id:1)",
            "source": "Users/myself",
            "username": "alice",
            "user_id": "1",
        },
    )
    res = client.post("/api/settings/test/kavita", headers=headers)
    assert res.json() == {
        "status": "connected",
        "detected_identity": "alice (id:1)",
        "confirmed_identity": None,
        "identity_status": "unconfirmed",
        "accessible_libraries": 3,
    }

    # 2. Matched
    save_kavita("alice (id:1)")
    res = client.post("/api/settings/test/kavita", headers=headers)
    assert res.json() == {
        "status": "connected",
        "detected_identity": "alice (id:1)",
        "confirmed_identity": "alice (id:1)",
        "identity_status": "matched",
        "accessible_libraries": 3,
    }

    # 3. Mismatch when API key/account switches to bob
    monkeypatch.setattr(
        KavitaClient,
        "detect_identity",
        lambda self: {
            "detected_identity": "bob (id:2)",
            "source": "Users/myself",
            "username": "bob",
            "user_id": "2",
        },
    )
    res = client.post("/api/settings/test/kavita", headers=headers)
    assert res.json() == {
        "status": "connected",
        "detected_identity": "bob (id:2)",
        "confirmed_identity": "alice (id:1)",
        "identity_status": "mismatch",
        "accessible_libraries": 3,
    }

    # 4. Unknown -> never fabricated
    monkeypatch.setattr(
        KavitaClient,
        "detect_identity",
        lambda self: {
            "detected_identity": None,
            "source": None,
            "username": None,
            "user_id": None,
        },
    )
    res = client.post("/api/settings/test/kavita", headers=headers)
    assert res.json() == {
        "status": "connected",
        "detected_identity": None,
        "confirmed_identity": "alice (id:1)",
        "identity_status": "unknown",
        "accessible_libraries": 3,
    }

    # 5. Account scope & pinned write job safety when confirmed_identity changes
    scope_alice = _account_scope("http://kavita.local:5000", "kav-secret", "alice (id:1)")
    scope_bob = _account_scope("http://kavita.local:5000", "kav-secret", "bob (id:2)")
    assert scope_alice != scope_bob

    jobs = JobStore(state)
    jobs.register_library("comics", library)
    store = SettingsStore(jobs)
    snap = store.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={"processing_mode": "write"}
    )
    store.update(SettingsUpdate(revision=snap["revision"], settings=cfg))
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=False)

    cycle = store.cycle_snapshot({"kavita": "alice (id:1)"})
    job = store.enqueue(
        "comics",
        "issue.cbz",
        "tag",
        {},
        mode="write",
        authorized=True,
        cycle=cycle,
    )
    assert job.status == "queued"

    # Confirming the new identity moves existing queued write jobs to review.
    save_kavita("bob (id:2)")
    assert jobs.get(job.id).status == "review"
