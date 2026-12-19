import copy
import os
import time
import zipfile

from comicforge.core.jobs import JobStore
from comicforge.core.settings import RuntimeSettings, SettingsStore, SettingsUpdate
from comicforge.modules.tag import JOB_KIND, KapowarrReconciler


class MockKapowarr:
    def __init__(self, volumes, *, failure=None):
        self.volumes = {volume["id"]: volume for volume in volumes}
        self.failure = failure
        self.calls = []

    def list_volumes(self):
        self.calls.append("list")
        return [{"id": volume_id} for volume_id in self.volumes]

    def get_volume(self, volume_id):
        self.calls.append(("volume", volume_id))
        if volume_id == self.failure:
            raise RuntimeError("private Kapowarr response")
        return copy.deepcopy(self.volumes[volume_id])

    def refresh_and_scan(self, _):
        raise AssertionError("Reconciliation must not request external scans")


def make_archive(path, *, comic_info=None):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("001.jpg", b"generated page")
        if comic_info is not None:
            archive.writestr("ComicInfo.xml", comic_info)
    old = time.time() - 600
    os.utime(path, (old, old))


def volume_for(path, *, volume_id=1, issue_id=2, file_id=3, title="Series", issues=None):
    return {
        "id": volume_id,
        "title": title,
        "year": 2024,
        "comicvine_id": 123,
        "issues": issues
        if issues is not None
        else [
            {
                "id": issue_id,
                "issue_number": "1",
                "files": [{"id": file_id, "filepath": str(path)}],
            }
        ],
    }


def setup_reconciler(tmp_path, path, client, *, clock=None):
    state = tmp_path / "state"
    root = path.parent
    now = [time.time() + 10]
    jobs = JobStore(state, clock=clock or (lambda: now[0]))
    settings = SettingsStore(jobs)
    snapshot = settings.snapshot()
    config = snapshot["settings"]
    config["libraries"] = [{"id": "comics", "root": str(root)}]
    config["settle_seconds"] = 0
    config["kapowarr"] = {"url": "http://kapowarr.invalid", "enabled": True}
    settings.update(
        SettingsUpdate(
            revision=snapshot["revision"],
            settings=RuntimeSettings.model_validate(config),
        )
    )
    return (
        jobs,
        settings,
        KapowarrReconciler(jobs, settings, client),
        now,
        state,
    )


def settle_and_reconcile(reconciler):
    first = reconciler.reconcile()
    second = reconciler.reconcile()
    return first, second


def test_reconciliation_settles_then_queues_once_across_restart(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    make_archive(path)
    client = MockKapowarr([volume_for(path)])
    jobs, settings, reconciler, now, state = setup_reconciler(tmp_path, path, client)
    original = path.read_bytes()

    first, queued = settle_and_reconcile(reconciler)

    assert first.outcomes[0].status == "settling"
    assert queued.outcomes[0].status == "queued"
    job = jobs.list_jobs()[0]
    assert job.kind == JOB_KIND and job.mode == "preview"
    assert job.payload["settings"]["revision"] == settings.snapshot()["revision"]
    assert job.payload["identity"] == {"volume_id": 1, "issue_id": 2, "file_id": 3}
    assert queued.affected_folders == (str(root),)
    assert queued.volume_ids == (1,)

    restarted_jobs = JobStore(state, clock=lambda: now[0])
    restarted_settings = SettingsStore(restarted_jobs)
    restarted = KapowarrReconciler(restarted_jobs, restarted_settings, client)
    repeated = restarted.reconcile()

    assert repeated.outcomes[0].job_id == job.id
    assert len(restarted_jobs.list_jobs()) == 1
    assert restarted.run_one().status == "completed"
    assert path.read_bytes() == original
    assert restarted.reconcile().outcomes[0].status == "completed"
    assert len(restarted_jobs.list_jobs()) == 1
    assert client.calls.count("list") == 4
    assert all(call != "refresh" for call in client.calls)


def test_changed_confirmed_metadata_creates_new_preview(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    make_archive(path)
    volume = volume_for(path)
    client = MockKapowarr([volume])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)
    settle_and_reconcile(reconciler)
    original_job = jobs.list_jobs()[0]

    client.volumes[1]["title"] = "Updated Series"
    changed = reconciler.reconcile()

    assert changed.outcomes[0].status == "queued"
    assert len(jobs.list_jobs()) == 2
    assert {job.payload["desired_tags"]["Series"] for job in jobs.list_jobs()} == {
        "Series [CV-123]",
        "Updated Series [CV-123]",
    }
    assert jobs.get(original_job.id).status == "queued"


def test_mapping_the_same_file_to_multiple_issues_is_held(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    make_archive(path)
    issues = [
        {"id": 2, "issue_number": "1", "files": [{"id": 3, "filepath": str(path)}]},
        {"id": 4, "issue_number": "2", "files": [{"id": 5, "filepath": str(path)}]},
    ]
    client = MockKapowarr([volume_for(path, issues=issues)])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)

    first, repeated = settle_and_reconcile(reconciler)

    assert first.outcomes[0].status == "settling"
    assert [outcome.status for outcome in repeated.outcomes] == ["review", "review"]
    assert all(outcome.reason == "ambiguous_file_mapping" for outcome in repeated.outcomes)
    assert jobs.list_jobs() == []


def test_issue_with_multiple_files_is_held_for_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    first_path = root / "one.cbz"
    second_path = root / "two.cbz"
    make_archive(first_path)
    make_archive(second_path)
    issue = {
        "id": 2,
        "issue_number": "1",
        "files": [
            {"id": 3, "filepath": str(first_path)},
            {"id": 4, "filepath": str(second_path)},
        ],
    }
    client = MockKapowarr([volume_for(first_path, issues=[issue])])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, first_path, client)

    _, report = settle_and_reconcile(reconciler)

    assert len(report.outcomes) == 2
    assert all(outcome.status == "review" for outcome in report.outcomes)
    assert jobs.list_jobs() == []


def test_path_escape_is_rejected_without_queueing(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    make_archive(path)
    escaped = volume_for(path)
    escaped["issues"][0]["files"][0]["filepath"] = str(root / "../outside.cbz")
    client = MockKapowarr([escaped])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)

    _, report = settle_and_reconcile(reconciler)

    assert report.outcomes[0].status == "review"
    assert report.outcomes[0].reason == "path_escape"
    assert jobs.list_jobs() == []


def test_partial_kapowarr_failure_queues_nothing(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    make_archive(path)
    client = MockKapowarr([volume_for(path), volume_for(path, volume_id=6)], failure=6)
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)

    report = reconciler.reconcile()

    assert report.status == "failed"
    assert report.outcomes[0].reason == "kapowarr_snapshot_failed"
    assert jobs.list_jobs() == []
    with jobs._connect() as db:
        status = db.execute("SELECT status FROM forgetag_reconciliation_runs").fetchone()[0]
        assert status == "failed"


def test_unreadable_archive_is_persisted_as_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "broken.cbz"
    path.write_bytes(b"not a zip archive")
    old = time.time() - 600
    os.utime(path, (old, old))
    client = MockKapowarr([volume_for(path)])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)

    _, report = settle_and_reconcile(reconciler)

    assert report.outcomes[0].status == "review"
    assert report.outcomes[0].reason == "planner_review"
    assert jobs.list_jobs() == []
    with jobs._connect() as db:
        row = db.execute("SELECT status FROM forgetag_reconciliation").fetchone()
        assert row[0] == "review"


def test_unchanged_metadata_is_a_persisted_no_op(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    make_archive(
        path,
        comic_info=(
            b"<ComicInfo><Series>Series [CV-123]</Series>"
            b"<Volume>2024</Volume><Number>1</Number></ComicInfo>"
        ),
    )
    client = MockKapowarr([volume_for(path)])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)

    _, report = settle_and_reconcile(reconciler)

    assert report.outcomes[0].status == "no_op"
    assert jobs.list_jobs() == []
    with jobs._connect() as db:
        assert db.execute("SELECT status FROM forgetag_reconciliation").fetchone()[0] == "no_op"


def test_cbr_preview_checks_eligibility_without_modifying_source(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbr"
    make_archive(path)
    original = path.read_bytes()
    client = MockKapowarr([volume_for(path)])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)

    _, report = settle_and_reconcile(reconciler)

    assert report.outcomes[0].status == "queued"
    job = reconciler.run_one()
    assert job.status == "completed"
    assert job.result == {
        "action": "conversion_required",
        "eligible": True,
        "metadata_fields": ["Number", "Series", "Volume"],
    }
    assert path.read_bytes() == original
    assert not path.with_suffix(".cbz").exists()


def test_preview_worker_does_not_claim_existing_flow_job(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    make_archive(path)
    client = MockKapowarr([volume_for(path)])
    jobs, _, reconciler, _, _ = setup_reconciler(tmp_path, path, client)
    jobs.scan_library("comics", settle=0)
    flow = jobs.enqueue("comics", "book.cbz", "flow", {"flow": {}})
    reconciler.reconcile()

    result = reconciler.run_one()

    assert result.kind == JOB_KIND
    assert jobs.get(flow.id).status == "queued"
