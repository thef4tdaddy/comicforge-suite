import os
import time
import zipfile

import pytest

from comicforge.core.jobs import JobStore
from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate
from comicforge.integrations.delivery import ExternalDeliveryService
from comicforge.integrations.kapowarr import KapowarrAPIError
from comicforge.integrations.kavita import (
    KavitaError,
    KavitaLibraryResolutionError,
    ScanRequest,
)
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


class VerifyingMockKavita:
    """Mock Kavita client simulating folder scans, library scans, and series verification."""

    def __init__(
        self,
        *,
        library_id: int | None = 1,
        ambiguous_library: bool = False,
        library_scan_error: KavitaError | None = None,
    ) -> None:
        self.library_id = library_id
        self.ambiguous_library = ambiguous_library
        self.library_scan_error = library_scan_error
        self.folder_scans: list[str] = []
        self.library_scans: list[int] = []
        self.series_issues: set[tuple[str, str]] = set()
        self.deleted_series: list[int] = []

    def request_folder_scan(self, folder, comics_root, kavita_comics_root):
        rel = folder.resolve().relative_to(comics_root.resolve())
        self.folder_scans.append(str(kavita_comics_root / rel))
        return ScanRequest(http_status=200)

    def resolve_library_id(self, kavita_comics_root):
        if self.ambiguous_library:
            raise KavitaLibraryResolutionError("kavita_library_ambiguous", "Ambiguous library")
        if self.library_id is None:
            raise KavitaLibraryResolutionError("kavita_library_not_found", "Library not found")
        return self.library_id

    def request_library_scan(self, library_id, *, force=False):
        if self.library_scan_error is not None:
            raise self.library_scan_error
        self.library_scans.append(library_id)
        return ScanRequest(http_status=200)

    def has_series_issue(self, expected_series, expected_issue=None, *, library_id=None):
        return (expected_series, str(expected_issue or "")) in self.series_issues


def make_tagged_cbz(path, *, series: str, volume: str = "2024", number: str = "1"):
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = (
        f"<ComicInfo><Series>{series}</Series><Volume>{volume}</Volume>"
        f"<Number>{number}</Number></ComicInfo>"
    )
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
        book.writestr("ComicInfo.xml", xml)
    old = time.time() - 600
    os.utime(path, (old, old))
    return path


def test_unchanged_grouping_keeps_targeted_folder_scan_without_library_scan(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    # Series already matches desired grouping; only Number changes (1 -> 2).
    make_tagged_cbz(root / "Series A" / "issue2.cbz", series="Series A [CV-123]", number="1")
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=True)

    kav = VerifyingMockKavita(library_id=1)
    delivery = ExternalDeliveryService(
        jobs, settings, kavita_factory=lambda u, k: kav, clock=lambda: now[0], verify_delay=30.0
    )
    tag_service = ForgeTagJobService(jobs, settings)
    job = tag_service.enqueue_confirmed(
        "comics",
        "Series A/issue2.cbz",
        {**CONFIRMATION, "issue_number": "2"},
    )
    intent = delivery.record_intent("kavita_scan", "comics", "Series A", job_id=job.id)
    with jobs.worker() as worker:
        finished = worker.run_one(tag_service.handlers())
    assert finished.status == "completed"
    assert finished.result["grouping_changed"] is False

    report = delivery.deliver_pending()
    assert report.accepted == (intent.id,)
    assert kav.folder_scans == ["/kavita/comics/Series A"]

    # Advance well past verify_delay: no library scan is triggered for unchanged grouping.
    now[0] += 120.0
    later = delivery.deliver_pending()
    assert later.review == ()
    assert kav.library_scans == []
    rec = delivery.list_deliveries()[0]
    assert rec.state == "accepted"
    assert rec.grouping_changed is False
    assert rec.next_verify_at is None


def test_grouping_change_coalesces_library_scan_and_verifies_tagged_series(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    make_tagged_cbz(
        root / "Wolverine Revenge" / "issue005.cbz",
        series="Wolverine: Revenge: Red Band",
        number="5",
    )
    make_tagged_cbz(
        root / "X-Men" / "issue001.cbz",
        series="X-Men",
        number="1",
    )
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=True)

    kav = VerifyingMockKavita(library_id=4)
    delivery = ExternalDeliveryService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav,
        clock=lambda: now[0],
        verify_delay=30.0,
        max_verify_attempts=3,
    )
    tag_service = ForgeTagJobService(jobs, settings)

    job1 = tag_service.enqueue_confirmed(
        "comics",
        "Wolverine Revenge/issue005.cbz",
        {
            "title": "Wolverine: Revenge: Red Band",
            "year": 2024,
            "comicvine_id": 159343,
            "issue_number": "5",
        },
    )
    job2 = tag_service.enqueue_confirmed(
        "comics",
        "X-Men/issue001.cbz",
        {"title": "X-Men", "year": 2024, "comicvine_id": 999, "issue_number": "1"},
    )
    intent1 = delivery.record_intent("kavita_scan", "comics", "Wolverine Revenge", job_id=job1.id)
    intent2 = delivery.record_intent("kavita_scan", "comics", "X-Men", job_id=job2.id)

    with jobs.worker() as worker:
        done1 = worker.run_one(tag_service.handlers())
        done2 = worker.run_one(tag_service.handlers())
    assert done1.result["grouping_changed"] is True
    assert done2.result["grouping_changed"] is True

    # Cycle 1: targeted folder scans accepted (HTTP 200), NOT yet verified!
    r1 = delivery.deliver_pending()
    assert set(r1.accepted) == {intent1.id, intent2.id}
    assert r1.verified == ()
    assert len(kav.folder_scans) == 2
    assert kav.library_scans == []
    for rec in delivery.list_deliveries():
        assert rec.state == "accepted"
        assert rec.refresh_state == "accepted"
        assert rec.verified_at is None

    # Cycle 2 (after bounded wait): Kavita rejected folder scans (untagged series still present).
    # Both folders coalesce into ONE library scan for Kavita library 4; never deletes old series.
    now[0] += 35.0
    r2 = delivery.deliver_pending()
    assert set(r2.retried) == {intent1.id, intent2.id}
    assert r2.verified == ()
    assert kav.library_scans == [4]
    assert kav.deleted_series == []
    for rec in delivery.list_deliveries():
        assert rec.state == "accepted"
        assert rec.refresh_state == "library_scan_requested"
        assert rec.kavita_library_id == 4
        assert rec.verified_at is None

    # Cycle 3: Kavita library scan finishes and imports both tagged series -> verified!
    kav.series_issues.add(("Wolverine: Revenge: Red Band [CV-159343]", "5"))
    kav.series_issues.add(("X-Men [CV-999]", "1"))
    now[0] += 35.0
    r3 = delivery.deliver_pending()
    assert set(r3.verified) == {intent1.id, intent2.id}
    assert kav.library_scans == [4]  # still only 1 library scan total
    for rec in delivery.list_deliveries():
        assert rec.state == "accepted"
        assert rec.refresh_state == "verified"
        assert rec.verified_at is not None


def test_scheduled_kavita_scan_satisfies_verification_without_library_scan(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    make_tagged_cbz(root / "Series A" / "issue1.cbz", series="Series A", number="1")
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=True)

    kav = VerifyingMockKavita(library_id=1)
    delivery = ExternalDeliveryService(
        jobs, settings, kavita_factory=lambda u, k: kav, clock=lambda: now[0], verify_delay=30.0
    )
    intent = delivery.record_intent("kavita_scan", "comics", "Series A", job_id="job-sched")
    delivery.confirm_outcome(
        "job-sched",
        verified_action="written",
        grouping_changed=True,
        expected_series="Series A [CV-123]",
        expected_issue="1",
    )

    assert delivery.deliver_pending().accepted == (intent.id,)
    # Kavita's scheduled library scan reconciles the series before our check runs.
    kav.series_issues.add(("Series A [CV-123]", "1"))
    now[0] += 35.0
    r2 = delivery.deliver_pending()
    assert r2.verified == (intent.id,)
    assert kav.library_scans == []
    assert delivery.list_deliveries()[0].refresh_state == "verified"


def test_ambiguous_unsupported_and_unverified_grouping_refreshes_enter_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    make_archive(root / "Series A" / "issue1.cbz")
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    configure(settings, root)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=False)

    # 1. Ambiguous library resolution -> clear review reason.
    kav_amb = VerifyingMockKavita(ambiguous_library=True)
    delivery_amb = ExternalDeliveryService(
        jobs, settings, kavita_factory=lambda u, k: kav_amb, clock=lambda: now[0], verify_delay=10.0
    )
    rec = delivery_amb.record_intent("kavita_scan", "comics", "Series A", job_id="job-amb")
    delivery_amb.confirm_outcome(
        "job-amb",
        verified_action="written",
        grouping_changed=True,
        expected_series="Series A [CV-123]",
        expected_issue="1",
    )
    delivery_amb.deliver_pending()
    now[0] += 15.0
    r_amb = delivery_amb.deliver_pending()
    assert r_amb.review == (rec.id,)
    assert delivery_amb.list_deliveries()[0].last_error == "kavita_library_ambiguous"
    assert kav_amb.library_scans == []

    # 2. Unsupported library scan endpoint (HTTP 404) -> clear review reason.
    kav_unsup = VerifyingMockKavita(
        library_id=1, library_scan_error=KavitaError("HTTP 404", http_status=404)
    )
    delivery_unsup = ExternalDeliveryService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav_unsup,
        clock=lambda: now[0],
        verify_delay=10.0,
    )
    delivery_unsup.retry(rec.id)
    delivery_unsup.deliver_pending()
    now[0] += 15.0
    r_unsup = delivery_unsup.deliver_pending()
    assert r_unsup.review == (rec.id,)
    assert delivery_unsup.list_deliveries()[0].last_error == "kavita_library_scan_unsupported"

    # 3. Library scan accepted but series never appears after bounded retries -> review.
    kav_stuck = VerifyingMockKavita(library_id=1)
    delivery_stuck = ExternalDeliveryService(
        jobs,
        settings,
        kavita_factory=lambda u, k: kav_stuck,
        clock=lambda: now[0],
        verify_delay=10.0,
        max_verify_attempts=2,
    )
    delivery_stuck.retry(rec.id)
    delivery_stuck.deliver_pending()
    now[0] += 15.0
    assert delivery_stuck.deliver_pending().retried == (rec.id,)
    assert kav_stuck.library_scans == [1]
    now[0] += 15.0
    r_stuck = delivery_stuck.deliver_pending()
    assert r_stuck.review == (rec.id,)
    assert kav_stuck.library_scans == [1]  # bounded: never re-scanned on retry
    assert delivery_stuck.list_deliveries()[0].last_error == "kavita_grouping_refresh_unverified"
