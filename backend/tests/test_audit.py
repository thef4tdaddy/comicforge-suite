import json
import shutil
import struct
import time
import zipfile

from comicforge.core.jobs import JobStore
from comicforge.modules.audit import run_audit


def _png(width, height):
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00"
    )


def _tiff(width, height):
    entries = b"".join(
        struct.pack("<HHII", tag, 4, 1, value) for tag, value in ((256, width), (257, height))
    )
    return b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 2) + entries + b"\x00" * 4


def _book(path, *, page, series="Example", number="1"):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("001.png", page)
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo><Series>{series}</Series><Number>{number}</Number></ComicInfo>",
        )
        archive.writestr("folder.jpg/", b"")


def _store(tmp_path, root):
    store = JobStore(tmp_path / "state", clock=lambda: time.time() + 3600)
    store.register_library("comics", root)
    return store


def test_audit_exports_health_duplicates_metadata_and_storage_read_only(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    first = root / "first.cbz"
    _book(first, page=_png(320, 480))
    duplicate = root / "duplicate.cbz"
    shutil.copyfile(first, duplicate)
    same_issue = root / "same-issue.cbz"
    _book(same_issue, page=_png(640, 960))
    before = {path.name: path.read_bytes() for path in root.iterdir()}

    store = _store(tmp_path, root)
    store.scan_library("comics", settle=0)
    report = run_audit(store, "comics", settle=0, optimization_threshold_bytes=0)

    assert report.archive_count == 3
    assert report.verified_count == 3
    assert report.review_count == 3
    assert report.duplicate_hashes[0].paths == ("duplicate.cbz", "first.cbz")
    assert report.potential_same_issue_duplicates[0].paths == (
        "duplicate.cbz",
        "first.cbz",
        "same-issue.cbz",
    )
    assert report.storage_by_image_format == {"png": 3 * len(_png(320, 480))}
    assert report.storage_by_series == {
        "Example": sum(path.stat().st_size for path in root.iterdir())
    }
    assert report.optimization_candidates == tuple(
        (name, (root / name).stat().st_size)
        for name in ("duplicate.cbz", "first.cbz", "same-issue.cbz")
    )
    first_report = report.archives[0]
    assert first_report.page_count == 1
    assert first_report.pages[0].width == 320
    assert first_report.pages[0].height == 480
    assert first_report.metadata_gaps == ("Volume", "Year", "Publisher", "Writer")
    assert json.loads(report.to_json())["library_id"] == "comics"
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before


def test_audit_reports_invalid_archive_for_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "unsafe.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("../outside.png", _png(10, 10))

    store = _store(tmp_path, root)
    store.scan_library("comics", settle=0)
    report = run_audit(store, "comics", settle=0)

    assert report.review_count == 1
    assert report.archives[0].status == "review"
    assert "Unsafe archive member" in report.review_items[0][1]
    assert not (tmp_path / "outside.png").exists()


def test_new_files_are_reported_with_size_until_inventory_stabilizes(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "new.cbz"
    _book(path, page=_png(10, 20))
    store = _store(tmp_path, root)

    report = run_audit(store, "comics", settle=0)

    assert report.review_count == 1
    assert report.archives[0].status == "review"
    assert report.archives[0].size_bytes == path.stat().st_size
    assert report.archives[0].sha256 is None


def test_audit_uses_existing_cbr_inspector(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbr"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("001.png", _png(100, 200))
        archive.writestr(
            "ComicInfo.xml", b"<ComicInfo><Series>RAR</Series><Number>2</Number></ComicInfo>"
        )

    store = _store(tmp_path, root)
    store.scan_library("comics", settle=0)
    report = run_audit(store, "comics", settle=0)

    assert report.archives[0].status == "verified"
    assert report.archives[0].pages[0].width == 100
    assert report.archives[0].metadata["Series"] == "RAR"
    assert path.with_suffix(".cbz").exists() is False


def test_audit_reads_tiff_resolution(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "tiff.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("001.tiff", _tiff(1200, 1800))
        archive.writestr(
            "ComicInfo.xml", b"<ComicInfo><Series>TIFF</Series><Number>1</Number></ComicInfo>"
        )

    store = _store(tmp_path, root)
    store.scan_library("comics", settle=0)
    report = run_audit(store, "comics", settle=0)

    page = report.archives[0].pages[0]
    assert (page.width, page.height) == (1200, 1800)


def test_changed_after_inventory_is_not_verified(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _book(path, page=_png(100, 200))
    store = _store(tmp_path, root)
    store.scan_library("comics", settle=0)
    original = store.scan_library

    def replace_after_scan(*args, **kwargs):
        assert kwargs["inspect"] is False
        items = original(*args, **kwargs)
        _book(path, page=_png(300, 400))
        return items

    monkeypatch.setattr(store, "scan_library", replace_after_scan)
    report = run_audit(store, "comics", settle=0, optimization_threshold_bytes=0)
    assert report.archives[0].status == "review"
    assert "changed after inventory" in report.archives[0].error
    assert not report.optimization_candidates


def test_mislabeled_page_not_optimization_candidate(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", _png(320, 480))
    store = _store(tmp_path, root)
    store.scan_library("comics", settle=0)
    report = run_audit(store, "comics", settle=0, optimization_threshold_bytes=0)
    assert report.archives[0].pages[0].format == "png"
    assert report.storage_by_image_format == {"png": len(_png(320, 480))}
    assert not report.optimization_candidates
    assert any("filename format differ" in message for _, message in report.review_items)
