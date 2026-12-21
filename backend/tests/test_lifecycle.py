import os
import threading
import time
import zipfile

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.lifecycle import DynamicImportWebhook, RuntimeLifecycle
from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate

TOKEN_A = "a" * 32
TOKEN_B = "b" * 32


class MockKapowarr:
    def __init__(self, volumes, *, fail=False):
        self.volumes = {volume["id"]: volume for volume in volumes}
        self.fail = fail
        self.calls = []

    def list_volumes(self):
        self.calls.append("list")
        if self.fail:
            raise RuntimeError("kapowarr unavailable")
        return [{"id": vid} for vid in self.volumes]

    def get_volume(self, volume_id):
        self.calls.append(("volume", volume_id))
        if self.fail:
            raise RuntimeError("kapowarr unavailable")
        return self.volumes[volume_id]


def make_cbz(path):
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
    old = time.time() - 600
    os.utime(path, (old, old))


def volume_for(path, *, volume_id=1, issue_id=2, file_id=3):
    return {
        "id": volume_id,
        "title": "Example",
        "year": 2024,
        "comicvine_id": 123,
        "issues": [
            {
                "id": issue_id,
                "issue_number": "1",
                "files": [{"id": file_id, "filepath": str(path)}],
            }
        ],
    }


def configure(
    settings: SettingsStore,
    root,
    *,
    forgetag=True,
    reconcile_seconds=3600,
    poll_seconds=120,
    settle_seconds=0,
    webhook_token=TOKEN_A,
    kapowarr_api_key="kapowarr-secret",
):
    snap = settings.snapshot()
    config = RuntimeSettings.model_validate(snap["settings"])
    config = config.model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root))],
            "poll_seconds": poll_seconds,
            "settle_seconds": settle_seconds,
            "reconcile_seconds": reconcile_seconds,
            "modules": config.modules.model_copy(update={"forgetag": forgetag}),
            "kapowarr": config.kapowarr.model_copy(
                update={"url": "http://kapowarr.invalid", "enabled": True}
            ),
        }
    )
    secrets = {}
    if kapowarr_api_key is not None:
        secrets["kapowarr_api_key"] = kapowarr_api_key
    if webhook_token is not None:
        secrets["webhook_token"] = webhook_token
    settings.update(
        SettingsUpdate.model_validate(
            {"revision": snap["revision"], "settings": config.model_dump(), "secrets": secrets}
        )
    )


def test_startup_recovery_moves_interrupted_writes_to_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "book.cbz"
    make_cbz(book)
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    jobs.register_library("comics", root)
    settings = SettingsStore(jobs)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=False)
    job = jobs.enqueue(
        "comics", "book.cbz", "forgetag.automatic", {}, mode="write", authorized=True
    )
    # Simulate an active in-flight write interrupted by a crash.
    with jobs._connect() as db:
        db.execute("UPDATE jobs SET status='running', owner='dead-worker' WHERE id=?", (job.id,))

    lifecycle = RuntimeLifecycle(jobs, settings, clock=lambda: now[0])
    recovered = lifecycle.recover_on_startup()
    assert recovered == 1
    assert jobs.get(job.id).status == "review"


def test_webhook_auth_redaction_and_token_rotation(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "book.cbz"
    make_cbz(book)
    state = tmp_path / "state"
    client_mock = MockKapowarr([volume_for(book)])
    app = create_app(
        state_directory=state,
        client_factory=lambda url, key: client_mock,
    )
    api = TestClient(app)

    # Without a token configured, /hooks returns 404.
    assert api.post(f"/hooks/{TOKEN_A}", json={"event": "download_completed"}).status_code == 404

    lifecycle = app.state.get_lifecycle()
    configure(lifecycle.settings, root, webhook_token=TOKEN_A)

    # Wrong token -> 403, unrelated event -> 202 without verification, wrong method -> 405.
    assert api.post(f"/hooks/{TOKEN_B}", json={"event": "download_completed"}).status_code == 403
    assert api.get(f"/hooks/{TOKEN_A}").status_code == 405
    assert api.post(f"/hooks/{TOKEN_A}", json={"event": "other_event"}).status_code == 202
    assert not lifecycle.is_webhook_verified()

    # Valid download_completed verifies token hash and wakes lifecycle.
    assert api.post(f"/hooks/{TOKEN_A}", json={"event": "download_completed"}).status_code == 202
    assert lifecycle.is_webhook_verified()

    # Verify ASGI scope path is redacted before returning.
    captured_scope = {
        "type": "http",
        "method": "POST",
        "root_path": "/hooks",
        "path": f"/{TOKEN_A}",
        "raw_path": f"/{TOKEN_A}".encode(),
        "query_string": b"secret=1",
        "headers": [(b"content-length", b"2")],
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(msg):
        sent.append(msg)

    import asyncio

    asyncio.run(DynamicImportWebhook(lifecycle)(captured_scope, receive, send))
    assert captured_scope["path"] == "/hooks/[redacted]"
    assert captured_scope["raw_path"] == b"/hooks/[redacted]"
    assert captured_scope["query_string"] == b""
    assert TOKEN_A not in str(captured_scope)

    # Rotating token invalidates prior verification immediately.
    configure(lifecycle.settings, root, webhook_token=TOKEN_B)
    assert not lifecycle.is_webhook_verified()
    assert api.post(f"/hooks/{TOKEN_A}", json={"event": "download_completed"}).status_code == 403
    assert api.post(f"/hooks/{TOKEN_B}", json={"event": "download_completed"}).status_code == 202
    assert lifecycle.is_webhook_verified()


def test_fallback_poll_settling_idle_and_event_only_transitions(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "book.cbz"
    make_cbz(book)
    original_bytes = book.read_bytes()
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, poll_seconds=120, settle_seconds=0, reconcile_seconds=3600)
    mock = MockKapowarr([volume_for(book)])
    lifecycle = RuntimeLifecycle(
        jobs,
        settings,
        client_factory=lambda url, key: mock,
        clock=lambda: now[0],
    )

    # Before webhook verification: uses fallback poll.
    first = lifecycle.run_cycle()
    assert first.status == "completed"
    assert first.delay_reason == "fallback_poll"
    assert first.delay_seconds == 120

    # Verify webhook; first observation of a new book triggers settling delay.
    lifecycle.record_webhook_event(TOKEN_A)
    second_book = root / "book2.cbz"
    make_cbz(second_book)
    mock.volumes[1]["issues"].append(
        {"id": 4, "issue_number": "2", "files": [{"id": 5, "filepath": str(second_book)}]}
    )
    settling = lifecycle.run_cycle()
    assert settling.status == "completed"
    assert settling.delay_reason == "settling"
    assert settling.delay_seconds == 60  # max(60, settle_seconds=0)

    # Next cycle finishes preview jobs and transitions to idle reconciliation.
    idle = lifecycle.run_cycle()
    assert idle.status == "completed"
    assert idle.delay_reason == "idle_reconcile"
    assert idle.delay_seconds == 3600
    assert idle.jobs_run >= 1
    assert book.read_bytes() == original_bytes  # preview only; never writes by default

    # Disable idle reconciliation -> event_only (None delay).
    configure(settings, root, reconcile_seconds=None)
    lifecycle.record_webhook_event(TOKEN_A)
    event_only = lifecycle.run_cycle()
    assert event_only.status == "completed"
    assert event_only.delay_reason == "event_only"
    assert event_only.delay_seconds is None

    # Restart preserves persisted webhook verification and status.
    restarted = RuntimeLifecycle(
        JobStore(tmp_path / "state", clock=lambda: now[0]),
        SettingsStore(JobStore(tmp_path / "state", clock=lambda: now[0])),
        client_factory=lambda url, key: mock,
        clock=lambda: now[0],
    )
    assert restarted.is_webhook_verified()
    assert restarted.status()["last_status"] == "completed"


def test_failed_cycle_retry_recovery_and_health_endpoint(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "book.cbz"
    make_cbz(book)
    now = [time.time() + 10]
    mock = MockKapowarr([volume_for(book)], fail=True)
    app = create_app(
        state_directory=tmp_path / "state",
        client_factory=lambda url, key: mock,
        clock=lambda: now[0],
    )
    api = TestClient(app)
    lifecycle = app.state.get_lifecycle()
    configure(lifecycle.settings, root, poll_seconds=150)

    failed = lifecycle.run_cycle()
    assert failed.status == "failed"
    assert failed.delay_reason == "retry"
    assert failed.delay_seconds == 150
    status = lifecycle.status()
    assert not status["healthy"]
    assert status["last_status"] == "failed"
    assert status["last_success_at"] is None
    assert api.get("/api/health").json() == {"status": "degraded"}

    # Recovery restores health.
    mock.fail = False
    recovered = lifecycle.run_cycle()
    assert recovered.status == "completed"
    assert lifecycle.status()["healthy"]
    assert lifecycle.status()["last_success_at"] is not None
    assert api.get("/api/health").json() == {"status": "ok"}


def test_single_owner_duplicate_wake_and_graceful_shutdown(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "book.cbz"
    make_cbz(book)
    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    configure(settings, root, forgetag=False)

    entered = threading.Event()
    calls = []

    class TrackingReconciler:
        def reconcile(self):
            calls.append("reconcile")
            entered.set()
            from comicforge.modules.tag.reconciliation import ReconciliationReport

            return ReconciliationReport("completed", ())

        def run_one(self):
            return None

    lifecycle = RuntimeLifecycle(
        jobs,
        settings,
        reconciler_factory=lambda j, s, c: TrackingReconciler(),
        client_factory=lambda url, key: MockKapowarr([volume_for(book)]),
    )

    # Disabled module never calls reconciler.
    disabled = lifecycle.run_cycle()
    assert disabled.status == "disabled"
    assert calls == []

    # Enable module and start single-owner background loop.
    configure(settings, root, forgetag=True, reconcile_seconds=None)
    assert lifecycle.start() is True
    assert lifecycle.start() is False  # single ownership
    assert entered.wait(timeout=3.0)

    # Duplicate wakes coalesce cleanly.
    lifecycle.wake("manual")
    lifecycle.wake("manual")
    lifecycle.stop(timeout=3.0)
    assert not lifecycle.running
