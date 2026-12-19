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

    _save(settings, write_mode=True)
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
    _save(settings, write_mode=True)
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
    _save(settings, write_mode=True)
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
    _save(settings, write_mode=True)
    _settle(jobs)
    service = ForgeTagJobService(jobs, settings)
    service.enqueue_confirmed("comics", path.name, CONFIRMATION)
    _save(settings, write_mode=False)
    original = path.read_bytes()

    result = _run(jobs, service)

    assert result.status == "review"
    assert path.read_bytes() == original
    assert jobs.publication_events() == []


@pytest.mark.parametrize("remove_source", [False, True])
def test_cbr_job_applies_grouping_and_requires_separate_removal_permission(
    tmp_path, remove_source
):
    jobs, settings, root, path = _setup(tmp_path, cbr=True)
    _save(settings, write_mode=True, convert_cbr=True, remove_cbr_source=remove_source)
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


def test_interrupted_publication_persists_review_instead_of_completion(
    tmp_path, monkeypatch
):
    jobs, settings, _, path = _setup(tmp_path)
    _save(settings, write_mode=True)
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
    _save(settings, write_mode=True, convert_cbr=True, remove_cbr_source=True)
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
