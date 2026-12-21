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
    def __init__(
        self,
        book_path,
        *,
        fail_delete=False,
        actually_unlink=True,
        keep_monitored=False,
    ):
        self.book_path = book_path
        self.fail_delete = fail_delete
        self.actually_unlink = actually_unlink
        self.keep_monitored = keep_monitored
        self.monitored = True
        self.files = [{"id": 3, "filepath": str(book_path)}]
        self.unmonitored = []
        self.deleted = []

    def unmonitor_issue(self, issue_id, *, authorized=False):
        assert authorized is True
        self.unmonitored.append(issue_id)
        if not self.keep_monitored:
            self.monitored = False
        return {"ok": True}

    def get_issue(self, issue_id):
        return {
            "id": issue_id,
            "issue_number": "1",
            "comicvine_id": 9001,
            "monitored": self.monitored,
            "files": list(self.files),
        }

    def delete_file(self, file_id, *, authorized=False):
        assert authorized is True
        if self.fail_delete:
            raise KapowarrAPIError("Kapowarr HTTP 500")
        self.deleted.append(file_id)
        if self.actually_unlink:
            self.files = [f for f in self.files if f["id"] != file_id]
            if self.book_path.exists():
                self.book_path.unlink()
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
    keep_list_id=9,
    min_days=30,
):
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root), kavita_root="/kavita/comics")],
            "processing_mode": processing_mode,
            "discord_enabled": True,
            "retention": RetentionSettings(
                mode=retention_mode, minimum_age_days=min_days, keep_list_id=keep_list_id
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


def _mapping(*, cv_issue_id=9001, rel="Series A/issue1.cbz"):
    return ConfirmedRetentionMapping(
        library_id="comics",
        relative_path=rel,
        kapowarr_volume_id=1,
        kapowarr_issue_id=2,
        kapowarr_file_id=3,
        comicvine_volume_id=123,
        comicvine_issue_id=cv_issue_id,
        issue_number="1",
        kavita_series_id=10,
        kavita_chapter_id=101,
    )


def test_retention_write_gates_verified_deletion_and_exact_cv_issue_restoration(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "Series A" / "issue1.cbz"
    make_cbz(book)
    original_bytes = book.read_bytes()
    now = [1_700_000_000.0]
    state = tmp_path / "state"
    jobs = JobStore(state, clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, processing_mode="preview", retention_mode="write")

    kap = MockKapowarr(book)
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

    with pytest.raises(PermissionError):
        service.write_cycle([m], authorized=True)
    configure(settings, root, processing_mode="write", retention_mode="write")
    with pytest.raises(PermissionError):
        service.write_cycle([m], authorized=False)

    # Countdown -> 31 days -> verified unmonitor + post-unmonitor check + delete + absence proof!
    service.preview_cycle([m])
    now[0] += 31 * 86400
    res = service.write_cycle([m], authorized=True)
    assert res.status == "completed" and len(res.deleted) == 1
    assert not book.exists()
    assert kap.unmonitored == [2] and kap.deleted == [3]
    assert res.deleted[0]["kavita_delivery_id"] is not None

    # Reimport exact same bytes!
    book.write_bytes(original_bytes)

    # Different ComicVine issue ID (even same issue_number + SHA-256) MUST NOT restore!
    kav.chapters[101] = {"id": 101, "pages": 20, "pagesRead": 0}
    wrong_cv = service.write_cycle([_mapping(cv_issue_id=9999)], authorized=True)
    assert not wrong_cv.restored and kav.restored == []

    # Partial reread progress -> preserved, NOT overwritten!
    kav.chapters[101] = {"id": 101, "pages": 20, "pagesRead": 5}
    partial = service.write_cycle([m], authorized=True)
    assert len(partial.preserved_partial_reread) == 1 and kav.restored == []

    # Exact CV volume + CV issue + SHA-256 + account scope -> restored once!
    kav.chapters[101] = {"id": 101, "pages": 20, "pagesRead": 0}
    restored = service.write_cycle([m], authorized=True)
    assert len(restored.restored) == 1 and kav.restored == [(10, 101)]

    # Cross-account scope holds for review instead of restoring.
    configure(settings, root, processing_mode="write", retention_mode="write", kavita_identity="u2")
    cross = service.write_cycle([m], authorized=True)
    assert any(r["reason"] == "cross_account_restore_hold" for r in cross.review)
    assert kav.restored == [(10, 101)]


def test_deletion_safety_gates_absence_unmonitor_symlink_and_duplicates(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "Series A" / "issue1.cbz"
    make_cbz(book)
    now = [1_700_000_000.0]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, processing_mode="write", retention_mode="write")

    kav = MockKavita(chapters={101: {"id": 101, "pages": 20, "pagesRead": 20}})
    m = _mapping()

    # 1. Duplicate mappings are held for review and never deleted.
    kap_dup = MockKapowarr(book)
    svc_dup = RetentionService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        kapowarr_factory=lambda u, k: kap_dup,
        clock=lambda: now[0],
    )
    dup_res = svc_dup.write_cycle([m, m], authorized=True)
    assert not dup_res.deleted and any(r["reason"] == "duplicate_mapping" for r in dup_res.review)

    # 2. If Kapowarr still shows monitored=True after unmonitor -> hold for review, do NOT delete!
    svc_dup.preview_cycle([m])
    now[0] += 31 * 86400
    kap_mon = MockKapowarr(book, keep_monitored=True)
    svc_mon = RetentionService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        kapowarr_factory=lambda u, k: kap_mon,
        clock=lambda: now[0],
    )
    mon_res = svc_mon.write_cycle([m], authorized=True)
    assert not mon_res.deleted and kap_mon.deleted == []
    assert mon_res.review[0]["reason"] == "kapowarr_mapping_changed_after_unmonitor"

    # 3. If delete_file returns 200 but file still exists -> deletion_not_verified review hold!
    kap_ghost = MockKapowarr(book, actually_unlink=False)
    svc_ghost = RetentionService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        kapowarr_factory=lambda u, k: kap_ghost,
        clock=lambda: now[0],
    )
    svc_ghost.preview_cycle([m])
    now[0] += 31 * 86400
    ghost_res = svc_ghost.write_cycle([m], authorized=True)
    assert not ghost_res.deleted
    assert ghost_res.review[0]["reason"] == "deletion_not_verified"

    # 4. Symlink inside library is rejected BEFORE resolve().
    outside = tmp_path / "outside.cbz"
    make_cbz(outside)
    link = root / "Series A" / "linked.cbz"
    link.symlink_to(outside)
    link_map = _mapping(rel="Series A/linked.cbz")
    assert svc_ghost.preview_cycle([link_map]).countdowns == ()


@pytest.mark.parametrize("boundary", ["unmonitor", "delete", "restore"])
def test_retention_rechecks_credentials_at_each_mutation(tmp_path, monkeypatch, boundary):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "Series A" / "issue1.cbz"
    make_cbz(book)
    original = book.read_bytes()
    now = [1_700_000_000.0]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root)
    kap = MockKapowarr(book)
    kav = MockKavita(chapters={101: {"id": 101, "pages": 20, "pagesRead": 20}})
    service = RetentionService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        kapowarr_factory=lambda u, k: kap,
        clock=lambda: now[0],
    )
    monkeypatch.setattr(DiscordNotifier, "send", lambda *args, **kwargs: True)
    mapping = _mapping()
    service.preview_cycle([mapping])
    now[0] += 31 * 86400
    if boundary == "restore":
        assert service.write_cycle([mapping], authorized=True).deleted
        book.write_bytes(original)
        kav.chapters[101]["pagesRead"] = 0

    # Inject the change only after the internal preview has completed.
    preview = service.preview_cycle
    armed = False

    def preview_then_arm(*args, **kwargs):
        nonlocal armed
        result = preview(*args, **kwargs)
        armed = True
        return result

    monkeypatch.setattr(service, "preview_cycle", preview_then_arm)
    keep = kav.keep
    chapter = kav.chapter

    def changed_keep(list_id):
        if armed and (
            (boundary == "unmonitor" and kap.monitored)
            or (boundary == "delete" and not kap.monitored)
        ):
            settings.set_secret("kapowarr_api_key", "rotated-key")
        return keep(list_id)

    def changed_chapter(chapter_id):
        if armed and boundary == "restore":
            settings.set_secret("kavita_api_key", "rotated-key")
        return chapter(chapter_id)

    monkeypatch.setattr(kav, "keep", changed_keep)
    monkeypatch.setattr(kav, "chapter", changed_chapter)
    report = service.write_cycle([mapping], authorized=True)
    assert report.status == "completed"
    assert not report.deleted and not report.restored
    assert book.read_bytes() == original
    assert not kav.restored
    if boundary == "unmonitor":
        assert not kap.unmonitored and not kap.deleted
    elif boundary == "delete":
        assert kap.unmonitored == [2] and not kap.deleted
    assert any("settings_changed_before_delete" in row["reason"] for row in report.review)
