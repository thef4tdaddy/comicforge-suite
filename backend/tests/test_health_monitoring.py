import threading

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.api.container import create_container_app


def test_liveness_and_readiness_states_and_redaction(tmp_path):
    now = [1_700_000_000.0]
    state = tmp_path / "state"
    app = create_app(state_directory=state, clock=lambda: now[0])
    api = TestClient(app)

    # 1. Liveness is always 200.
    live = api.get("/api/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "ok"}

    # 2. Initial unconfigured/idle readiness is 200 (no false alarms).
    ready = api.get("/api/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["ready"] is True and body["status"] == "ok" and body["storage"] == "ok"
    assert str(state) not in ready.text

    lifecycle = app.state.get_lifecycle()

    # 3. Failed cycle -> HTTP 503 on /api/health/ready and /api/health!
    with lifecycle.jobs._connect() as db:
        db.execute(
            """UPDATE runtime_lifecycle
            SET last_status='failed', last_error='/secret/path' WHERE singleton=1"""
        )
    r_fail = api.get("/api/health/ready")
    assert r_fail.status_code == 503
    assert r_fail.json()["status"] == "unhealthy" and r_fail.json()["ready"] is False
    assert "/secret/path" not in r_fail.text
    assert api.get("/api/health").status_code == 503

    # 4. Recovery -> HTTP 200 again.
    with lifecycle.jobs._connect() as db:
        db.execute(
            """UPDATE runtime_lifecycle
            SET last_status='completed', last_error=NULL, last_heartbeat=? WHERE singleton=1""",
            (now[0],),
        )
    assert api.get("/api/health/ready").status_code == 200

    # 5. Optional external delivery failure -> HTTP 200 status='degraded' (no false down alarm).
    with lifecycle.jobs._connect() as db:
        db.execute(
            """INSERT INTO external_deliveries (
                id, adapter, library_id, target_key, job_id, endpoint_url,
                confirmed_identity, settings_revision, state, attempts, max_attempts,
                next_attempt_at, last_error, created, updated, accepted_at
            ) VALUES ('d1','kavita_scan','comics','Series A',NULL,'http://kavita.invalid',
            NULL,0,'failed',5,5,?,'kavita_down',?,?,NULL)""",
            (now[0], now[0], now[0]),
        )
    r_deg = api.get("/api/health/ready")
    assert r_deg.status_code == 200
    assert r_deg.json()["status"] == "degraded" and r_deg.json()["ready"] is True
    assert "kavita.invalid" not in r_deg.text
    assert "Series A" not in r_deg.text

    # Clear failed delivery for remaining checks.
    with lifecycle.jobs._connect() as db:
        db.execute("DELETE FROM external_deliveries")

    # 6. Long-running busy cycle stays healthy within busy grace; stale heartbeat returns 503!
    class FakeAliveThread:
        def is_alive(self):
            return True

    lifecycle._thread = FakeAliveThread()  # type: ignore[assignment]
    lifecycle._started_once = True
    with lifecycle.jobs._connect() as db:
        db.execute(
            """UPDATE runtime_lifecycle
            SET last_status='running', last_cycle_started=?, last_heartbeat=?
            WHERE singleton=1""",
            (now[0], now[0]),
        )
    now[0] += 300.0  # > 180s stale threshold, but < 600s busy grace -> still 200!
    assert api.get("/api/health/ready").status_code == 200

    # Transition to idle with stale heartbeat -> 503 stalled!
    with lifecycle.jobs._connect() as db:
        db.execute("UPDATE runtime_lifecycle SET last_status='completed' WHERE singleton=1")
    r_stale = api.get("/api/health/ready")
    assert r_stale.status_code == 503
    assert r_stale.json()["scheduler"] == "stalled"

    # 7. Crashed scheduler thread (started_once=True, thread dead, stop not set) -> 503 crashed!
    class FakeDeadThread:
        def is_alive(self):
            return False

    lifecycle._thread = FakeDeadThread()  # type: ignore[assignment]
    lifecycle._stop_event = threading.Event()
    r_crash = api.get("/api/health/ready")
    assert r_crash.status_code == 503
    assert r_crash.json()["scheduler"] == "crashed"


def test_container_app_exposes_health_live_and_ready(tmp_path, monkeypatch):
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    monkeypatch.setenv("COMICFORGE_STATE_DIR", str(tmp_path / "state"))
    app = create_container_app(frontend=frontend, start_lifecycle=False)
    api = TestClient(app)
    assert api.get("/api/health/live").status_code == 200
    assert api.get("/api/health/ready").status_code == 200
