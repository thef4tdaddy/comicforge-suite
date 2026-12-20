"""Tests for Tasks 1-7 stabilization: dashboard, quiet logs, webhook UX, no-op save, compat."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.lifecycle import RuntimeLifecycle
from comicforge.core.logging import QuietProbeAccessFilter, QuietProgressFilter
from comicforge.core.settings import (
    RuntimeSettings,
    SettingsStore,
    SettingsUpdate,
    admin_token,
)


def _make_record(msg: str) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, msg, (), None)


def test_quiet_probe_access_filter_suppresses_successful_probes_and_polling() -> None:
    flt = QuietProbeAccessFilter()
    assert flt.filter(_make_record('127.0.0.1 - "GET /api/health HTTP/1.1" 200')) is False
    assert flt.filter(_make_record('127.0.0.1 - "GET /api/health/live HTTP/1.1" 200')) is False
    assert flt.filter(_make_record('127.0.0.1 - "GET /api/health/ready HTTP/1.1" 200')) is False
    assert flt.filter(_make_record('127.0.0.1 - "GET /api/version HTTP/1.1" 200')) is False
    assert flt.filter(_make_record('127.0.0.1 - "GET /_app/version.json HTTP/1.1" 200')) is False
    assert flt.filter(_make_record('127.0.0.1 - "GET /_app/version.json HTTP/1.1" 304')) is False
    # Failed requests and operator actions remain visible.
    assert flt.filter(_make_record('127.0.0.1 - "GET /_app/version.json HTTP/1.1" 500')) is True
    assert flt.filter(_make_record('127.0.0.1 - "GET /api/health/ready HTTP/1.1" 503')) is True
    assert flt.filter(_make_record('127.0.0.1 - "GET /api/ops/dashboard HTTP/1.1" 200')) is False
    assert (
        flt.filter(_make_record('127.0.0.1 - "GET /api/ops/jobs?limit=10 HTTP/1.1" 200')) is False
    )
    assert flt.filter(_make_record('127.0.0.1 - "GET /api/ops/jobs HTTP/1.1" 403')) is True
    assert flt.filter(_make_record('127.0.0.1 - "POST /api/ops/reconcile HTTP/1.1" 200')) is True
    assert flt.filter(_make_record('127.0.0.1 - "POST /hooks/[redacted] HTTP/1.1" 202')) is True


def test_batch_progress_is_available_in_debug_logs(caplog) -> None:
    flt = QuietProgressFilter()
    record = _make_record("Snapshot batch")
    record.levelno = logging.INFO
    record.event = "reconcile_progress"
    with caplog.at_level(logging.INFO, logger="comicforge"):
        assert not flt.filter(record)
    with caplog.at_level(logging.DEBUG, logger="comicforge"):
        assert flt.filter(record)
    record.levelno = logging.WARNING
    assert flt.filter(record)


def test_failed_cycle_ignores_unrelated_review_outcome_and_logs_error(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    from comicforge.core.settings import Library
    from comicforge.modules.tag.reconciliation import ReconciliationOutcome, ReconciliationReport

    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    now = [1_700_000_000.0]
    jobs = JobStore(state, clock=lambda: now[0])
    settings = SettingsStore(jobs)
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"])
    cfg.libraries = [Library(id="main", root=str(root))]
    cfg.modules.forgetag = True
    cfg.kapowarr.enabled = True
    cfg.kapowarr.url = "http://kapowarr.local"
    settings.update(
        SettingsUpdate(
            revision=snap["revision"],
            settings=cfg,
            secrets={"kapowarr_api_key": "secret-token-value"},
        )
    )

    class _FakeReconciler:
        def reconcile(self, **_kwargs):
            return ReconciliationReport(
                "failed",
                (
                    ReconciliationOutcome(
                        "review", 1, 1, 1, reason="collected_edition_shared_file"
                    ),
                    ReconciliationOutcome("failed", 2, reason="kapowarr_volume_fetch_failed"),
                ),
            )

        def run_one(self):
            return None

    monkeypatch.setattr(logging.getLogger("comicforge"), "propagate", True)
    lifecycle = RuntimeLifecycle(
        jobs,
        settings,
        reconciler_factory=lambda *_a, **_kw: _FakeReconciler(),
        clock=lambda: now[0],
    )
    with caplog.at_level(logging.ERROR, logger="comicforge.lifecycle"):
        result = lifecycle.run_cycle()

    assert result.status == "failed"
    assert result.error == "kapowarr_volume_fetch_failed"
    assert any(
        rec.levelno == logging.ERROR and "kapowarr_volume_fetch_failed" in rec.getMessage()
        for rec in caplog.records
    )
    assert all("secret-token-value" not in rec.getMessage() for rec in caplog.records)


def test_webhook_generate_reveal_rotate_preserve_existing_and_dashboard_status(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    now = [1_700_000_000.0]
    app = create_app(state_directory=state, clock=lambda: now[0])
    api = TestClient(app)
    lifecycle = app.state.get_lifecycle()
    headers = {"Authorization": f"Bearer {admin_token(state)}"}

    # Initial webhook status is unconfigured.
    w0 = api.get("/api/settings/webhook", headers=headers)
    assert w0.status_code == 200
    assert w0.json()["configured"] is False
    assert w0.json()["masked_token"] is None

    # Generate creates a secure token (>= 24 chars).
    g1 = api.post("/api/settings/webhook/generate", headers=headers)
    assert g1.status_code == 200
    tok1 = g1.json()["token"]
    assert len(tok1) >= 32
    assert g1.json()["generated"] is True
    assert g1.json()["endpoint_path"] == f"/hooks/{tok1}"

    # Calling generate again preserves the existing token!
    g2 = api.post("/api/settings/webhook/generate", headers=headers)
    assert g2.status_code == 200
    assert g2.json()["generated"] is False
    assert g2.json()["token"] == tok1

    # GET /api/settings/webhook masks the token (never returns raw token).
    w1 = api.get("/api/settings/webhook", headers=headers).json()
    assert w1["configured"] is True
    assert tok1 not in str(w1)
    assert w1["masked_token"].startswith(tok1[:4])

    # Explicit reveal returns the token & full endpoint path.
    rev = api.post("/api/settings/webhook/reveal", headers=headers)
    assert rev.status_code == 200
    assert rev.json()["token"] == tok1

    # Posting a real webhook event marks verified and records last_received_at.
    hook = api.post(f"/hooks/{tok1}", json={"event": "download_completed"})
    assert hook.status_code == 202
    w_seen = api.get("/api/settings/webhook", headers=headers).json()
    assert w_seen["verified"] is True
    assert w_seen["last_received_at"] == now[0]

    # Explicit rotation replaces the token and resets verification until next event.
    rot = api.post("/api/settings/webhook/rotate", headers=headers)
    assert rot.status_code == 200
    tok2 = rot.json()["token"]
    assert tok2 != tok1 and len(tok2) >= 32
    w_rot = api.get("/api/settings/webhook", headers=headers).json()
    assert w_rot["verified"] is False
    assert w_rot["last_received_at"] is None

    # Unchanged settings save does NOT increment revision!
    snap = api.get("/api/settings", headers=headers).json()
    rev_before = snap["revision"]
    assert snap["disabled_reasons"]  # explains why processing is disabled
    noop = api.put(
        "/api/settings",
        headers=headers,
        json={"revision": rev_before, "settings": snap["settings"], "secrets": {}},
    )
    assert noop.status_code == 200
    assert noop.json()["revision"] == rev_before

    # Dashboard distinguishes configured vs verified integrations & stays accessible on failure!
    lifecycle = app.state.get_lifecycle()
    with lifecycle.jobs._connect() as db:
        db.execute(
            """UPDATE runtime_lifecycle
            SET last_status='failed', last_failed_at=?,
                last_failed_error='kapowarr_volume_fetch_failed',
                last_error='kapowarr_volume_fetch_failed', next_cycle_at=?
            WHERE singleton=1""",
            (now[0] - 10.0, now[0] + 50.0),
        )
    dash_res = api.get("/api/ops/dashboard", headers=headers)
    assert dash_res.status_code == 200
    dash = dash_res.json()
    assert dash["integrations"]["kapowarr"]["configured"] is False
    assert dash["integrations"]["kapowarr"]["verified"] is False
    assert dash["modules"]["forgetag"]["implemented"] is True
    assert dash["lifecycle"]["last_failed_error"] == "kapowarr_volume_fetch_failed"
    assert dash["lifecycle"]["next_run_seconds"] == 50.0
    assert dash["disabled_reasons"]


def test_in_place_upgrade_from_pre_existing_migrated_database(tmp_path: Path) -> None:
    """Existing migrated SQLite DB without new columns/tables opens cleanly with zero data loss."""
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    jobs = JobStore(state)
    settings = SettingsStore(jobs)
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={"settle_seconds": 123}
    )
    settings.update(SettingsUpdate(revision=snap["revision"], settings=cfg))

    # Simulate an older pre-PR-#100 runtime_lifecycle table lacking last_failed_at/error.
    with sqlite3.connect(jobs.path) as db:
        db.execute("DROP TABLE IF EXISTS runtime_lifecycle")
        db.execute("DROP TABLE IF EXISTS integration_verifications")
        db.execute("DROP TABLE IF EXISTS forgetag_snapshot_stage")
        db.execute("""CREATE TABLE runtime_lifecycle (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            webhook_token_hash TEXT,
            webhook_verified_at REAL,
            last_heartbeat REAL,
            last_cycle_started REAL,
            last_cycle_completed REAL,
            last_success_at REAL,
            last_status TEXT NOT NULL DEFAULT 'idle',
            last_error TEXT,
            next_cycle_at REAL,
            delay_reason TEXT,
            owner_id TEXT
        )""")
        db.execute("INSERT INTO runtime_lifecycle(singleton, last_status) VALUES (1, 'completed')")

    # Reopening SettingsStore & RuntimeLifecycle migrates additively without data loss!
    reopened_jobs = JobStore(state)
    reopened_settings = SettingsStore(reopened_jobs)
    reopened_lifecycle = RuntimeLifecycle(reopened_jobs, reopened_settings)
    assert reopened_settings.snapshot()["settings"]["settle_seconds"] == 123
    st = reopened_lifecycle.status()
    assert st["last_status"] == "completed"
    assert st["last_failed_at"] is None
    assert st["last_failed_error"] is None
