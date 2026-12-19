import os
import time
import zipfile

import pytest

from comicforge.core.jobs import JobStore
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.settings import (
    Integration,
    Library,
    RetentionSettings,
    RuntimeSettings,
    SettingsStore,
    SettingsUpdate,
)
from comicforge.integrations.delivery import ExternalDeliveryService
from comicforge.integrations.kapowarr import KapowarrAPIError
from comicforge.modules.audit.retention import ConfirmedRetentionMapping, RetentionService


class MockKapowarr:
    def __init__(self, *, fail_delete=False):
        self.fail_delete = fail_delete
        self.unmonitored = []
        self.deleted = []

    def unmonitor_issue(self, issue_id, *, authorized=False):
        assert authorized is True
        self.unmonitored.append(issue_id)
        return {"ok": True}

    def delete_file(self, file_id, *, authorized=False):
        assert authorized is True
        if self.fail_delete:
            raise KapowarrAPIError("Kapowarr HTTP 500")
        self.deleted.append(file_id)
        return {"ok": True}


class MockKavita:
    def __init__(self, *, keep_ids=None, chapters=None):
        self.keep_ids = set(keep_ids or ())
        self.chapters = dict(chapters or {})
        self.restored = []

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


def make_cbz(path, content=b"page one"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", content)
    old = time.time() - 600
    os.utime(path, (old, old))


def configure(
    settings: SettingsStore,
    root,
    *,
    processing_mode="write",
    retention_mode="write",
    kavita_identity="user-1",
    min_days=30,
):
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root), kavita_root="/kavita/comics")],
            "processing_mode": processing_mode,
            "discord_enabled": True,
            "retention": RetentionSettings(
                mode=retention_mode, minimum_age_days=min_days, keep_list_id=9
            ),
            "kapowarr": Integration(
                url="http://kapowarr.invalid", enabled=True, confirmed_identity="kap-1"
            ),
            "kavita": Integration(
                url="http://kavita.invalid", enabled=True, confirmed_identity=kavita_identity
            ),
        }
    )
    settings.update(
        SettingsUpdate.model_validate(
            {
                "revision": snap["revision"],
                "settings": cfg.model_dump(),
                "secrets": {
                    "kapowarr_api_key": "kap-secret",
                    "kavita_api_key": "kav-secret",
                    "discord_webhook": "https://discord.invalid/api/webhooks/1/tok",
                },
            }
        )
    )


def _mapping():
    return ConfirmedRetentionMapping(
        library_id="comics",
        relative_path="Series A/issue1.cbz",
        kapowarr_volume_id=1,
        kapowarr_issue_id=2,
        kapowarr_file_id=3,
        comicvine_volume_id=123,
        issue_number="1",
        kavita_series_id=10,
        kavita_chapter_id=101,
    )


def test_retention_write_gates_verified_deletion_and_exact_match_restoration(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "Series A" / "issue1.cbz"
    make_cbz(book)
    now = [1_700_000_000.0]
    state = tmp_path / "state"
    jobs = JobStore(state, clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, processing_mode="preview", retention_mode="write")

    kap = MockKapowarr()
    kav = MockKavita(chapters={101: {"id": 101, "pages": 20, "pagesRead": 20}})
    deliveries = ExternalDeliveryService(jobs, settings, clock=lambda: now[0])
    notices = []

    class FakeNotifier(DiscordNotifier):
        def send(self, content: str, *, card=None) -> bool:
            notices.append((content, card))
            return True

    service = RetentionService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        kapowarr_factory=lambda u, k: kap,
        deliveries=deliveries,
        notifier_factory=lambda u: FakeNotifier(state, u),
        clock=lambda: now[0],
    )
    m = _mapping()

    # Refuses write_cycle without BOTH processing_mode=write and authorized=True.
    with pytest.raises(PermissionError):
        service.write_cycle([m], authorized=True)
    configure(settings, root, processing_mode="write", retention_mode="write")
    with pytest.raises(PermissionError):
        service.write_cycle([m], authorized=False)

    # Start countdown, then advance 31 days -> verified unmonitor + delete + Kavita scan queued!
    service.preview_cycle([m])
    now[0] += 31 * 86400
    res = service.write_cycle([m], authorized=True)
    assert res.status == "completed" and len(res.deleted) == 1
    assert kap.unmonitored == [2] and kap.deleted == [3]
    assert res.deleted[0]["kavita_delivery_id"] is not None
    assert any("deleted" in n[0] for n in notices)

    # Simulate reimport with partial reread progress -> preserved, NOT overwritten!
    kav.chapters[101] = {"id": 101, "pages": 20, "pagesRead": 5}
    partial = service.write_cycle([m], authorized=True)
    assert len(partial.preserved_partial_reread) == 1
    assert kav.restored == []

    # Simulate fresh unread exact-match reimport -> restored once!
    kav.chapters[101] = {"id": 101, "pages": 20, "pagesRead": 0}
    restored = service.write_cycle([m], authorized=True)
    assert len(restored.restored) == 1
    assert kav.restored == [(10, 101)]
    assert any("restored" in n[0] for n in notices)

    # Cross-account scope holds for review instead of restoring.
    configure(settings, root, processing_mode="write", retention_mode="write", kavita_identity="u2")
    cross = service.write_cycle([m], authorized=True)
    assert any(r["reason"] == "cross_account_restore_hold" for r in cross.review)
    assert kav.restored == [(10, 101)]


def test_interrupted_deletion_holds_for_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    make_cbz(root / "Series A" / "issue1.cbz")
    now = [1_700_000_000.0]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, processing_mode="write", retention_mode="write")

    kap = MockKapowarr(fail_delete=True)
    kav = MockKavita(chapters={101: {"id": 101, "pages": 20, "pagesRead": 20}})
    service = RetentionService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        kapowarr_factory=lambda u, k: kap,
        clock=lambda: now[0],
    )
    m = _mapping()
    service.preview_cycle([m])
    now[0] += 31 * 86400
    res = service.write_cycle([m], authorized=True)
    assert not res.deleted
    assert res.review[0]["reason"] == "uncertain_deletion"
