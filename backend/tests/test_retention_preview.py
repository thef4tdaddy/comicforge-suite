import os
import time
import zipfile

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.notifications.discord import DiscordNotifier
from comicforge.core.settings import (
    Integration,
    Library,
    RetentionSettings,
    RuntimeSettings,
    SettingsStore,
    SettingsUpdate,
    admin_token,
)
from comicforge.integrations.kavita import KavitaError
from comicforge.modules.audit.retention import ConfirmedRetentionMapping, RetentionService


class MockKavita:
    def __init__(self, *, keep_ids=None, chapters=None, fail_keep=False, fail_history=False):
        self.keep_ids = set(keep_ids or ())
        self.chapters = dict(chapters or {})
        self.fail_keep = fail_keep
        self.fail_history = fail_history

    def keep(self, list_id):
        if self.fail_keep:
            raise KavitaError("Keep list unavailable")
        return set(self.keep_ids)

    def inventory(self):
        return [{"series": {"id": 10}, "chapter": ch} for ch in self.chapters.values()]

    def history(self, series_id):
        if self.fail_history:
            raise KavitaError("History unavailable")
        return [{"seriesId": series_id, "pagesRead": 20, "timestamp": "2026-01-01T00:00:00Z"}]

    def restore(self, *args, **kwargs):
        raise AssertionError("Preview must never write reading progress")


def make_cbz(path, content=b"page one"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", content)
    old = time.time() - 600
    os.utime(path, (old, old))


def configure(settings: SettingsStore, root, *, mode="preview", keep_list_id=9, min_days=30):
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root))],
            "discord_enabled": True,
            "retention": RetentionSettings(
                mode=mode, minimum_age_days=min_days, keep_list_id=keep_list_id
            ),
            "kavita": Integration(
                url="http://kavita.invalid", enabled=True, confirmed_identity="user-1"
            ),
        }
    )
    settings.update(
        SettingsUpdate.model_validate(
            {
                "revision": snap["revision"],
                "settings": cfg.model_dump(),
                "secrets": {
                    "kavita_api_key": "kav-secret",
                    "discord_webhook": "https://discord.invalid/api/webhooks/1/tok",
                },
            }
        )
    )


def test_retention_preview_countdown_restart_keep_and_reimport_candidate(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "Series A" / "issue1.cbz"
    make_cbz(book)
    original_bytes = book.read_bytes()
    now = [1_700_000_000.0]
    state = tmp_path / "state"
    jobs = JobStore(state, clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, mode="preview", keep_list_id=9, min_days=30)

    kav = MockKavita(chapters={101: {"id": 101, "pages": 20, "pagesRead": 20}})
    notices = []

    class FakeNotifier(DiscordNotifier):
        def send(self, content: str, *, card=None) -> bool:
            notices.append((content, card))
            return True

    service = RetentionService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        notifier_factory=lambda u: FakeNotifier(state, u),
        clock=lambda: now[0],
    )
    mapping = ConfirmedRetentionMapping(
        library_id="comics",
        relative_path="Series A/issue1.cbz",
        kapowarr_volume_id=1,
        kapowarr_issue_id=2,
        kapowarr_file_id=3,
        comicvine_volume_id=123,
        comicvine_issue_id=9001,
        issue_number="1",
        kavita_series_id=10,
        kavita_chapter_id=101,
    )

    # First observation starts countdown + sends 1 preview notice.
    r1 = service.preview_cycle([mapping])
    assert r1.status == "completed" and len(r1.countdowns) == 1 and not r1.eligible_preview
    assert len(notices) == 1 and "Preview" in str(notices[0][1]["title"])

    # Restart after 31 days -> countdown survived restart and is eligible_preview (no deletion).
    now[0] += 31 * 86400
    restarted = RetentionService(
        JobStore(state, clock=lambda: now[0]),
        SettingsStore(JobStore(state, clock=lambda: now[0])),
        kavita_factory=lambda u, k: kav,
        notifier_factory=lambda u: FakeNotifier(state, u),
        clock=lambda: now[0],
    )
    r2 = restarted.preview_cycle([mapping])
    assert len(r2.eligible_preview) == 1
    assert book.is_file() and book.read_bytes() == original_bytes  # preview never deletes

    # Adding to Keep list cancels countdown safely.
    kav.keep_ids.add(101)
    r3 = restarted.preview_cycle([mapping])
    assert not r3.eligible_preview and r3.cancelled[0]["reason"] == "protected_by_keep_list"

    # Removing from Keep and marking unread identifies exact-match reimport candidate.
    kav.keep_ids.clear()
    kav.chapters[101] = {"id": 101, "pages": 20, "pagesRead": 0}
    r4 = restarted.preview_cycle([mapping])
    assert len(r4.reimport_candidates) == 1
    assert r4.reimport_candidates[0]["status"] == "reimport_candidate"


def test_retention_preview_fails_closed_on_keep_or_history_error_and_protects_api(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = root / "Series A" / "issue1.cbz"
    make_cbz(book)
    now = [1_700_000_000.0]
    state = tmp_path / "state"
    app = create_app(state_directory=state, clock=lambda: now[0])
    api = TestClient(app)

    # Unauthenticated access to retention report & reading history is blocked.
    assert api.get("/api/ops/retention").status_code == 401
    assert api.get("/api/ops/retention/history").status_code == 401

    ops = app.state.get_ops()
    configure(ops.settings, root, mode="preview")
    mapping = ConfirmedRetentionMapping(
        library_id="comics",
        relative_path="Series A/issue1.cbz",
        kapowarr_volume_id=1,
        kapowarr_issue_id=2,
        kapowarr_file_id=3,
        comicvine_volume_id=123,
        comicvine_issue_id=9001,
        issue_number="1",
        kavita_series_id=10,
        kavita_chapter_id=101,
    )

    # Keep list API failure fails closed.
    kav_bad_keep = MockKavita(
        chapters={101: {"id": 101, "pages": 20, "pagesRead": 20}}, fail_keep=True
    )
    s1 = RetentionService(ops.jobs, ops.settings, kavita_factory=lambda u, k: kav_bad_keep)
    assert s1.preview_cycle([mapping]).status == "failed"

    # History export failure blocks eligibility.
    kav_bad_hist = MockKavita(
        chapters={101: {"id": 101, "pages": 20, "pagesRead": 20}}, fail_history=True
    )
    s2 = RetentionService(ops.jobs, ops.settings, kavita_factory=lambda u, k: kav_bad_hist)
    res = s2.preview_cycle([mapping])
    assert res.status == "completed" and not res.countdowns and not res.eligible_preview

    # Authenticated export works.
    headers = {"Authorization": f"Bearer {admin_token(state)}"}
    assert api.get("/api/ops/retention", headers=headers).status_code == 200
    assert api.get("/api/ops/retention/history", headers=headers).status_code == 200

    # Unset keep_list_id MUST fail closed (never treated as empty set).
    configure(ops.settings, root, mode="preview", keep_list_id=None)
    s3 = RetentionService(ops.jobs, ops.settings, kavita_factory=lambda u, k: MockKavita())
    res_no_keep = s3.preview_cycle([mapping])
    assert res_no_keep.status == "failed" and res_no_keep.error == "keep_list_not_configured"
