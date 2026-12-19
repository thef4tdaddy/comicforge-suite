from fastapi.testclient import TestClient

from comicforge.api.container import create_container_app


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
