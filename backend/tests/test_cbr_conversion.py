import struct
import zipfile
import zlib
from unittest.mock import Mock, patch

import pytest

from comicforge.core import archive
from comicforge.modules.optimize.cbr import convert_cbr, plan_conversion


def _rar_header(kind, flags, body=b""):
    header = struct.pack("<BHH", kind, flags, len(body) + 7) + body
    return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header


def make_rar(path, members):
    """Minimal synthetic RAR4 stored-file fixture; no copyrighted material."""
    data = b"Rar!\x1a\x07\x00" + _rar_header(0x73, 0, b"\0" * 6)
    for name, content in members:
        name = name.encode()
        body = (
            struct.pack(
                "<IIBIIBBHI",
                len(content),
                len(content),
                3,
                zlib.crc32(content),
                0,
                20,
                0x30,
                len(name),
                0o100644,
            )
            + name
        )
        data += _rar_header(0x74, 0x8000, body) + content
    path.write_bytes(data + _rar_header(0x7B, 0x4000))


@pytest.fixture
def book(tmp_path):
    root = tmp_path / "comics"
    root.mkdir()
    path = root / "book.cbr"
    make_rar(
        path,
        [
            ("001.jpg", b"page bytes"),
            ("ComicInfo.xml", b"<ComicInfo><Writer>Original</Writer></ComicInfo>"),
            ("002.png", b"second page"),
            ("notes.txt", b"notes"),
        ],
    )
    return root, path, tmp_path / "state"


def test_rar_preview_and_verified_conversion(book):
    root, path, state = book
    original = path.read_bytes()
    plan = plan_conversion(path, root)
    assert path.read_bytes() == original
    assert not state.exists()
    assert not plan.target.exists()
    with pytest.raises(PermissionError):
        convert_cbr(plan, root, state)
    result = convert_cbr(plan, root, state, write=True)
    assert path.read_bytes() == original
    assert not result.source_removed
    snapshot = archive.inspect_archive(result.target, root)
    assert snapshot.members == plan.members
    assert snapshot.metadata == plan.metadata
    assert result.backup.exists()
    assert snapshot.source.digest == result.target_sha256


def test_remove_explicitly_after_verified_publication(book):
    root, path, state = book
    plan = plan_conversion(path, root)
    callback = Mock(side_effect=lambda: archive.inspect_archive(plan.target, root))
    result = convert_cbr(
        plan,
        root,
        state,
        write=True,
        remove_source=True,
        before_remove=callback,
        metadata_values={"Volume": "2026"},
    )
    callback.assert_called_once()
    assert result.source_removed
    assert not path.exists()
    snapshot = archive.inspect_archive(result.target, root)
    assert snapshot.tags == {"Writer": "Original", "Volume": "2026"}
    assert snapshot.members == plan.members


def test_zip_disguised_as_rar_and_comment(tmp_path):
    path = tmp_path / "book.cbr"
    with zipfile.ZipFile(path, "w") as z:
        z.comment = b"keep"
        z.writestr("001.jpg", b"page")
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    path = path.rename(root / path.name)
    plan = plan_conversion(path, root)
    result = convert_cbr(plan, root, state, write=True)
    assert archive.inspect_archive(result.target, root).comment == b"keep"


def test_collision_and_changed_source(book):
    root, path, state = book
    plan = plan_conversion(path, root)
    plan.target.write_bytes(b"existing")
    with pytest.raises(ValueError, match="already exists"):
        convert_cbr(plan, root, state, write=True, remove_source=True)
    assert plan.target.read_bytes() == b"existing"
    plan.target.unlink()
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="reviewed plan"):
        convert_cbr(plan, root, state, write=True)
    assert path.read_bytes() == b"changed"


def test_interruption_before_and_after_publication(book):
    root, path, state = book
    original = path.read_bytes()
    plan = plan_conversion(path, root)
    fail = Mock(side_effect=RuntimeError("interrupted"))
    with pytest.raises(RuntimeError, match="interrupted"):
        convert_cbr(plan, root, state, write=True, remove_source=True, before_publish=fail)
    assert not plan.target.exists()
    assert path.read_bytes() == original
    with pytest.raises(RuntimeError, match="interrupted"):
        convert_cbr(plan, root, state, write=True, remove_source=True, before_remove=fail)
    assert path.read_bytes() == original
    assert archive.inspect_archive(plan.target, root).members == plan.members


@pytest.mark.parametrize("name", ["../001.jpg", "/001.jpg", "a/../001.jpg"])
def test_unsafe_members(name, book):
    root, path, _ = book
    make_rar(path, [(name, b"bad")])
    original = path.read_bytes()
    with pytest.raises(ValueError, match="Unsafe"):
        plan_conversion(path, root)
    assert path.read_bytes() == original


def test_low_disk_space_and_writer_lock(book):
    root, path, state = book
    plan = plan_conversion(path, root)
    state.mkdir()
    with archive._writer_lock(plan.target, state):
        with pytest.raises(ValueError, match="writer"):
            convert_cbr(plan, root, state, write=True)
    with patch("shutil.disk_usage", return_value=Mock(free=0)):
        with pytest.raises(ValueError, match="space"):
            convert_cbr(plan, root, state, write=True)
    assert path.exists()
    assert not plan.target.exists()


def test_limits_and_nested_metadata(book):
    root, path, _ = book
    with pytest.raises(ValueError, match="expansion"):
        plan_conversion(path, root, limits=archive.ArchiveLimits(member_bytes=1))
    make_rar(path, [("001.jpg", b"page"), ("x/ComicInfo.xml", b"<ComicInfo/>")])
    with pytest.raises(ValueError, match="Noncanonical"):
        plan_conversion(path, root)
