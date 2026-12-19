import os
import time
import zipfile

import pytest

from comicforge.core.jobs import JobStore
from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate
from comicforge.integrations.delivery import ExternalDeliveryService
from comicforge.integrations.kapowarr import KapowarrAPIError
from comicforge.integrations.kavita import KavitaError, ScanRequest
from comicforge.modules.tag.jobs import ForgeTagJobService

CONFIRMATION = {
    "title": "Series A",
    "year": 2024,
    "comicvine_id": 123,
    "issue_number": "1",
}


class MockKapowarr:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.refreshes = []

    def refresh_and_scan(self, volume_id):
        if self.fail:
            raise KapowarrAPIError("Kapowarr HTTP 503")
        self.refreshes.append(volume_id)
        return {"id": 99}


class MockKavita:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.scans = []

    def request_folder_scan(self, folder, comics_root, kavita_comics_root):
        if self.fail:
            raise KavitaError("Kavita API unavailable", retryable=True)
        rel = folder.resolve().relative_to(comics_root.resolve())
        self.scans.append(str(kavita_comics_root / rel))
        return ScanRequest(http_status=202)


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


def configure(
    settings: SettingsStore,
    root,
    *,
    mode="write",
    convert_cbr=True,
    remove_cbr_source=False,
    kapowarr_enabled=True,
    kapowarr_url="http://kapowarr.invalid",
    kapowarr_identity="kap-acct-1",
    kavita_enabled=True,
    kavita_url="http://kavita.invalid",
    kavita_identity="kav-acct-1",
    kavita_root="/kavita/comics",
):
    snap = settings.snapshot()
    config = RuntimeSettings.model_validate(snap["settings"])
    config = config.model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root), kavita_root=kavita_root)],
            "processing_mode": mode,
            "convert_cbr": convert_cbr,
            "remove_cbr_source": remove_cbr_source,
            "kapowarr": config.kapowarr.model_copy(
                update={
                    "url": kapowarr_url,
                    "enabled": kapowarr_enabled,
                    "confirmed_identity": kapowarr_identity,
                }
            ),
            "kavita": config.kavita.model_copy(
                update={
                    "url": kavita_url,
                    "enabled": kavita_enabled,
                    "confirmed_identity": kavita_identity,
                }
            ),
        }
    )
    settings.update(
        SettingsUpdate.model_validate(
            {
                "revision": snap["revision"],
                "settings": config.model_dump(),
                "secrets": {
                    "kapowarr_api_key": "kap-secret",
                    "kavita_api_key": "kav-secret",
                },
            }
        )
    )


def test_simulated_cbr_import_delivers_kapowarr_refresh_and_kavita_scan(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    cbr = make_archive(root / "Series A" / "issue1.zip", cbr=True)
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, convert_cbr=True, remove_cbr_source=True)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=True)

    kap = MockKapowarr()
    kav = MockKavita()
    delivery = ExternalDeliveryService(
        jobs,
        settings,
        kapowarr_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        clock=lambda: now[0],
    )

    tag_service = ForgeTagJobService(jobs, settings)
    job = tag_service.enqueue_confirmed("comics", "Series A/issue1.cbr", CONFIRMATION)
    # Persist intents BEFORE publication.
    kap_intent = delivery.record_intent("kapowarr_refresh", "comics", "42", job_id=job.id)
    kav_intent = delivery.record_intent("kavita_scan", "comics", "Series A", job_id=job.id)
    assert kap_intent.state == "pending_verification"
    assert kav_intent.state == "pending_verification"

    # Before write verification, nothing is delivered.
    assert delivery.deliver_pending().accepted == ()

    # Run verified CBR conversion.
    with jobs.worker() as worker:
        finished = worker.run_one(tag_service.handlers())
    assert finished.status == "completed" and finished.result["action"] == "converted"
    assert not cbr.exists() and cbr.with_suffix(".cbz").is_file()

    # Now delivery syncs from publication_events and delivers both.
    report = delivery.deliver_pending()
    assert set(report.accepted) == {kap_intent.id, kav_intent.id}
    assert kap.refreshes == [42]
    assert kav.scans == ["/kavita/comics/Series A"]
    assert all(r.state == "accepted" for r in delivery.list_deliveries())

    # Masked connection status never exposes secrets.
    status = delivery.connection_status()
    assert "kap-secret" not in str(status) and "kav-secret" not in str(status)
    assert status["kapowarr"]["accepted"] == 1
    assert status["kavita"]["accepted"] == 1


def test_deduplication_folder_blocking_and_root_refusal(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    make_archive(root / "Series A" / "issue1.cbz")
    make_archive(root / "Series A" / "issue2.cbz")
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root)

    kav = MockKavita()
    delivery = ExternalDeliveryService(
        jobs, settings, kavita_factory=lambda u, k: kav, clock=lambda: now[0]
    )

    # Refuse root or escaping folder scans.
    for bad in ("", ".", "../outside", "/etc"):
        with pytest.raises(ValueError):
            delivery.record_intent("kavita_scan", "comics", bad)

    # Deduplicate two intents for the same folder.
    first = delivery.record_intent("kavita_scan", "comics", "Series A", job_id="job-1")
    second = delivery.record_intent("kavita_scan", "comics", "Series A", job_id="job-2")
    assert first.id == second.id
    delivery.confirm_outcome("job-1", verified_action="written")

    # First scan leaves files in 'settling' -> Kavita folder scan is blocked/deferred!
    jobs.scan_library("comics", settle=0)
    deferred = delivery.deliver_pending()
    assert deferred.deferred == (first.id,)
    assert kav.scans == []

    # Second scan settles files -> ONE Kavita folder scan is delivered!
    jobs.scan_library("comics", settle=0, inspect=False)
    delivered = delivery.deliver_pending()
    assert delivered.accepted == (first.id,)
    assert kav.scans == ["/kavita/comics/Series A"]


def test_restart_backoff_repeated_failure_and_manual_retry(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    book = make_archive(root / "Series A" / "issue1.cbz")
    before_bytes = book.read_bytes()
    now = [time.time() + 10]
    state = tmp_path / "state"
    jobs = JobStore(state, clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=False)

    kap = MockKapowarr(fail=True)
    delivery = ExternalDeliveryService(
        jobs,
        settings,
        kapowarr_factory=lambda u, k: kap,
        clock=lambda: now[0],
        base_backoff=60.0,
        max_attempts=2,
    )
    intent = delivery.record_intent("kapowarr_refresh", "comics", "7", job_id="job-conv")
    delivery.confirm_outcome("job-conv", verified_action="converted")

    # Attempt 1 fails -> retried with backoff.
    r1 = delivery.deliver_pending()
    assert r1.retried == (intent.id,)
    assert delivery.deliver_pending().retried == ()  # respects backoff

    # Simulate process restart on same SQLite DB; advance clock past backoff.
    now[0] += 65.0
    restarted = ExternalDeliveryService(
        JobStore(state, clock=lambda: now[0]),
        SettingsStore(JobStore(state, clock=lambda: now[0])),
        kapowarr_factory=lambda u, k: kap,
        clock=lambda: now[0],
        base_backoff=60.0,
        max_attempts=2,
    )
    r2 = restarted.deliver_pending()
    assert r2.failed == (intent.id,)
    assert book.read_bytes() == before_bytes  # verified archive never rewritten

    # Service recovers -> manual retry succeeds.
    kap.fail = False
    restarted.retry(intent.id)
    r3 = restarted.deliver_pending()
    assert r3.accepted == (intent.id,)
    assert kap.refreshes == [7]


def test_preview_mode_disabled_adapter_and_account_change_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    make_archive(root / "Series A" / "issue1.cbz")
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root, mode="preview")

    kap = MockKapowarr()
    kav = MockKavita()
    delivery = ExternalDeliveryService(
        jobs,
        settings,
        kapowarr_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        clock=lambda: now[0],
    )
    with pytest.raises(PermissionError):
        delivery.record_intent("kapowarr_refresh", "comics", "1")

    # Enable write mode, disable Kavita, verify Kapowarr delivers independently.
    configure(settings, root, mode="write", kavita_enabled=False)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=False)
    kap_rec = delivery.record_intent("kapowarr_refresh", "comics", "5", job_id="j1")
    kav_rec = delivery.record_intent("kavita_scan", "comics", "Series A", job_id="j1")
    delivery.confirm_outcome("j1", verified_action="converted")

    report = delivery.deliver_pending()
    assert report.accepted == (kap_rec.id,)
    assert report.skipped_disabled == (kav_rec.id,)
    assert kap.refreshes == [5] and kav.scans == []

    # Re-enable Kavita with a DIFFERENT confirmed_identity -> moves stale entry to review!
    configure(settings, root, mode="write", kavita_enabled=True, kavita_identity="kav-acct-2")
    review_report = delivery.deliver_pending()
    assert review_report.review == (kav_rec.id,)
    assert kav.scans == []

    # Explicit operator retry with rebind delivers to the new confirmed account.
    delivery.retry(kav_rec.id, rebind_current_settings=True)
    final_report = delivery.deliver_pending()
    assert final_report.accepted == (kav_rec.id,)
    assert kav.scans == ["/kavita/comics/Series A"]
