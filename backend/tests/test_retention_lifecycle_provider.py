"""End-to-end tests for production retention mapping resolution in app/container lifecycle (#91)."""

import os
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.api.container import create_container_app
from comicforge.core.settings import admin_token
from comicforge.integrations.kavita import KavitaError, ScanRequest


class MockKapowarr:
    def __init__(self, volumes: list[dict]):
        self.volumes = {v["id"]: v for v in volumes}
        self.monitored: dict[int, bool] = {}
        self.unmonitored: list[int] = []
        self.deleted: list[int] = []

    def list_volumes(self):
        return [{"id": vid} for vid in self.volumes]

    def get_volume(self, volume_id: int):
        return self.volumes[volume_id]

    def get_issue(self, issue_id: int):
        for vol in self.volumes.values():
            for iss in vol["issues"]:
                if iss["id"] == issue_id:
                    return {**iss, "monitored": self.monitored.get(issue_id, True)}
        raise KeyError(issue_id)

    def unmonitor_issue(self, issue_id: int, *, authorized: bool = False):
        assert authorized is True
        self.unmonitored.append(issue_id)
        self.monitored[issue_id] = False
        return {"ok": True}

    def delete_file(self, file_id: int, *, authorized: bool = False):
        assert authorized is True
        self.deleted.append(file_id)
        for vol in self.volumes.values():
            for iss in vol["issues"]:
                for f in list(iss["files"]):
                    if f["id"] == file_id:
                        iss["files"].remove(f)
                        if os.path.exists(f["filepath"]):
                            os.unlink(f["filepath"])
        return {"ok": True}

    def refresh_and_scan(self, volume_id: int):
        return {"ok": True}


class MockKavita:
    def __init__(self, *, fail_inventory: bool = False):
        self.fail_inventory = fail_inventory
        self.keep_ids: set[int] = set()
        self.inventory_entries: list[dict] = []
        self.scans: list[str] = []
        self.restored: list[tuple[int, int]] = []
        self.inventory_calls = 0

    def keep(self, list_id: int):
        return set(self.keep_ids)

    def inventory(self):
        self.inventory_calls += 1
        if self.fail_inventory:
            raise KavitaError("Kavita inventory unavailable")
        return list(self.inventory_entries)

    def chapter(self, chapter_id: int):
        for entry in self.inventory_entries:
            ch = entry["chapter"]
            if ch["id"] == chapter_id:
                return dict(ch)
        raise KavitaError("Chapter not found")

    def history(self, series_id: int):
        return [{"seriesId": series_id, "pagesRead": 20}]

    def request_folder_scan(self, folder, comics_root, kavita_comics_root):
        rel = Path(folder).resolve().relative_to(Path(comics_root).resolve())
        self.scans.append(str(Path(kavita_comics_root) / rel))
        return ScanRequest(http_status=202)

    def restore(self, series_id: int, chapter_id: int, *, authorized: bool = False):
        assert authorized is True
        self.restored.append((series_id, chapter_id))


def make_cbz(path: Path, payload: bytes = b"page one") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", payload)
    old = time.time() - 600
    os.utime(path, (old, old))
    return path


def _put_settings(api: TestClient, headers: dict, mutate, *, secrets: dict | None = None):
    snap = api.get("/api/settings", headers=headers).json()
    cfg = snap["settings"]
    mutate(cfg)
    body = {"revision": snap["revision"], "settings": cfg}
    if secrets:
        body["secrets"] = secrets
    res = api.put("/api/settings", headers=headers, json=body)
    assert res.status_code == 200, res.text


def test_container_app_retention_off_preview_write_and_restart_restore(tmp_path):
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    cbz = make_cbz(root / "Series A" / "issue1.cbz")

    now = [time.time() + 10]
    kap = MockKapowarr(
        [
            {
                "id": 1,
                "title": "Series A",
                "year": 2024,
                "comicvine_id": 123,
                "issues": [
                    {
                        "id": 10,
                        "issue_number": "1",
                        "comicvine_id": 9001,
                        "files": [{"id": 100, "filepath": str(cbz)}],
                    }
                ],
            }
        ]
    )
    kav = MockKavita()
    kav.inventory_entries = [
        {
            "series": {"id": 50},
            "chapter": {
                "id": 501,
                "pages": 20,
                "pagesRead": 20,
                "files": [{"filePath": "/kavita/comics/Series A/issue1.cbz"}],
            },
        }
    ]

    # Normal container app construction with NO retention_mappings_provider injection.
    app = create_container_app(
        frontend=frontend,
        state_directory=state,
        start_lifecycle=False,
        client_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        clock=lambda: now[0],
    )
    api = TestClient(app)
    lifecycle = app.state.get_lifecycle()
    headers = {"Authorization": f"Bearer {admin_token(state)}"}

    _put_settings(
        api,
        headers,
        lambda cfg: cfg.update(
            {
                "libraries": [{"id": "comics", "root": str(root), "kavita_root": "/kavita/comics"}],
                "settle_seconds": 0,
                "modules": {**cfg["modules"], "forgetag": True},
                "kapowarr": {
                    "url": "http://kapowarr.invalid",
                    "enabled": True,
                    "confirmed_identity": "kap-1",
                },
                "kavita": {
                    "url": "http://kavita.invalid",
                    "enabled": True,
                    "confirmed_identity": "kav-1",
                },
            }
        ),
        secrets={"kapowarr_api_key": "kap-key", "kavita_api_key": "kav-key"},
    )

    # 1. Retention is OFF by default -> zero Kavita inventory calls, healthy 200.
    r_off = lifecycle.run_cycle()
    assert r_off.status == "completed"
    assert r_off.retention_status == "off"
    assert kav.inventory_calls == 0
    assert api.get("/api/health/ready").json()["status"] == "ok"

    # Settle inventory and tag the file in write mode first so no pending tagging remains.
    _put_settings(api, headers, lambda cfg: cfg.update({"processing_mode": "write"}))
    lifecycle.run_cycle()
    lifecycle.run_cycle()
    cbz_tagged_bytes = cbz.read_bytes()

    # 2. Switch back to processing_mode=preview and enable retention preview.
    _put_settings(
        api,
        headers,
        lambda cfg: cfg.update(
            {
                "processing_mode": "preview",
                "retention": {**cfg["retention"], "mode": "preview", "keep_list_id": 9},
            }
        ),
    )
    r_prev1 = lifecycle.run_cycle()
    assert r_prev1.status == "completed"
    assert r_prev1.retention_status == "completed"
    assert kav.inventory_calls == 1

    # Advance past 30-day minimum age in preview mode -> still non-destructive!
    now[0] += 31 * 86400
    r_prev2 = lifecycle.run_cycle()
    assert r_prev2.status == "completed"
    assert r_prev2.retention_status == "completed"
    assert cbz.is_file()
    report = api.get("/api/ops/retention", headers=headers).json()
    assert report["last_run"]["status"] == "completed"
    assert report["candidates"][0]["status"] == "eligible_preview"
    assert api.get("/api/health/ready").json()["status"] == "ok"

    # 3. Retention write while processing_mode is preview -> skipped & degraded, never deletes!
    _put_settings(
        api,
        headers,
        lambda cfg: cfg.update({"retention": {**cfg["retention"], "mode": "write"}}),
    )
    r_skip = lifecycle.run_cycle()
    assert r_skip.status == "completed"
    assert r_skip.retention_status == "skipped"
    assert r_skip.retention_error == "processing_mode_is_preview"
    assert cbz.is_file()
    assert kap.deleted == []
    ready_skip = api.get("/api/health/ready")
    assert ready_skip.status_code == 200
    assert ready_skip.json()["status"] == "degraded"

    # 4. Explicitly authorize write mode -> unmonitors, verifies, deletes, delivers scan!
    _put_settings(api, headers, lambda cfg: cfg.update({"processing_mode": "write"}))
    r_write = lifecycle.run_cycle()
    assert r_write.status == "completed"
    assert r_write.retention_status == "completed"
    assert not cbz.exists()
    assert kap.unmonitored == [10]
    assert kap.deleted == [100]
    assert api.get("/api/health/ready").json()["status"] == "ok"

    # 5. Restart container app & reimport exact same CBZ unread -> exact-match restoration!
    cbz.write_bytes(cbz_tagged_bytes)
    old = now[0] - 600
    os.utime(cbz, (old, old))
    kap.volumes[1]["issues"][0]["files"] = [{"id": 102, "filepath": str(cbz)}]
    kav.inventory_entries = [
        {
            "series": {"id": 50},
            "chapter": {
                "id": 502,
                "pages": 20,
                "pagesRead": 0,
                "files": [{"filePath": "/kavita/comics/Series A/issue1.cbz"}],
            },
        }
    ]
    restarted = create_container_app(
        frontend=frontend,
        state_directory=state,
        start_lifecycle=False,
        client_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        clock=lambda: now[0],
    )
    restarted_lifecycle = restarted.state.get_lifecycle()
    restarted_lifecycle.run_cycle()  # settle reimported file
    r_restore = restarted_lifecycle.run_cycle()
    assert r_restore.status == "completed"
    assert r_restore.retention_status == "completed"
    assert kav.restored == [(50, 502)]
    assert cbz.is_file()


def test_ambiguous_missing_and_failing_mappings_fail_closed_and_surface_health(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    cbz_ok = make_cbz(root / "Series A" / "issue1.cbz")
    cbz_no_cv = make_cbz(root / "Series A" / "issue2.cbz", b"page two")
    cbz_multi_a = make_cbz(root / "Series A" / "issue3a.cbz", b"page three a")
    cbz_multi_b = make_cbz(root / "Series A" / "issue3b.cbz", b"page three b")
    cbz_unmapped = make_cbz(root / "Series A" / "issue4.cbz", b"page four")

    now = [time.time() + 10]
    kap = MockKapowarr(
        [
            {
                "id": 1,
                "title": "Series A",
                "year": 2024,
                "comicvine_id": 123,
                "issues": [
                    {
                        "id": 10,
                        "issue_number": "1",
                        "comicvine_id": 9001,
                        "files": [{"id": 100, "filepath": str(cbz_ok)}],
                    },
                    {
                        "id": 11,
                        "issue_number": "2",
                        "comicvine_id": None,  # missing ComicVine issue ID
                        "files": [{"id": 101, "filepath": str(cbz_no_cv)}],
                    },
                    {
                        "id": 12,
                        "issue_number": "3",
                        "comicvine_id": 9003,
                        "files": [
                            {"id": 102, "filepath": str(cbz_multi_a)},
                            {"id": 103, "filepath": str(cbz_multi_b)},
                        ],
                    },
                    {
                        "id": 13,
                        "issue_number": "4",
                        "comicvine_id": 9004,
                        "files": [{"id": 104, "filepath": str(cbz_unmapped)}],
                    },
                ],
            }
        ]
    )
    kav = MockKavita()
    kav.inventory_entries = [
        {
            "series": {"id": 50},
            "chapter": {
                "id": 501,
                "pages": 20,
                "pagesRead": 20,
                "files": [{"filePath": "/kavita/comics/Series A/issue1.cbz"}],
            },
        },
        {
            "series": {"id": 50},
            "chapter": {
                "id": 502,
                "pages": 20,
                "pagesRead": 20,
                "files": [{"filePath": "/kavita/comics/Series A/issue2.cbz"}],
            },
        },
        {
            "series": {"id": 50},
            "chapter": {
                "id": 503,
                "pages": 20,
                "pagesRead": 20,
                "files": [
                    {"filePath": "/kavita/comics/Series A/issue3a.cbz"},
                    {"filePath": "/kavita/comics/Series A/issue3b.cbz"},
                ],
            },
        },
        # issue4.cbz intentionally missing from Kavita inventory!
    ]

    app = create_app(
        state_directory=state,
        client_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        clock=lambda: now[0],
    )
    api = TestClient(app)
    lifecycle = app.state.get_lifecycle()
    headers = {"Authorization": f"Bearer {admin_token(state)}"}

    _put_settings(
        api,
        headers,
        lambda cfg: cfg.update(
            {
                "libraries": [{"id": "comics", "root": str(root), "kavita_root": "/kavita/comics"}],
                "settle_seconds": 0,
                "modules": {**cfg["modules"], "forgetag": True},
                "retention": {**cfg["retention"], "mode": "preview", "keep_list_id": 9},
                "kapowarr": {
                    "url": "http://kapowarr.invalid",
                    "enabled": True,
                    "confirmed_identity": "kap-1",
                },
                "kavita": {
                    "url": "http://kavita.invalid",
                    "enabled": True,
                    "confirmed_identity": "kav-1",
                },
            }
        ),
        secrets={"kapowarr_api_key": "kap-key", "kavita_api_key": "kav-key"},
    )

    # Settle & preview -> only issue1.cbz maps cleanly; others fail closed into review!
    lifecycle.run_cycle()
    res = lifecycle.run_cycle()
    assert res.status == "completed"
    assert res.retention_status == "review"

    report = api.get("/api/ops/retention", headers=headers).json()
    assert [c["relative_path"] for c in report["candidates"]] == ["Series A/issue1.cbz"]
    reasons = {item["reason"] for item in report["last_run"]["review"]}
    assert "missing_confirmed_identity" in reasons
    assert "issue_maps_to_multiple_files" in reasons
    assert "kavita_chapter_multiple_files" in reasons
    assert "missing_kavita_mapping" in reasons

    # /api/health/ready reports degraded (200) without leaking paths or series names!
    ready_deg = api.get("/api/health/ready")
    assert ready_deg.status_code == 200
    assert ready_deg.json()["status"] == "degraded"
    assert "Series A" not in ready_deg.text
    assert "issue2.cbz" not in ready_deg.text

    # Unconfirmed Kavita identity -> fails closed with HTTP 503 unhealthy!
    _put_settings(
        api,
        headers,
        lambda cfg: cfg.update({"kavita": {**cfg["kavita"], "confirmed_identity": None}}),
    )
    r_unconf = lifecycle.run_cycle()
    assert r_unconf.status == "failed"
    assert r_unconf.retention_status == "failed"
    assert r_unconf.retention_error == "kavita_identity_not_confirmed"
    assert api.get("/api/health/ready").status_code == 503
    assert api.get("/api/health").status_code == 503

    # Restore confirmed identity, simulate Kavita inventory outage -> fails closed 503!
    _put_settings(
        api,
        headers,
        lambda cfg: cfg.update({"kavita": {**cfg["kavita"], "confirmed_identity": "kav-1"}}),
    )
    kav.fail_inventory = True
    r_down = lifecycle.run_cycle()
    assert r_down.status == "failed"
    assert r_down.retention_status == "failed"
    assert r_down.retention_error == "kavita_data_unavailable"
    assert api.get("/api/health/ready").status_code == 503

    # All files untouched throughout!
    assert all(p.is_file() for p in (cbz_ok, cbz_no_cv, cbz_multi_a, cbz_multi_b, cbz_unmapped))
