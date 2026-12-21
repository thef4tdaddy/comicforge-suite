import json

from fastapi.testclient import TestClient

from comicforge.api.container import create_container_app
from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore
from comicforge.migration.importer import LegacyLibraryMapping, LegacyMigrationImporter


def test_container_serves_frontend_and_api(tmp_path):
    (tmp_path / "index.html").write_text("<h1>ComicForge</h1>")
    (tmp_path / "settings.html").write_text("<h1>Settings</h1>")
    (tmp_path / "app.js").write_text("console.log('app')")
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "unknown.html").write_text("not an API response")
    client = TestClient(create_container_app(tmp_path))
    assert "ComicForge" in client.get("/").text
    assert "Settings" in client.get("/settings").text
    assert "console.log" in client.get("/app.js").text
    assert client.get("/api/health").json() == {"status": "ok"}
    assert client.get("/api/unknown").status_code == 404
    assert client.get("/unknown").status_code == 404


def test_container_permits_setup_after_verified_migration_with_disabled_scheduler(tmp_path):
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "index.html").write_text("<h1>ComicForge</h1>")
    (frontend / "settings.html").write_text("<h1>Settings</h1>")
    state = tmp_path / "state"
    lib_root = tmp_path / "comics"
    lib_root.mkdir()
    state_file = tmp_path / "legacy-state.json"
    state_file.write_text(
        json.dumps(
            {
                "files": {},
                "pending_refresh": [42],
                "pending_folders": [],
                "pending_scan": False,
            }
        ),
        encoding="utf-8",
    )

    jobs = JobStore(state)
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)
    res = importer.import_legacy(
        state_file, {}, LegacyLibraryMapping(library_id="comics", comicforge_root=lib_root)
    )
    assert res.verification.overall_status == "verified"

    app = create_container_app(frontend=frontend, state_directory=state, start_lifecycle=False)
    app.state.get_lifecycle().run_cycle()  # disabled scheduler (no API key yet)
    client = TestClient(app)

    ready = client.get("/api/health/ready")
    assert ready.status_code == 200
    assert ready.json() == {
        "status": "degraded",
        "ready": True,
        "storage": "ok",
        "scheduler": "disabled",
        "cycle_status": "disabled",
    }
    assert client.get("/api/version").status_code == 200
    assert client.get("/settings").status_code == 200


def test_version_exposes_published_build_identity(tmp_path, monkeypatch):
    from comicforge.api.app import create_app

    revision = "a" * 64
    monkeypatch.setenv("COMICFORGE_BUILD_CHANNEL", "preview")
    monkeypatch.setenv("COMICFORGE_BUILD_REVISION", revision)
    response = TestClient(create_app(state_directory=tmp_path)).get("/api/version")
    assert response.status_code == 200
    build = response.json()
    assert build["name"] == "ComicForge" and build["version"]
    assert build["channel"] == "preview"
    assert build["revision"] == revision
