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


def test_verification_invalidated_on_url_credential_or_identity_change_and_stale_test_discarded(
    tmp_path, monkeypatch
):
    from comicforge.core.jobs import JobStore
    from comicforge.core.settings import SettingsStore

    state = tmp_path / "state"
    app = create_app(state_directory=state)
    client = TestClient(app)
    headers = _unlock(client, state)

    def put_kapowarr(url: str, confirmed: str | None, secret: str | None = None) -> int:
        snap = client.get("/api/settings", headers=headers).json()
        snap["settings"]["kapowarr"]["url"] = url
        snap["settings"]["kapowarr"]["confirmed_identity"] = confirmed
        payload: dict = {"revision": snap["revision"], "settings": snap["settings"]}
        if secret is not None:
            payload["secrets"] = {"kapowarr_api_key": secret}
        res = client.put("/api/settings", headers=headers, json=payload)
        assert res.status_code == 200
        return res.json()["revision"]

    monkeypatch.setattr(KapowarrClient, "list_volumes", lambda self: [{"id": 1}])
    monkeypatch.setattr(
        KapowarrClient,
        "detect_identity",
        lambda self: {"detected_identity": "kap-1", "version": "1.0", "database_version": "5"},
    )

    store = SettingsStore(JobStore(state))
    put_kapowarr("http://kap-a.local:5656", "kap-1", "key-1")
    res = client.post("/api/settings/test/kapowarr", headers=headers)
    assert res.status_code == 200
    assert store.integration_verifications()["kapowarr"]["verified"] is True

    # 1. URL change invalidates verification.
    put_kapowarr("http://kap-b.local:5656", "kap-1")
    assert "kapowarr" not in store.integration_verifications()

    # Re-verify, then change credential -> invalidated.
    assert client.post("/api/settings/test/kapowarr", headers=headers).status_code == 200
    assert store.integration_verifications()["kapowarr"]["verified"] is True
    put_kapowarr("http://kap-b.local:5656", "kap-1", "key-2")
    assert "kapowarr" not in store.integration_verifications()

    # Re-verify, then change confirmed_identity -> invalidated.
    assert client.post("/api/settings/test/kapowarr", headers=headers).status_code == 200
    assert store.integration_verifications()["kapowarr"]["verified"] is True
    put_kapowarr("http://kap-b.local:5656", "kap-2")
    assert "kapowarr" not in store.integration_verifications()

    # 2. Concurrent settings change while test is in flight -> stale verification discarded.
    rev_before = put_kapowarr("http://kap-c.local:5656", "kap-1", "key-3")
    fp_before = store.integration_fingerprint("kapowarr")
    put_kapowarr("http://kap-d.local:5656", "kap-1")
    persisted = store.record_integration_verification(
        "kapowarr",
        verified=True,
        detected_identity="kap-1",
        identity_status="matched",
        expected_revision=rev_before,
        expected_fingerprint=fp_before,
    )
    assert persisted is False
    assert "kapowarr" not in store.integration_verifications()


def test_identity_mismatch_blocks_destructive_writes_and_kavita_scope_stays_account_bound(
    tmp_path, monkeypatch
):
    import pytest

    from comicforge.core.jobs import JobStore
    from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate
    from comicforge.modules.audit.retention import RetentionService, _account_scope

    state = tmp_path / "state"
    lib = tmp_path / "comics"
    lib.mkdir()
    (lib / "issue.cbz").write_bytes(b"archive")

    jobs = JobStore(state)
    store = SettingsStore(jobs)
    snap = store.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"])
    cfg.libraries = [Library(id="main", root=str(lib))]
    cfg.processing_mode = "write"
    cfg.kapowarr.enabled = True
    cfg.kapowarr.url = "http://kap.local:5656"
    cfg.kapowarr.confirmed_identity = "kap-expected"
    cfg.kavita.enabled = True
    cfg.kavita.url = "http://kav.local:5000"
    cfg.kavita.confirmed_identity = "kav-server-1"
    cfg.retention.mode = "write"
    cfg.retention.keep_list_id = 1
    store.update(
        SettingsUpdate(
            revision=snap["revision"],
            settings=cfg,
            secrets={"kapowarr_api_key": "kap-key", "kavita_api_key": "kav-user-a"},
        )
    )

    # Record a mismatch for Kapowarr: verified MUST be forced False.
    store.record_integration_verification(
        "kapowarr",
        verified=True,
        detected_identity="kap-other",
        identity_status="mismatch",
    )
    assert store.integration_verifications()["kapowarr"]["verified"] is False

    # Write job enqueue must fail closed on mismatch.
    cycle = store.cycle_snapshot(
        confirmed_identities={"kapowarr": "kap-expected", "kavita": "kav-server-1"}
    )
    with pytest.raises(ValueError, match="identity mismatch"):
        store.enqueue(
            "main",
            "issue.cbz",
            "forgetag.automatic",
            {"schema_version": 1},
            mode="write",
            authorized=True,
            cycle=cycle,
        )

    # Retention write_cycle must fail closed on mismatch.
    retention = RetentionService(jobs, store)
    report = retention.write_cycle([], authorized=True)
    assert report.status == "failed"
    assert report.error == "integration_identity_mismatch"

    # Kavita server identity alone is NOT proof of account identity:
    # distinct Kavita user API keys on the same server produce distinct account scopes.
    scope_user_a = _account_scope("http://kav.local:5000", "kav-user-a", "kav-server-1")
    scope_user_b = _account_scope("http://kav.local:5000", "kav-user-b", "kav-server-1")
    assert scope_user_a != scope_user_b


def test_atomic_webhook_generate_if_absent_preserves_existing_token(tmp_path):
    from comicforge.core.jobs import JobStore
    from comicforge.core.settings import SettingsStore

    store = SettingsStore(JobStore(tmp_path / "state"))
    tok1, created1 = store.generate_secret_if_absent("webhook_token", lambda: "a" * 32)
    tok2, created2 = store.generate_secret_if_absent("webhook_token", lambda: "b" * 32)
    assert created1 is True
    assert created2 is False
    assert tok1 == "a" * 32
    assert tok2 == tok1


def test_write_boundary_blocks_queued_job_after_mismatch_and_legacy_null_fingerprint_unverified(
    tmp_path,
):
    import sqlite3
    import zipfile

    from comicforge.core.jobs import JobOutcome, JobStore
    from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate

    state = tmp_path / "state"
    lib = tmp_path / "comics"
    lib.mkdir()
    cbz = lib / "issue.cbz"
    with zipfile.ZipFile(cbz, "w") as zf:
        zf.writestr("001.jpg", b"original-bytes")
    original_bytes = cbz.read_bytes()

    jobs = JobStore(state)
    store = SettingsStore(jobs)
    snap = store.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"])
    cfg.libraries = [Library(id="main", root=str(lib))]
    cfg.processing_mode = "write"
    cfg.kapowarr.enabled = True
    cfg.kapowarr.url = "http://kap.local:5656"
    cfg.kapowarr.confirmed_identity = "kap-1"
    store.update(
        SettingsUpdate(
            revision=snap["revision"],
            settings=cfg,
            secrets={"kapowarr_api_key": "kap-key"},
        )
    )

    # 1. Legacy NULL config_fingerprint row must remain intact in SQLite, but be treated unverified.
    with sqlite3.connect(jobs.path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO integration_verifications
            (integration, verified, detected_identity, identity_status, last_tested_at,
             config_fingerprint, settings_revision)
            VALUES ('kapowarr', 1, 'kap-1', 'matched', 1700000000.0, NULL, NULL)"""
        )
    verifs = store.integration_verifications()
    assert verifs["kapowarr"]["verified"] is False
    with sqlite3.connect(jobs.path) as conn:
        row = conn.execute(
            "SELECT detected_identity FROM integration_verifications WHERE integration='kapowarr'"
        ).fetchone()
    assert row is not None and row[0] == "kap-1"

    # 2. Queue write job while no mismatch exists, then record mismatch BEFORE publication.
    jobs.scan_library("main", settle=0, inspect=False)
    jobs.scan_library("main", settle=0, inspect=False)
    cycle = store.cycle_snapshot(confirmed_identities={"kapowarr": "kap-1"})
    job = store.enqueue(
        "main",
        "issue.cbz",
        "test.write",
        {"schema_version": 1},
        mode="write",
        authorized=True,
        cycle=cycle,
    )
    assert jobs.settings_pin_is_current(job) is True

    store.record_integration_verification(
        "kapowarr",
        verified=False,
        detected_identity="kap-other",
        identity_status="mismatch",
    )
    assert jobs.settings_pin_is_current(job) is False

    published = []

    def handler(ctx):
        ctx.before_publish()
        published.append(True)
        return JobOutcome("completed", {"written": True})

    with jobs.worker() as worker:
        ran = worker.run_one({"test.write": handler})
    assert ran is not None
    assert ran.status == "review"
    assert published == []
    assert cbz.read_bytes() == original_bytes


def test_stale_connection_test_returns_stale_without_confirmable_identity(tmp_path, monkeypatch):
    state = tmp_path / "state"
    app = create_app(state_directory=state)
    client = TestClient(app)
    headers = _unlock(client, state)

    snap = client.get("/api/settings", headers=headers).json()
    snap["settings"]["kapowarr"]["url"] = "http://kap-1.local:5656"
    assert (
        client.put(
            "/api/settings",
            headers=headers,
            json={
                "revision": snap["revision"],
                "settings": snap["settings"],
                "secrets": {"kapowarr_api_key": "key-1"},
            },
        ).status_code
        == 200
    )

    def mutate_during_test(_self):
        cur = client.get("/api/settings", headers=headers).json()
        cur["settings"]["kapowarr"]["url"] = "http://kap-2.local:5656"
        res = client.put(
            "/api/settings",
            headers=headers,
            json={"revision": cur["revision"], "settings": cur["settings"]},
        )
        assert res.status_code == 200
        return [{"id": 1}]

    monkeypatch.setattr(KapowarrClient, "list_volumes", mutate_during_test)
    monkeypatch.setattr(
        KapowarrClient,
        "detect_identity",
        lambda self: {"detected_identity": "kap-old-server", "version": "1.0"},
    )

    res = client.post("/api/settings/test/kapowarr", headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert body == {"status": "stale", "reason": "settings_changed_during_test"}
    assert "detected_identity" not in body


def test_retention_deletion_loop_aborts_if_mismatch_recorded_mid_cycle(tmp_path):
    import zipfile

    from comicforge.core.jobs import JobStore
    from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate
    from comicforge.modules.audit.retention import ConfirmedRetentionMapping, RetentionService

    state = tmp_path / "state"
    lib = tmp_path / "comics"
    lib.mkdir()
    cbz = lib / "issue.cbz"
    with zipfile.ZipFile(cbz, "w") as zf:
        zf.writestr("001.jpg", b"page-one")

    now = [1_700_000_000.0]
    jobs = JobStore(state, clock=lambda: now[0])
    store = SettingsStore(jobs)
    snap = store.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"])
    cfg.libraries = [Library(id="main", root=str(lib))]
    cfg.processing_mode = "write"
    cfg.kapowarr.enabled = True
    cfg.kapowarr.url = "http://kap.local:5656"
    cfg.kapowarr.confirmed_identity = "kap-1"
    cfg.kavita.enabled = True
    cfg.kavita.url = "http://kav.local:5000"
    cfg.kavita.confirmed_identity = "kav-1"
    cfg.retention.mode = "write"
    cfg.retention.keep_list_id = 7
    cfg.retention.minimum_age_days = 1
    store.update(
        SettingsUpdate(
            revision=snap["revision"],
            settings=cfg,
            secrets={"kapowarr_api_key": "kap-key", "kavita_api_key": "kav-key"},
        )
    )

    unmonitor_calls: list[int] = []

    class _FakeKavita:
        def __init__(self, trigger_mismatch_on_keep: bool = False):
            self.trigger = trigger_mismatch_on_keep
            self.keep_calls = 0

        def keep(self, _list_id):
            self.keep_calls += 1
            if self.trigger and self.keep_calls >= 1:
                store.record_integration_verification(
                    "kavita",
                    verified=False,
                    detected_identity="kav-other",
                    identity_status="mismatch",
                )
            return set()

        def inventory(self):
            return [
                {
                    "series": {"id": 10},
                    "chapter": {"id": 20, "pages": 10, "pagesRead": 10},
                }
            ]

        def chapter(self, _cid):
            return {"id": 20, "pages": 10, "pagesRead": 10}

        def history(self, _sid):
            return [{"chapterId": 20, "pagesRead": 10}]

    class _FakeKapowarr:
        def unmonitor_issue(self, issue_id, *, authorized=False):
            unmonitor_calls.append(issue_id)

    mapping = ConfirmedRetentionMapping(
        library_id="main",
        relative_path="issue.cbz",
        kapowarr_volume_id=1,
        kapowarr_issue_id=2,
        kapowarr_file_id=3,
        comicvine_volume_id=100,
        comicvine_issue_id=200,
        issue_number="1",
        kavita_series_id=10,
        kavita_chapter_id=20,
    )

    # First preview creates the eligible candidate and verified history.
    kav = _FakeKavita(trigger_mismatch_on_keep=False)
    retention = RetentionService(
        jobs,
        store,
        kavita_factory=lambda _u, _k: kav,
        kapowarr_factory=lambda _u, _k: _FakeKapowarr(),
        clock=lambda: now[0],
    )
    prev = retention.preview_cycle([mapping])
    assert prev.status == "completed"
    now[0] += 4 * 86400
    prev2 = retention.preview_cycle([mapping])
    assert prev2.status == "completed"
    assert len(prev2.eligible_preview) == 1

    # Now trigger mismatch during preview inside write_cycle BEFORE the deletion loop executes!
    kav.trigger = True
    kav.keep_calls = 0
    write_report = retention.write_cycle([mapping], authorized=True)
    assert write_report.status == "completed"
    assert write_report.deleted == ()
    assert unmonitor_calls == []
    assert cbz.exists()
    assert any(r.get("reason") == "integration_identity_mismatch" for r in write_report.review)


def test_external_credential_rotation_blocks_queued_write(tmp_path):
    import zipfile

    import pytest

    from comicforge.core.jobs import JobStore
    from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate

    state = tmp_path / "state"
    lib = tmp_path / "comics"
    lib.mkdir()
    cbz = lib / "issue.cbz"
    with zipfile.ZipFile(cbz, "w") as zf:
        zf.writestr("001.jpg", b"original")
    original = cbz.read_bytes()
    external = tmp_path / "secrets"
    external.mkdir()
    key = external / "kapowarr_api_key"
    key.write_text("external-key-1")

    jobs = JobStore(state)
    store = SettingsStore(jobs, external)
    snap = store.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"])
    cfg.libraries = [Library(id="main", root=str(lib))]
    cfg.processing_mode = "write"
    store.update(SettingsUpdate(revision=snap["revision"], settings=cfg))
    jobs.scan_library("main", settle=0, inspect=False)
    jobs.scan_library("main", settle=0, inspect=False)
    job = store.enqueue("main", "issue.cbz", "test.write", {}, mode="write", authorized=True)
    assert jobs.settings_pin_is_current(job)
    assert not JobStore(state).settings_pin_is_current(job)
    assert "external-key-1" not in str(job.payload)

    # Direct Core/flow enqueue must also pin the live external credentials.
    direct = jobs.enqueue("main", "issue.cbz", "test.write", {}, mode="write", authorized=True)
    assert jobs.settings_pin_is_current(direct)
    assert not JobStore(state).settings_pin_is_current(direct)

    key.write_text("external-key-2")
    assert not jobs.settings_pin_is_current(job)
    assert not jobs.settings_pin_is_current(direct)

    def handler(ctx):
        ctx.before_publish()
        pytest.fail("Stale external credentials must not authorize writes")

    with jobs.worker() as worker:
        ran = worker.run_one({"test.write": handler})
    assert ran is not None and ran.status == "review"
    assert cbz.read_bytes() == original
