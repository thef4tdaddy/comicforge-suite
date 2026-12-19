import os
import time
import zipfile

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.lifecycle import RuntimeLifecycle
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.operations import OperationsService
from comicforge.core.settings import (
    Library,
    RuntimeSettings,
    SettingsStore,
    SettingsUpdate,
    admin_token,
)
from comicforge.integrations.delivery import ExternalDeliveryService


def make_cbz(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
    old = time.time() - 600
    os.utime(path, (old, old))


def unlock(api: TestClient, state):
    assert api.get("/api/ops/dashboard").status_code == 401
    assert api.get("/api/ops/jobs").status_code == 401
    assert api.get("/api/ops/report").status_code == 401
    assert api.post("/api/ops/reconcile").status_code == 401
    return {"Authorization": f"Bearer {admin_token(state)}"}


def test_ops_auth_redaction_report_counts_and_actions(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    make_cbz(root / "Series A" / "book.cbz")

    app = create_app(state_directory=state)
    api = TestClient(app)
    headers = unlock(api, state)

    ops = app.state.get_ops()
    snap = ops.settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root), kavita_root="/kavita/comics")],
            "processing_mode": "write",
            "kapowarr": {
                "url": "http://kapowarr.invalid",
                "enabled": True,
                "confirmed_identity": "acct-1",
            },
            "kavita": {
                "url": "http://kavita.invalid",
                "enabled": True,
                "confirmed_identity": "kav-1",
            },
        }
    )
    ops.settings.update(
        SettingsUpdate.model_validate(
            {
                "revision": snap["revision"],
                "settings": cfg.model_dump(),
                "secrets": {
                    "kapowarr_api_key": "super-secret-kap",
                    "kavita_api_key": "super-secret-kav",
                    "discord_webhook": "https://discord.invalid/api/webhooks/1/secret-hook",
                },
            }
        )
    )

    # First scan -> settling; enqueue a preview job and a review job.
    ops.jobs.scan_library("comics", settle=0)
    queued_job = ops.jobs.enqueue("comics", "Series A/book.cbz", "forgetag.preview", {})
    review_job = ops.jobs.enqueue("comics", "Series A/book.cbz", "forgetag.preview", {})
    with ops.jobs._connect() as db:
        db.execute(
            "UPDATE jobs SET status='review', error='secret /private/path' WHERE id=?",
            (review_job.id,),
        )

    # Record a delivery intent and move it to failed so we can test retry.
    rec = ops.deliveries.record_intent("kavita_scan", "comics", "Series A", job_id="j1")
    with ops.jobs._connect() as db:
        db.execute("UPDATE external_deliveries SET state='failed' WHERE id=?", (rec.id,))

    dash = api.get("/api/ops/dashboard", headers=headers)
    assert dash.status_code == 200
    assert "super-secret" not in dash.text
    assert "secret-hook" not in dash.text
    assert "/private/path" not in dash.text
    data = dash.json()
    assert data["mode"] == "write"
    assert data["per_library_totals"]["comics"]["settling"] == 1
    assert data["per_library_totals"]["comics"]["review"] == 1
    assert data["adapters"]["kavita"]["failed"] == 1

    # Filterable jobs list & sanitized error.
    review_list = api.get("/api/ops/jobs?status=review&search=book", headers=headers).json()["jobs"]
    assert len(review_list) == 1
    assert review_list[0]["error"] == "operation_failed"

    # Bounded report export has zero secrets.
    report = api.get("/api/ops/report", headers=headers)
    assert report.status_code == 200
    assert "super-secret" not in report.text and "secret-hook" not in report.text
    assert report.json()["schema_version"] == 1

    # Manual reconcile wake.
    assert api.post("/api/ops/reconcile", headers=headers).json()["accepted"] is True

    # Cancel queued job.
    cancelled = api.post(f"/api/ops/jobs/{queued_job.id}/cancel", headers=headers)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"

    # Acknowledge review job -> marked failed, NEVER completed!
    acked = api.post(f"/api/ops/jobs/{review_job.id}/acknowledge", headers=headers)
    assert acked.status_code == 200
    assert acked.json()["status"] == "failed"
    assert acked.json()["error"] == "review_acknowledged"

    # Manual retry of failed delivery -> eligible.
    retried = api.post(f"/api/ops/deliveries/{rec.id}/retry", headers=headers)
    assert retried.status_code == 200 and retried.json()["state"] == "eligible"

    # Unauthenticated /api/health stays minimal and free of private details.
    health = api.get("/api/health")
    assert health.status_code == 200 and set(health.json()) == {"status"}


def test_discord_notices_dedupe_preview_safety_and_failure_resilience(tmp_path):
    state = tmp_path / "state"
    jobs = JobStore(state)
    settings = SettingsStore(jobs)
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={"discord_enabled": True}
    )
    settings.update(
        SettingsUpdate.model_validate(
            {
                "revision": snap["revision"],
                "settings": cfg.model_dump(),
                "secrets": {"discord_webhook": "https://discord.invalid/api/webhooks/1/tok"},
            }
        )
    )

    sent = []
    fail_send = [False]

    class FakeNotifier(DiscordNotifier):
        def send(self, content: str, *, card=None) -> bool:
            if fail_send[0]:
                raise RuntimeError("discord down")
            sent.append((content, card))
            return True

    lifecycle = RuntimeLifecycle(jobs, settings)
    deliveries = ExternalDeliveryService(jobs, settings)
    ops = OperationsService(
        jobs,
        settings,
        lifecycle,
        deliveries,
        notifier_factory=lambda url: FakeNotifier(state, url),
    )

    # Preview mode must NEVER announce applied writes/conversions.
    ops.notify_cycle_transition(
        [{"file": "book.cbz", "status": "written"}],
        mode="preview",
        scan_request="accepted",
    )
    assert sent == []

    # Write mode announces applied write + accepted scan (not completed).
    ops.notify_cycle_transition(
        [{"file": "book.cbz", "status": "written"}],
        mode="write",
        scan_request="accepted",
    )
    assert len(sent) == 1
    assert "changes completed (write)" in sent[0][0]
    assert "import completion is not confirmed" in sent[0][0]

    # Failure notice deduplicates across restart; recovery sends once.
    ops.notify_cycle_transition(error="HTTP 503")
    assert len(sent) == 2
    ops_restarted = OperationsService(
        JobStore(state),
        SettingsStore(JobStore(state)),
        lifecycle,
        deliveries,
        notifier_factory=lambda url: FakeNotifier(state, url),
    )
    ops_restarted.notify_cycle_transition(error="HTTP 503")
    assert len(sent) == 2  # deduplicated across restart

    ops_restarted.notify_cycle_transition([], mode="write")
    assert len(sent) == 3 and "recovered" in sent[2][0]

    # Discord outage never raises or stops processing.
    fail_send[0] = True
    assert ops_restarted.notify_cycle_transition(error="HTTP 500") is True
