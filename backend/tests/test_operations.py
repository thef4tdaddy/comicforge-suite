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

    # Bulk dismissal is authenticated, idempotent, and excludes active rows.
    held = ops.deliveries.record_intent("kavita_scan", "comics", "Series B", job_id="j2")
    with ops.jobs._connect() as db:
        db.execute("UPDATE external_deliveries SET state='review' WHERE id=?", (held.id,))
    dismiss = "/api/ops/deliveries/dismiss"
    assert api.post(dismiss, json=[held.id]).status_code == 401
    assert api.post(dismiss, headers=headers, json=[held.id, rec.id]).json() == {"dismissed": 1}
    assert api.post(dismiss, headers=headers, json=[held.id]).json() == {"dismissed": 0}
    assert api.post(f"/api/ops/deliveries/{held.id}/retry", headers=headers).status_code == 409
    assert ops.deliveries.connection_status()["kavita"]["review"] == 0
    reopened = ExternalDeliveryService(ops.jobs, ops.settings)
    records = {item.id: item for item in reopened.list_deliveries()}
    assert records[held.id].dismissed_at is not None
    assert records[rec.id].state == "eligible" and records[rec.id].dismissed_at is None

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


def test_ops_metadata_rollback_and_review_retry_safety(tmp_path):
    from comicforge.core import archive
    from comicforge.modules.tag.jobs import ForgeTagJobService

    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    book = root / "Series A" / "book.cbz"
    book.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(book, "w") as zf:
        zf.writestr("001.jpg", b"page one")
        zf.writestr("ComicInfo.xml", b"<ComicInfo><Series>Original</Series></ComicInfo>")
    old = time.time() - 600
    os.utime(book, (old, old))

    app = create_app(state_directory=state)
    api = TestClient(app)
    ops = app.state.get_ops()
    snap = ops.settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root))],
            "processing_mode": "write",
        }
    )
    ops.settings.update(SettingsUpdate(revision=snap["revision"], settings=cfg))
    ops.jobs.scan_library("comics", settle=0)
    ops.jobs.scan_library("comics", settle=0, inspect=True)

    tag_svc = ForgeTagJobService(ops.jobs, ops.settings)
    write_job = tag_svc.enqueue_confirmed(
        "comics",
        "Series A/book.cbz",
        {"title": "Updated", "year": 2024, "comicvine_id": 123, "issue_number": "1"},
    )
    with ops.jobs.worker() as worker:
        finished = worker.run_one(tag_svc.handlers())
    assert finished.status == "completed"
    ops.jobs.scan_library("comics", settle=0)
    ops.jobs.scan_library("comics", settle=0, inspect=True)

    headers = {"Authorization": f"Bearer {admin_token(state)}"}

    # Unauthenticated rollback rejected.
    assert api.post(f"/api/ops/jobs/{write_job.id}/rollback?confirm=true").status_code == 401
    # Unconfirmed rollback rejected.
    assert api.post(f"/api/ops/jobs/{write_job.id}/rollback", headers=headers).status_code == 422

    # Confirmed rollback queues a verified metadata-only rollback job.
    rb_resp = api.post(f"/api/ops/jobs/{write_job.id}/rollback?confirm=true", headers=headers)
    assert rb_resp.status_code == 200
    assert "ComicInfo.xml" in rb_resp.json()["limitations"]
    with ops.jobs.worker() as worker:
        rb_done = worker.run_one(tag_svc.handlers())
    assert rb_done.status == "completed" and rb_done.result["action"] == "rolled_back"
    assert archive.inspect_archive(book, root).tags["Series"] == "Original"

    # Uncertain/interrupted write job MUST NOT be blindly replayed via /retry.
    uncertain = ops.jobs.enqueue("comics", "Series A/book.cbz", "forgetag.automatic", {})
    with ops.jobs._connect() as db:
        db.execute(
            "UPDATE jobs SET status='review', error='interrupted' WHERE id=?", (uncertain.id,)
        )
    assert api.post(f"/api/ops/jobs/{uncertain.id}/retry", headers=headers).status_code == 409

    # Recoverable review job (e.g. settings_changed) clears stale job and queues reconcile.
    recoverable = ops.jobs.enqueue("comics", "Series A/book.cbz", "forgetag.automatic", {})
    with ops.jobs._connect() as db:
        db.execute(
            "UPDATE jobs SET status='review', error='settings_changed' WHERE id=?",
            (recoverable.id,),
        )
    retry_resp = api.post(f"/api/ops/jobs/{recoverable.id}/retry", headers=headers)
    assert retry_resp.status_code == 200
    assert retry_resp.json()["reconcile_queued"] is True
    assert ops.jobs.get(recoverable.id).status == "cancelled"


def test_public_job_exposes_title_issue_and_timestamps(tmp_path):
    root = tmp_path / "comics"
    book = root / "Saga (2012)" / "Saga 001 (2012).cbz"
    make_cbz(book)
    state = tmp_path / "state"
    app = create_app(state_directory=state)
    ops = app.state.get_ops()
    ops.jobs.register_library("comics", root)
    ops.jobs.scan_library("comics", settle=0)

    preview_job = ops.jobs.enqueue(
        "comics",
        "Saga (2012)/Saga 001 (2012).cbz",
        "forgetag.reconcile_preview",
        {"volume": {"title": "Saga"}, "issue": {"issue_number": "1"}},
    )
    fallback_job = ops.jobs.enqueue(
        "comics",
        "Saga (2012)/Saga 001 (2012).cbz",
        "forgetag.rollback",
        {},
    )

    by_id = {item["id"]: item for item in ops.list_jobs()}
    assert by_id[preview_job.id]["title"] == "Saga"
    assert by_id[preview_job.id]["issue_number"] == "1"
    assert isinstance(by_id[preview_job.id]["created_at"], float)
    assert isinstance(by_id[preview_job.id]["updated_at"], float)

    assert by_id[fallback_job.id]["title"] is None
    assert by_id[fallback_job.id]["issue_number"] is None
    assert isinstance(by_id[fallback_job.id]["created_at"], float)


def test_job_search_filters_full_history_before_paging(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "library"
    make_cbz(root / "source.cbz")
    app = create_app(state_directory=state)
    api = TestClient(app)
    headers = unlock(api, state)
    jobs = app.state.get_ops().jobs
    jobs.register_library("comics", root)
    source = jobs.enqueue("comics", "source.cbz", "forgetag.preview", {})
    with jobs._connect() as db:
        db.executemany(
            """INSERT INTO jobs
            (id, library_id, relative_path, resource, kind, mode, payload, expected,
             status, created, available, updated, max_attempts)
            SELECT ?, library_id, ?, resource, kind, mode, payload, expected,
                   ?, ?, available, updated, max_attempts FROM jobs WHERE id=?""",
            [
                ("match-a", "Straße%_01.cbz", "failed", 1, source.id),
                ("match-b", "Straße%_02.cbz", "failed", 1, source.id),
                ("wrong-status", "Straße%_03.cbz", "completed", 2, source.id),
                ("wildcard-decoy", "StraßeXX04.cbz", "failed", 3, source.id),
            ]
            + [(f"new-{n}", "different.cbz", "failed", n + 4, source.id) for n in range(525)],
        )
    params = {"library_id": "comics", "status": "failed", "search": "STRASSE%_", "limit": 1}
    for offset, expected in enumerate(("match-a", "match-b")):
        response = api.get("/api/ops/jobs", headers=headers, params={**params, "offset": offset})
        assert response.status_code == 200
        assert [job["id"] for job in response.json()["jobs"]] == [expected]


def test_runtime_and_diagnostics_dashboard_skip_duplicate_records(tmp_path, monkeypatch):
    state = tmp_path / "state"
    app = create_app(state_directory=state)
    api = TestClient(app)
    headers = unlock(api, state)
    ops = app.state.get_ops()

    def unexpected_query(*args, **kwargs):
        raise AssertionError("Refresh loaded records it does not display")

    monkeypatch.setattr(ops, "list_jobs", unexpected_query)
    monkeypatch.setattr(ops, "list_deliveries", unexpected_query)
    assert api.get("/api/ops/runtime").status_code == 401
    dashboard = api.get("/api/ops/dashboard?include_records=false", headers=headers).json()
    assert dashboard["recent_jobs"] == []
    assert dashboard["pending_deliveries"] == []

    monkeypatch.setattr(ops, "dashboard", unexpected_query)
    runtime = api.get("/api/ops/runtime", headers=headers)
    assert runtime.status_code == 200
    assert runtime.headers["Cache-Control"] == "no-store"
    assert runtime.json()["last_status"] == dashboard["lifecycle"]["last_status"]
