import tracemalloc

import pytest

from comicforge.core.jobs import JobStore
from comicforge.core.settings import RuntimeSettings, SettingsStore, SettingsUpdate


def test_inventory_scan_streams_batches_and_marks_missing(tmp_path, monkeypatch):
    jobs = JobStore(tmp_path / "state")
    root = tmp_path / "library"
    root.mkdir()
    jobs.register_library("comics", root)
    for i in range(300):
        (root / f"{i:04}.cbz").touch()
    jobs.scan_library("comics", settle=0, return_items=False)

    def first_seen():
        with jobs._connect() as db:
            return db.execute(
                "SELECT first_seen FROM inventory WHERE library_id=? AND relative_path=?",
                ("comics", "0000.cbz"),
            ).fetchone()[0]

    previous = first_seen()
    (root / "0001.cbz").unlink()

    def unexpected_inventory(_library_id):
        pytest.fail("Background scan must not materialize the inventory list")

    monkeypatch.setattr(jobs, "inventory", unexpected_inventory)
    assert jobs.scan_library("comics", settle=0, return_items=False) == []
    rows = jobs.inventory_batch("comics", ["0000.cbz", "0001.cbz"])
    assert first_seen() == previous
    assert rows["0000.cbz"].status == "ready"
    assert rows["0001.cbz"].status == "missing"


@pytest.mark.parametrize("interruption", ["walk", "cancel", "revision", "settings"])
def test_incomplete_scan_keeps_previous_inventory(tmp_path, monkeypatch, interruption):
    root = tmp_path / "library"
    root.mkdir()
    jobs = JobStore(tmp_path / "state")
    jobs.register_library("comics", root)
    settings = SettingsStore(jobs)
    (root / "existing.cbz").touch()
    jobs.scan_library("comics", settle=0, return_items=False)
    before = jobs.inventory("comics")
    (root / "existing.cbz").unlink()
    paths = []
    for i in range(260):
        path = root / f"{i:04}.cbz"
        path.touch()
        paths.append(path)

    cancelled = False

    def walk(_directory):
        nonlocal cancelled
        yield from paths[:200]
        if interruption == "walk":
            raise PermissionError("directory became unreadable")
        if interruption == "cancel":
            cancelled = True
        if interruption == "revision":
            with jobs._connect() as db:
                db.execute("UPDATE libraries SET scan_revision=scan_revision+1 WHERE id='comics'")
        if interruption == "settings":
            state = settings.snapshot()
            updated = RuntimeSettings.model_validate(state["settings"]).model_copy(
                update={"settle_seconds": 123}
            )
            settings.update(SettingsUpdate(revision=state["revision"], settings=updated))
        yield from paths[200:]

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "_inventory_scan_paths", walk)
        with pytest.raises((PermissionError, RuntimeError)):
            jobs.scan_library("comics", settle=0, return_items=False, stopping=lambda: cancelled)
    assert jobs.inventory("comics") == before

    # A retry has its own fresh staging table and can publish a complete result.
    jobs.scan_library("comics", settle=0, return_items=False)
    assert jobs.inventory_batch("comics", ["existing.cbz"])["existing.cbz"].status == "missing"


def test_background_inventory_python_peak_does_not_scale_with_library_size(tmp_path):
    def measure(size):
        jobs = JobStore(tmp_path / f"state-{size}")
        root = tmp_path / f"library-{size}"
        root.mkdir()
        jobs.register_library("comics", root)
        for i in range(size):
            (root / f"{i:06}.cbz").touch()
        jobs.scan_library("comics", settle=0, return_items=False)
        tracemalloc.start()
        try:
            jobs.scan_library("comics", settle=0, return_items=False)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    small, large = measure(256), measure(2048)
    print(f"Python peak: 256 files={small:,} bytes; 2048 files={large:,} bytes")
    assert large < small * 3
