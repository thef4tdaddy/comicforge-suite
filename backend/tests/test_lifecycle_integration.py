import os
import time
import zipfile

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core import archive
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.settings import admin_token
from comicforge.integrations.kavita import KavitaError, ScanRequest
from comicforge.modules.audit.retention import ConfirmedRetentionMapping


class MockKapowarr:
    def __init__(self, volumes):
        self.volumes = {v["id"]: v for v in volumes}
        self.refreshes = []
        self.unmonitored = []
        self.deleted = []
        self.monitored = True

    def list_volumes(self):
        return [{"id": vid} for vid in self.volumes]

    def get_volume(self, volume_id):
        return self.volumes[volume_id]

    def refresh_and_scan(self, volume_id):
        self.refreshes.append(volume_id)
        # Simulate Kapowarr discovering the converted .cbz file on refresh.
        vol = self.volumes.get(volume_id)
        if vol:
            for iss in vol["issues"]:
                for f in iss["files"]:
                    fp = f["filepath"]
                    if fp.endswith(".cbr") and os.path.exists(fp[:-4] + ".cbz"):
                        f["filepath"] = fp[:-4] + ".cbz"
        return {"ok": True}

    def unmonitor_issue(self, issue_id, *, authorized=False):
        assert authorized is True
        self.unmonitored.append(issue_id)
        self.monitored = False
        return {"ok": True}

    def get_issue(self, issue_id):
        for vol in self.volumes.values():
            for iss in vol["issues"]:
                if iss["id"] == issue_id:
                    return {**iss, "monitored": self.monitored}
        raise KeyError(issue_id)

    def delete_file(self, file_id, *, authorized=False):
        assert authorized is True
        self.deleted.append(file_id)
        for vol in self.volumes.values():
            for iss in vol["issues"]:
                for f in list(iss["files"]):
                    if f["id"] == file_id:
                        iss["files"].remove(f)
                        p = f["filepath"]
                        if os.path.exists(p):
                            os.unlink(p)
        return {"ok": True}


class MockKavita:
    def __init__(self, *, fail_scan=False):
        self.fail_scan = fail_scan
        self.scans = []
        self.keep_ids = set()
        self.chapters = {}
        self.restored = []

    def request_folder_scan(self, folder, comics_root, kavita_comics_root):
        if self.fail_scan:
            raise KavitaError("Kavita down", retryable=True)
        rel = folder.resolve().relative_to(comics_root.resolve())
        self.scans.append(str(kavita_comics_root / rel))
        return ScanRequest(http_status=202)

    def keep(self, list_id):
        return set(self.keep_ids)

    def inventory(self):
        return [{"series": {"id": 10}, "chapter": ch} for ch in self.chapters.values()]

    def chapter(self, chapter_id):
        return dict(self.chapters[chapter_id])

    def history(self, series_id):
        return [{"seriesId": series_id, "pagesRead": 20}]

    def restore(self, series_id, chapter_id, *, authorized=False):
        assert authorized is True
        self.restored.append((series_id, chapter_id))


def make_archive(path, *, cbr=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
    if cbr:
        target = path.with_suffix(".cbr")
        path.rename(target)
        path = target
    old = time.time() - 600
    os.utime(path, (old, old))
    return path


def test_full_lifecycle_preview_write_delivery_retry_retention_and_discord(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    cbz = make_archive(root / "Series A" / "issue1.cbz")
    cbr = make_archive(root / "Series A" / "issue2.zip", cbr=True)
    cbz_before = cbz.read_bytes()
    cbr_before = cbr.read_bytes()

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
                    },
                    {
                        "id": 11,
                        "issue_number": "2",
                        "comicvine_id": 9002,
                        "files": [{"id": 101, "filepath": str(cbr)}],
                    },
                ],
            }
        ]
    )
    kav = MockKavita(fail_scan=True)
    notices = []

    class FakeNotifier(DiscordNotifier):
        def send(self, content: str, *, card=None) -> bool:
            notices.append((content, card))
            return True

    ret_mappings: list[ConfirmedRetentionMapping] = []
    app = create_app(
        state_directory=state,
        client_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        notifier_factory=lambda u: FakeNotifier(state, u),
        retention_mappings_provider=lambda: list(ret_mappings),
        clock=lambda: now[0],
    )
    api = TestClient(app)
    lifecycle = app.state.get_lifecycle()
    headers = {"Authorization": f"Bearer {admin_token(state)}"}

    # Configure PREVIEW mode first via PUT /api/settings -> verifies settings wake!
    snap = api.get("/api/settings", headers=headers).json()
    cfg = snap["settings"]
    cfg["libraries"] = [{"id": "comics", "root": str(root), "kavita_root": "/kavita/comics"}]
    cfg["settle_seconds"] = 0
    cfg["modules"]["forgetag"] = True
    cfg["discord_enabled"] = True
    cfg["kapowarr"] = {
        "url": "http://kapowarr.invalid",
        "enabled": True,
        "confirmed_identity": "kap-1",
    }
    cfg["kavita"] = {
        "url": "http://kavita.invalid",
        "enabled": True,
        "confirmed_identity": "kav-1",
    }
    res = api.put(
        "/api/settings",
        headers=headers,
        json={
            "revision": snap["revision"],
            "settings": cfg,
            "secrets": {
                "kapowarr_api_key": "kap-secret",
                "kavita_api_key": "kav-secret",
                "discord_webhook": "https://discord.invalid/api/webhooks/1/tok",
                "webhook_token": "w" * 32,
            },
        },
    )
    assert res.status_code == 200
    assert lifecycle._wake_event.is_set()

    # Keep a queued flow job to verify isolation!
    flow_job = lifecycle.jobs.enqueue("comics", "Series A/issue1.cbz", "flow", {"flow": {}})

    # Two cycles in preview mode: settles then previews, ZERO mutations or external calls!
    lifecycle.run_cycle()
    lifecycle.run_cycle()
    assert cbz.read_bytes() == cbz_before
    assert cbr.read_bytes() == cbr_before
    assert kap.refreshes == [] and kav.scans == []
    assert notices == []
    assert lifecycle.jobs.get(flow_job.id).status == "queued"

    # Switch to explicit WRITE mode + CBR conversion via PUT /api/settings!
    snap2 = api.get("/api/settings", headers=headers).json()
    cfg2 = snap2["settings"]
    cfg2["processing_mode"] = "write"
    cfg2["convert_cbr"] = True
    cfg2["remove_cbr_source"] = False
    assert (
        api.put(
            "/api/settings",
            headers=headers,
            json={"revision": snap2["revision"], "settings": cfg2},
        ).status_code
        == 200
    )

    # Run cycle in write mode: tags CBZ, converts CBR, delivers Kapowarr refresh,
    # Kavita scan fails (fail_scan=True) -> schedules delivery retry & emits Discord notice!
    lifecycle.record_webhook_event("w" * 32)
    write_res = lifecycle.run_cycle()
    assert write_res.status == "completed"
    assert write_res.delay_reason == "delivery_retry"
    assert archive.inspect_archive(cbz, root).tags["Series"] == "Series A [CV-123]"
    assert cbr.with_suffix(".cbz").is_file() and cbr.is_file()  # remove_cbr_source=False
    assert kap.refreshes == [1]
    assert kav.scans == []
    assert len(notices) == 1 and "changes completed (write)" in notices[0][0]
    assert lifecycle.jobs.get(flow_job.id).status == "queued"  # flow isolated!

    # Simulate restart + Kavita recovery -> retries scan WITHOUT rewriting verified CBZ!
    cbz_tagged_bytes = cbz.read_bytes()
    kav.fail_scan = False
    now[0] += 400.0
    restarted_app = create_app(
        state_directory=state,
        client_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        notifier_factory=lambda u: FakeNotifier(state, u),
        retention_mappings_provider=lambda: list(ret_mappings),
        clock=lambda: now[0],
    )
    restarted_lifecycle = restarted_app.state.get_lifecycle()
    # First cycle after write observes the newly written/converted files as settling
    # (quiet-folder gating defers Kavita scan until settled); second cycle delivers!
    restarted_lifecycle.run_cycle()
    assert kav.scans == []
    restarted_lifecycle.run_cycle()
    assert kav.scans == ["/kavita/comics/Series A"]
    assert cbz.read_bytes() == cbz_tagged_bytes

    # Clear the unrelated flow job so retention sees no pending work on issue1.cbz.
    restarted_lifecycle.jobs.cancel(flow_job.id)

    # Opt-in retention preview cannot delete; retention write deletes with #81 guards!
    kav.chapters[501] = {"id": 501, "pages": 20, "pagesRead": 20}
    ret_mappings.append(
        ConfirmedRetentionMapping(
            library_id="comics",
            relative_path="Series A/issue1.cbz",
            kapowarr_volume_id=1,
            kapowarr_issue_id=10,
            kapowarr_file_id=100,
            comicvine_volume_id=123,
            comicvine_issue_id=9001,
            issue_number="1",
            kavita_series_id=10,
            kavita_chapter_id=501,
        )
    )
    snap3 = api.get("/api/settings", headers=headers).json()
    cfg3 = snap3["settings"]
    cfg3["retention"]["mode"] = "preview"
    cfg3["retention"]["keep_list_id"] = 9
    assert (
        api.put(
            "/api/settings",
            headers=headers,
            json={"revision": snap3["revision"], "settings": cfg3},
        ).status_code
        == 200
    )
    restarted_lifecycle.run_cycle()
    now[0] += 31 * 86400
    restarted_lifecycle.run_cycle()
    assert cbz.is_file()  # retention preview cannot delete

    # Enable retention write mode -> deletes with full verification!
    snap4 = api.get("/api/settings", headers=headers).json()
    cfg4 = snap4["settings"]
    cfg4["retention"]["mode"] = "write"
    assert (
        api.put(
            "/api/settings",
            headers=headers,
            json={"revision": snap4["revision"], "settings": cfg4},
        ).status_code
        == 200
    )
    restarted_lifecycle.run_cycle()
    assert not cbz.exists()
    assert kap.unmonitored == [10] and kap.deleted == [100]
