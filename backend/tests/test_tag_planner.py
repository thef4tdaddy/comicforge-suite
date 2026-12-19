import os
import time
import zipfile

import pytest

from comicforge.core import archive
from comicforge.modules.tag import FilePlan, apply_plan, desired_tags, plan


def _archive(path, *, xml=None):
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page bytes")
        if xml is not None:
            book.writestr("ComicInfo.xml", xml)
    old_time = time.time() - 600
    os.utime(path, (old_time, old_time))


def _volume(path, *, issues=None, comicvine_id=123):
    return {
        "title": "Example Series",
        "year": 2024,
        "comicvine_id": comicvine_id,
        "issues": issues
        if issues is not None
        else [{"issue_number": "1.5", "files": [{"filepath": str(path)}]}],
    }


def test_confirmed_identity_and_run_grouping():
    issue = {"issue_number": "1.5"}
    first = desired_tags({"title": "Example Series", "year": 2024, "comicvine_id": 123}, issue)
    second = desired_tags({"title": "Example Series", "year": 2024, "comicvine_id": 456}, issue)
    assert first == {
        "Series": "Example Series [CV-123]",
        "Volume": "2024",
        "Number": "1.5",
    }
    assert first["Series"] != second["Series"]


def test_planning_is_read_only_and_preserves_descriptive_metadata(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(
        path,
        xml=b"<ComicInfo><Summary>Keep this</Summary><Writer>Writer</Writer></ComicInfo>",
    )
    original = path.read_bytes()

    [result] = plan([_volume(path)], root)

    assert result.status == "proposed"
    assert dict((name, after) for name, _, after in result.changes) == {
        "Series": "Example Series [CV-123]",
        "Volume": "2024",
        "Number": "1.5",
    }
    assert path.read_bytes() == original
    with pytest.raises(PermissionError, match="Explicit write authorization"):
        apply_plan(result, root, tmp_path / "state")
    assert path.read_bytes() == original

    written = apply_plan(result, root, tmp_path / "state", write=True)

    assert written.after_sha256 == archive.sha256(path)
    tags = archive.inspect_archive(path, root).tags
    assert tags == {
        "Series": "Example Series [CV-123]",
        "Volume": "2024",
        "Number": "1.5",
        "Summary": "Keep this",
        "Writer": "Writer",
    }


@pytest.mark.parametrize(
    ("volumes", "reason"),
    [
        (
            lambda path: [
                _volume(path),
                _volume(
                    path,
                    issues=[{"issue_number": "2", "files": [{"filepath": str(path)}]}],
                    comicvine_id=456,
                ),
            ],
            "multiple issues or volumes",
        ),
        (
            lambda path: [
                _volume(
                    path,
                    issues=[
                        {
                            "issue_number": "1",
                            "files": [
                                {"filepath": str(path)},
                                {"filepath": str(path.parent / "other.cbz")},
                            ],
                        }
                    ],
                )
            ],
            "multiple files",
        ),
    ],
)
def test_ambiguous_and_multi_file_mappings_need_review(tmp_path, volumes, reason):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(path)

    results = plan(volumes(path), root)
    result = next(item for item in results if item.path == path)

    assert result.status == "review"
    assert reason in result.reason
    assert result.metadata_plan is None


@pytest.mark.parametrize("override", ["LocalizedSeries", "SeriesSort"])
def test_grouping_override_needs_review(tmp_path, override):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(path, xml=f"<ComicInfo><{override}>Custom</{override}></ComicInfo>".encode())

    [result] = plan([_volume(path)], root)

    assert result.status == "review"
    assert "Grouping override" in result.reason


def test_unsupported_archive_is_held_for_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbr"

    [result] = plan([_volume(path)], root)

    assert result.status == "review"
    assert result.reason == "Only CBZ metadata planning is supported"


def test_missing_identity_is_held_for_review(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(path)
    volume = _volume(path)
    del volume["comicvine_id"]

    [result] = plan([volume], root)

    assert result.status == "review"
    assert result.reason == "Missing or invalid confirmed Comic Vine identity"


def test_unchanged_plan_has_no_writes(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(
        path,
        xml=(
            b"<ComicInfo><Series>Example Series [CV-123]</Series>"
            b"<Volume>2024</Volume><Number>1.5</Number></ComicInfo>"
        ),
    )
    original = path.read_bytes()

    [result] = plan([_volume(path)], root)

    assert result.status == "unchanged"
    assert result.changes == ()
    assert path.read_bytes() == original
    with pytest.raises(ValueError, match="Only a proposed"):
        apply_plan(result, root, tmp_path / "state", write=True)


def test_recently_changed_file_is_held(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(path)
    os.utime(path, None)

    [result] = plan([_volume(path)], root)

    assert result.status == "review"
    assert result.reason == "Recently changed file; retry later"


def test_write_wrapper_rejects_non_grouping_fields(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(path, xml=b"<ComicInfo><Summary>Keep this</Summary></ComicInfo>")
    original = path.read_bytes()
    unreviewed = FilePlan(
        path,
        "proposed",
        archive.plan_metadata(path, root, {"Summary": "Replace this"}),
    )

    with pytest.raises(ValueError, match="Only ForgeTag grouping fields"):
        apply_plan(unreviewed, root, tmp_path / "state", write=True)
    assert path.read_bytes() == original


@pytest.mark.parametrize("number", [True, {}, [], float("nan"), float("inf"), "1\x00"])
def test_malformed_issue_numbers_rejected(number):
    volume = {"title": "Example", "year": 2024, "comicvine_id": 123}
    with pytest.raises(ValueError, match="issue number"):
        desired_tags(volume, {"issue_number": number})


def test_write_requires_literal_authorization(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(path)
    original = path.read_bytes()
    [result] = plan([_volume(path)], root)
    with pytest.raises(PermissionError):
        apply_plan(result, root, tmp_path / "state", write="false")
    assert path.read_bytes() == original


def test_unreviewed_grouping_override_cannot_be_applied(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    _archive(path, xml=b"<ComicInfo><SeriesSort>Custom</SeriesSort></ComicInfo>")
    original = path.read_bytes()
    proposal = FilePlan(
        path,
        "proposed",
        archive.plan_metadata(path, root, {"Series": "Example [CV-123]"}),
    )
    with pytest.raises(ValueError, match="Grouping override"):
        apply_plan(proposal, root, tmp_path / "state", write=True)
    assert path.read_bytes() == original


def test_mismatched_file_plan_cannot_be_applied(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "book.cbz"
    other = root / "other.cbz"
    _archive(path)
    _archive(other)
    original = other.read_bytes()
    proposal = FilePlan(
        path,
        "proposed",
        archive.plan_metadata(other, root, {"Series": "Example [CV-123]"}),
    )
    with pytest.raises(ValueError, match="different archive"):
        apply_plan(proposal, root, tmp_path / "state", write=True)
    assert other.read_bytes() == original
