import os
import stat
import zipfile
from dataclasses import replace
from unittest.mock import patch

import pytest

from comicforge.core import archive

ORIGINAL = (
    b"<ComicInfo><Series>Test</Series><Summary>Keep</Summary>"
    b'<!--comment--><Pages><Page Image="0"/></Pages></ComicInfo>'
)


@pytest.fixture
def book(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    path = root / "one.cbz"
    with zipfile.ZipFile(path, "w") as z:
        z.comment = b"archive comment"
        z.writestr("001.jpg", b"page data" * 100)
        z.writestr("ComicInfo.xml", ORIGINAL)
        z.writestr("002.png", b"other page")
        z.writestr("extras/", b"")
        z.writestr("extras/notes.txt", b"notes")
    return root, path, tmp_path / "state"


def test_metadata_preservation_and_rollback(book):
    root, path, backups = book
    before = archive.inspect_archive(path, root)
    plan = archive.plan_metadata(path, root, {"Volume": "2026"})
    assert not backups.exists()
    assert archive.sha256(path) == before.source.digest
    with pytest.raises(PermissionError):
        archive.apply_metadata(plan, root, backups)
    result = archive.apply_metadata(plan, root, backups, write=True)
    after = archive.inspect_archive(path, root)
    assert after.members == before.members
    assert after.comment == before.comment
    assert after.tags == before.tags | {"Volume": "2026"}
    assert b"<!--comment-->" in after.metadata
    assert b'<Page Image="0"' in after.metadata
    with zipfile.ZipFile(path) as z:
        assert z.namelist() == [
            "001.jpg",
            "ComicInfo.xml",
            "002.png",
            "extras/",
            "extras/notes.txt",
        ]
    assert not list(backups.glob("*.cbz"))
    assert result.before_sha256 == before.source.digest
    assert result.after_sha256 == after.source.digest
    with pytest.raises(ValueError, match="reviewed plan"):
        archive.apply_metadata(plan, root, backups, write=True)
    archive.restore_metadata(result, root, backups, write=True)
    restored = archive.inspect_archive(path, root)
    assert restored.metadata == ORIGINAL
    assert restored.members == before.members
    assert restored.comment == before.comment


def test_no_original_metadata_rollback(book):
    root, path, backups = book
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("page.jpg", b"page")
    result = archive.apply_metadata(
        archive.plan_metadata(path, root, {"Series": "Test"}), root, backups, write=True
    )
    archive.restore_metadata(result, root, backups, write=True)
    assert archive.inspect_archive(path, root).metadata is None


@pytest.mark.parametrize(
    "name", ["../escape.jpg", "/absolute.jpg", "a/../b.jpg", "a\\b.jpg", "C:bad.jpg", "a//b.jpg"]
)
def test_unsafe_members_are_rejected(book, name):
    root, path, _ = book
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(name, b"bad")
    with pytest.raises(ValueError, match="Unsafe archive member"):
        archive.inspect_archive(path, root)


def test_duplicate_and_case_collision(book):
    root, path, _ = book
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("page.jpg", b"a")
        z.writestr("PAGE.JPG", b"b")
    with pytest.raises(ValueError, match="colliding"):
        archive.inspect_archive(path, root)


def test_links_rejected(book):
    root, path, _ = book
    with zipfile.ZipFile(path, "w") as z:
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(link, "target")
    with pytest.raises(ValueError, match="link"):
        archive.inspect_archive(path, root)


@pytest.mark.parametrize(
    "xml",
    [
        b"<ComicInfo><Series>broken",
        b"<!DOCTYPE ComicInfo [<!ENTITY x 'bad'>]><ComicInfo><Series>&x;</Series></ComicInfo>",
        b"<Other/>",
        b"<ComicInfo><Series>a</Series><Series>b</Series></ComicInfo>",
        "<ComicInfo/>".encode("utf-16"),
    ],
)
def test_bad_metadata_held_for_review(book, xml):
    root, path, _ = book
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("ComicInfo.xml", xml)
    with pytest.raises(ValueError):
        archive.inspect_archive(path, root)


def test_nested_metadata_rejected(book):
    root, path, _ = book
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("folder/comicinfo.xml", ORIGINAL)
    with pytest.raises(ValueError, match="Noncanonical"):
        archive.inspect_archive(path, root)


def test_archive_limits(book):
    root, path, _ = book
    with pytest.raises(ValueError, match="count"):
        archive.inspect_archive(path, root, limits=replace(archive.DEFAULT_LIMITS, members=1))
    with pytest.raises(ValueError, match="expansion"):
        archive.inspect_archive(path, root, limits=replace(archive.DEFAULT_LIMITS, total_bytes=5))


def test_wrong_path_stale_source_and_backup_in_library(book):
    root, path, backups = book
    symlink = root / "alias.cbz"
    symlink.symlink_to(path)
    with pytest.raises(ValueError, match="Symlink"):
        archive.plan_metadata(symlink, root, {"Series": "test"})
    plan = archive.plan_metadata(path, root, {"Series": "test"})
    with pytest.raises(ValueError, match="outside"):
        archive.apply_metadata(plan, root, root / "backup", write=True)
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("003.jpg", b"new")
    changed = path.read_bytes()
    with pytest.raises(ValueError, match="reviewed plan"):
        archive.apply_metadata(plan, root, backups, write=True)
    assert path.read_bytes() == changed


def test_disk_space_failure_keeps_original(book):
    root, path, backups = book
    plan = archive.plan_metadata(path, root, {"Series": "Test2"})
    before = path.read_bytes()
    with patch.object(archive.shutil, "disk_usage", return_value=type("Usage", (), {"free": 0})()):
        with pytest.raises(ValueError, match="space"):
            archive.apply_metadata(plan, root, backups, write=True)
    assert path.read_bytes() == before
    assert not list(root.glob(".comicforge-*"))


def test_verification_failure_keeps_original(book):
    root, path, backups = book
    plan = archive.plan_metadata(path, root, {"Series": "Test2"})
    original = path.read_bytes()
    inspect = archive._inspect_zip

    def bad_staged(file, limits):
        members, metadata, comment = inspect(file, limits)
        if file.suffix == ".tmp":
            members = ()
        return members, metadata, comment

    with patch.object(archive, "_inspect_zip", side_effect=bad_staged):
        with pytest.raises(ValueError, match="verification"):
            archive.apply_metadata(plan, root, backups, write=True)
    assert path.read_bytes() == original
    assert not list(root.glob(".comicforge-*"))


def test_exclusive_writer_lock(book):
    root, path, backups = book
    backups.mkdir()
    plan = archive.plan_metadata(path, root, {"Series": "changed"})
    with archive._writer_lock(path, backups):
        with pytest.raises(ValueError, match="writer"):
            archive.apply_metadata(plan, root, backups, write=True)


def test_tampered_backup_cannot_restore(book):
    root, path, backups = book
    plan = archive.plan_metadata(path, root, {"Series": "changed"})
    result = archive.apply_metadata(plan, root, backups, write=True)
    original = path.read_bytes()
    result.backup.write_text("{}")
    with pytest.raises(ValueError, match="backup changed"):
        archive.restore_metadata(result, root, backups, write=True)
    assert path.read_bytes() == original


def test_hardlink_and_mode(book):
    root, path, backups = book
    alias = root / "alias.cbz"
    os.link(path, alias)
    with pytest.raises(ValueError, match="hardlinked"):
        archive.plan_metadata(path, root, {"Series": "changed"})
    alias.unlink()
    path.chmod(0o640)
    archive.apply_metadata(
        archive.plan_metadata(path, root, {"Series": "changed"}), root, backups, write=True
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_source_change_during_staging_is_detected(book):
    root, path, backups = book
    plan = archive.plan_metadata(path, root, {"Series": "changed"})
    original_inspect = archive._inspect_zip
    changed = []

    def concurrent_edit(file, limits):
        result = original_inspect(file, limits)
        if file.suffix == ".tmp":
            with zipfile.ZipFile(path, "a") as z:
                z.writestr("external.jpg", b"external update")
            changed.append(path.read_bytes())
        return result

    with patch.object(archive, "_inspect_zip", side_effect=concurrent_edit):
        with pytest.raises(ValueError, match="Source changed"):
            archive.apply_metadata(plan, root, backups, write=True)
    assert path.read_bytes() == changed[0]


def test_zip64_and_central_directory_budget(book):
    root, path, _ = book
    with patch.object(zipfile, "ZIP64_LIMIT", 32):
        with zipfile.ZipFile(path, "w", allowZip64=True) as z:
            z.writestr("page.jpg", b"page" * 100)
    assert archive.inspect_archive(path, root).members[0][1] == 400
    with pytest.raises(ValueError, match="directory"):
        archive.inspect_archive(
            path, root, limits=replace(archive.DEFAULT_LIMITS, directory_bytes=1)
        )


def test_encrypted_and_unsupported_compression(book):
    root, path, _ = book
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_BZIP2) as z:
        z.writestr("page.jpg", b"page")
    with pytest.raises(ValueError, match="unsupported"):
        archive.inspect_archive(path, root)


def test_structured_field_cannot_be_overwritten(book):
    root, path, backups = book
    plan = archive.plan_metadata(path, root, {"Pages": "bad"})
    before = path.read_bytes()
    with pytest.raises(ValueError, match="Structured"):
        archive.apply_metadata(plan, root, backups, write=True)
    assert path.read_bytes() == before
