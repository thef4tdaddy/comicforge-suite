import os
import time
import zipfile

import pytest

from comicforge.core import archive
from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore, SettingsUpdate
from comicforge.modules.tag.jobs import ForgeTagJobService

CONFIRMATION = {
    "title": "Example Series",
    "year": 2024,
    "comicvine_id": 123,
    "issue_number": "1.5",
}


def _book(path, *, cbr=False, metadata=None):
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
        book.writestr("002.png", b"page two")
        if metadata is not None:
            book.writestr("ComicInfo.xml", metadata)
    if cbr:
        path.rename(path.with_suffix(".cbr"))
        path = path.with_suffix(".cbr")
    old = time.time() - 600
    os.utime(path, (old, old))
    return path


def _setup(tmp_path, *, cbr=False, metadata=None):
    root = tmp_path / "library"
    root.mkdir()
    path = _book(root / ("book.cbz" if not cbr else "book.zip"), cbr=cbr, metadata=metadata)
    jobs = JobStore(tmp_path / "state")
    jobs.register_library("comics", root)
    settings = SettingsStore(jobs)
    return jobs, settings, root, path


def _save(settings, **changes):
    snapshot = settings.snapshot()
    config = snapshot["settings"]
    config.update(changes)
    return settings.update(
        SettingsUpdate.model_validate({"revision": snapshot["revision"], "settings": config})
    )


def _settle(jobs):
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=True)


def _run(jobs, service):
    with jobs.worker() as worker:
        return worker.run_one(service.handlers())


def test_saved_write_mode_and_confirmed_job_preserve_metadata_and_pages(tmp_path):
    jobs, settings, root, path = _setup(
        tmp_path, metadata=b"<ComicInfo><Summary>Keep me</Summary></ComicInfo>"
    )
    with pytest.raises(PermissionError, match="write mode"):
        ForgeTagJobService(jobs, settings).enqueue_confirmed("comics", path.name, CONFIRMATION)

    _save(settings, processing_mode="write")
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    job = service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    assert job.settings_revision == settings.snapshot()["revision"]
    result = _run(jobs, service)

    assert result.status == "completed"
    assert result.result["action"] == "written"
    snapshot = archive.inspect_archive(path, root)
    assert snapshot.tags == {
        "Series": "Example Series [CV-123]",
        "Volume": "2024",
        "Number": "1.5",
        "Summary": "Keep me",
    }
    with zipfile.ZipFile(path) as book:
        assert book.namelist() == ["001.jpg", "002.png", "ComicInfo.xml"]
        assert book.read("001.jpg") == b"page one"
        assert book.read("002.png") == b"page two"
    [event] = jobs.publication_events()
    assert event["state"] == "pending" and event["job_id"] == job.id
    assert event["result"]["action"] == "written"


def test_noop_does_not_create_publication_event(tmp_path):
    metadata = (
        b"<ComicInfo><Series>Example Series [CV-123]</Series><Volume>2024</Volume>"
        b"<Number>1.5</Number></ComicInfo>"
    )
    jobs, settings, _, path = _setup(tmp_path, metadata=metadata)
    _save(settings, processing_mode="write")
    _settle(jobs)
    original = path.read_bytes()
    service = ForgeTagJobService(jobs, settings)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)

    result = _run(jobs, service)

    assert result.status == "completed"
    assert result.result["action"] == "unchanged"
    assert path.read_bytes() == original
    assert jobs.publication_events() == []


def test_grouping_override_is_persisted_for_review(tmp_path):
    jobs, settings, _, path = _setup(
        tmp_path, metadata=b"<ComicInfo><SeriesSort>Custom</SeriesSort></ComicInfo>"
    )
    _save(settings, processing_mode="write")
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)

    result = _run(jobs, service)

    assert result.status == "review"
    assert result.result == {
        "file": "book.cbz",
        "action": "review",
        "reason": "grouping_override",
    }
    assert jobs.publication_events() == []


def test_settings_revision_change_holds_queued_write(tmp_path):
    jobs, settings, _, path = _setup(tmp_path)
    _save(settings, processing_mode="write")
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    job = service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    _save(settings, processing_mode="preview")
    original = path.read_bytes()

    assert _run(jobs, service) is None
    assert jobs.get(job.id).status == "review"
    assert path.read_bytes() == original
    assert jobs.publication_events() == []


@pytest.mark.parametrize("remove_source", [False, True])
def test_cbr_job_applies_grouping_and_requires_separate_removal_permission(tmp_path, remove_source):
    jobs, settings, root, path = _setup(tmp_path, cbr=True)
    _save(settings, processing_mode="write", convert_cbr=True, remove_cbr_source=remove_source)
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    original_digest = archive.sha256(path)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)

    result = _run(jobs, service)

    target = path.with_suffix(".cbz")
    assert result.status == "completed"
    assert result.result["action"] == "converted"
    assert path.exists() is not remove_source
    snapshot = archive.inspect_archive(target, root)
    assert snapshot.tags == {
        "Series": "Example Series [CV-123]",
        "Volume": "2024",
        "Number": "1.5",
    }
    assert [member[0] for member in snapshot.members] == ["001.jpg", "002.png"]
    assert (jobs.archive_state / f"{original_digest}.metadata.json").is_file()
    [event] = jobs.publication_events()
    assert event["state"] == "pending"


def test_interrupted_publication_persists_review_instead_of_completion(tmp_path, monkeypatch):
    jobs, settings, _, path = _setup(tmp_path)
    _save(settings, processing_mode="write")
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    publish = archive._publish

    def publish_then_interrupt(*args, **kwargs):
        publish(*args, **kwargs)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(archive, "_publish", publish_then_interrupt)
    result = _run(jobs, service)

    assert result.status == "review"
    assert archive.inspect_archive(path, path.parent).tags["Number"] == "1.5"
    [event] = jobs.publication_events()
    assert event["state"] == "review"
    assert event["result"]["action"] == "review"


def test_cbr_target_collision_never_publishes_or_removes_source(tmp_path):
    jobs, settings, root, path = _setup(tmp_path, cbr=True)
    _save(settings, processing_mode="write", convert_cbr=True, remove_cbr_source=True)
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    target = path.with_suffix(".cbz")
    target.write_bytes(b"existing target")

    result = _run(jobs, service)

    assert result.status == "review"
    assert path.is_file()
    assert target.read_bytes() == b"existing target"
    assert jobs.publication_events() == []


def test_verified_metadata_rollback_restores_original_tags_and_preserves_pages(tmp_path):
    jobs, settings, root, path = _setup(
        tmp_path,
        metadata=b"<ComicInfo><Series>Old Name</Series><Summary>Keep me</Summary></ComicInfo>",
    )
    _save(settings, processing_mode="write")
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    written = _run(jobs, service)
    assert written.status == "completed"
    assert written.result["action"] == "written"

    # Re-run on already-tagged archive is a no-op with no new publication event.
    _settle(jobs)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    repeat = _run(jobs, service)
    assert repeat.status == "completed" and repeat.result["action"] == "unchanged"
    assert len(jobs.publication_events()) == 1

    # Rollback restores original ComicInfo.xml bytes while keeping pages intact.
    rollback_job = service.enqueue_rollback(written.id)
    rolled_back = _run(jobs, service)
    assert rolled_back.status == "completed"
    assert rolled_back.result["action"] == "rolled_back"
    assert rolled_back.result["metadata_only"] is True
    snapshot = archive.inspect_archive(path, root)
    assert snapshot.tags == {"Series": "Old Name", "Summary": "Keep me"}
    with zipfile.ZipFile(path) as book:
        assert book.read("001.jpg") == b"page one"
        assert book.read("002.png") == b"page two"
    assert len(jobs.publication_events()) == 2
    assert jobs.publication_events()[-1]["job_id"] == rollback_job.id
    assert jobs.publication_events()[-1]["state"] == "pending"


def test_rollback_rejects_cbr_conversions_and_cancelled_writes_do_not_mutate(tmp_path):
    jobs, settings, root, path = _setup(tmp_path, cbr=True)
    _save(settings, processing_mode="write", convert_cbr=True, remove_cbr_source=False)
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    converted = _run(jobs, service)
    assert converted.status == "completed"
    with pytest.raises(ValueError, match="CBZ metadata writes"):
        service.enqueue_rollback(converted.id)

    # Cancelled queued write never mutates the target CBZ.
    target = root / "book.cbz"
    before = target.read_bytes()
    _settle(jobs)
    queued = service.enqueue_confirmed("comics", target.name, CONFIRMATION)
    jobs.cancel(queued.id)
    assert _run(jobs, service) is None
    assert jobs.get(queued.id).status == "cancelled"
    assert target.read_bytes() == before
