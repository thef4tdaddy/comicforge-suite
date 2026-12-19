"""Bounded CBZ inspection and explicitly authorized metadata transactions.

Adapted from the owner's Kapowarr-tagger writer.py, companion.py and cbr.py
(reference draft #25). Metadata policy and CBR conversion remain separate.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

BLOCK = 1024 * 1024
METADATA = "ComicInfo.xml"


@dataclass(frozen=True)
class ArchiveLimits:
    members: int = 20_000
    directory_bytes: int = 32 * 1024**2
    container_bytes: int = 32 * 1024**3
    member_bytes: int = 4 * 1024**3
    total_bytes: int = 16 * 1024**3
    xml_bytes: int = 2_000_000
    ratio: int = 1000
    reserve_bytes: int = 64 * 1024**2

    def __post_init__(self) -> None:
        if (
            min(
                self.members,
                self.directory_bytes,
                self.container_bytes,
                self.member_bytes,
                self.total_bytes,
                self.xml_bytes,
                self.ratio,
            )
            <= 0
            or self.reserve_bytes < 0
        ):
            raise ValueError("Invalid archive limits")


DEFAULT_LIMITS = ArchiveLimits()


@dataclass(frozen=True)
class SourceIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    digest: str


@dataclass(frozen=True)
class ArchiveSnapshot:
    source: SourceIdentity
    members: tuple[tuple[str, int, str], ...]
    metadata: bytes | None
    comment: bytes
    tags: dict[str, str]


@dataclass(frozen=True)
class MetadataPlan:
    path: Path
    source: SourceIdentity
    changes: tuple[tuple[str, str | None, str], ...]


@dataclass(frozen=True)
class WriteResult:
    path: Path
    before_sha256: str
    after_sha256: str
    backup: Path
    backup_sha256: str
    directory_synced: bool


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Hashing requires a regular file")
        remaining = info.st_size
        while remaining:
            block = stream.read(min(BLOCK, remaining))
            if not block:
                raise ValueError("File truncated while hashing")
            digest.update(block)
            remaining -= len(block)
        if stream.read(1) or os.fstat(stream.fileno()).st_size != info.st_size:
            raise ValueError("File grew while hashing")
    return digest.hexdigest()


def _stat_key(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Source must be a regular, non-hardlinked file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _identity(path: Path) -> SourceIdentity:
    before = _stat_key(path)
    digest = sha256(path)
    if _stat_key(path) != before:
        raise ValueError("Source changed while hashing")
    return SourceIdentity(*before, digest)


def _source(path: Path, root: Path, *, suffixes: tuple[str, ...] = (".cbz",)) -> Path:
    root = root.resolve(strict=True)
    path = Path(os.path.abspath(path))
    if not path.is_relative_to(root) or path.suffix.lower() not in suffixes:
        raise ValueError("Unsafe or unsupported archive path")
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError("Symlink in archive path")
    if path.resolve(strict=True) != path:
        raise ValueError("Unsafe archive path")
    _stat_key(path)
    return path


def _member_key(name: str) -> str:
    path = PurePosixPath(name)
    parts = name.rstrip("/").split("/")
    if (
        not name
        or len(name) > 4096
        or name.endswith("//")
        or path.is_absolute()
        or any(p in ("", ".", "..") for p in parts)
        or "\\" in name
        or ":" in name
        or "\x00" in name
    ):
        raise ValueError("Unsafe archive member")
    return unicodedata.normalize("NFC", name.rstrip("/")).casefold()


def _check_directory_budget(path: Path, limits: ArchiveLimits) -> None:
    """Bound the central directory before ZipFile allocates its directory objects."""
    size = path.stat().st_size
    if size > limits.container_bytes:
        raise ValueError("Archive container exceeds limit")
    with path.open("rb") as stream:
        stream.seek(max(0, size - 65557))
        tail_offset = stream.tell()
        tail = stream.read()
        offset = tail.rfind(b"PK\x05\x06")
        while offset >= 0:
            if offset + 22 <= len(tail):
                end = struct.unpack_from("<4s4H2LH", tail, offset)
                if offset + 22 + end[-1] == len(tail):
                    break
            offset = tail.rfind(b"PK\x05\x06", 0, offset)
        else:
            raise zipfile.BadZipFile("Invalid end of central directory")
        _, disk, central_disk, disk_count, count, central_size, _, _ = end
        if disk or central_disk or disk_count != count:
            raise ValueError("Multi-disk ZIP is unsupported")
        eocd = tail_offset + offset
        if eocd >= 20:
            stream.seek(eocd - 20)
            locator = stream.read(20)
            if locator[:4] == b"PK\x06\x07":
                _, zip_disk, record_offset, disks = struct.unpack("<4sLQL", locator)
                if zip_disk or disks != 1 or record_offset + 56 > eocd - 20:
                    raise ValueError("Invalid ZIP64 locator")
                stream.seek(record_offset)
                record = struct.unpack("<4sQ2H2L4Q", stream.read(56))
                if (
                    record[0] != b"PK\x06\x06"
                    or record[1] < 44
                    or record[4]
                    or record[5]
                    or record[6] != record[7]
                ):
                    raise ValueError("Invalid ZIP64 directory")
                count, central_size = record[7], record[8]
        if count > limits.members or central_size > limits.directory_bytes:
            raise ValueError("Archive member count or directory exceeds limit")


def _validate_members(archive: zipfile.ZipFile, limits: ArchiveLimits) -> None:
    infos = archive.infolist()
    if len(infos) > limits.members:
        raise ValueError("Archive member count exceeds limit")
    seen: dict[str, bool] = {}
    total = 0
    for info in infos:
        name = info.orig_filename
        key = _member_key(name)
        if key in seen:
            raise ValueError("Duplicate or colliding ZIP members")
        seen[key] = info.is_dir()
        mode = stat.S_IFMT(info.external_attr >> 16)
        if mode and mode not in (stat.S_IFREG, stat.S_IFDIR):
            raise ValueError("Archive contains a link or special member")
        if (mode == stat.S_IFDIR and not info.is_dir()) or (mode == stat.S_IFREG and info.is_dir()):
            raise ValueError("Archive contains an inconsistent directory entry")
        if info.flag_bits & 1 or info.compress_type not in (
            zipfile.ZIP_STORED,
            zipfile.ZIP_DEFLATED,
        ):
            raise ValueError("Encrypted or unsupported ZIP member")
        total += info.file_size
        if (
            info.file_size > limits.member_bytes
            or total > limits.total_bytes
            or info.file_size > max(1, info.compress_size) * limits.ratio
        ):
            raise ValueError("Archive expansion exceeds limit")
        if info.is_dir() and info.file_size:
            raise ValueError("Directory member contains data")
        if PurePosixPath(name).name.casefold() == METADATA.casefold():
            if name != METADATA or info.file_size > limits.xml_bytes or info.is_dir():
                raise ValueError("Noncanonical or oversized ComicInfo.xml")
    for key in seen:
        for parent in PurePosixPath(key).parents:
            if str(parent) in seen and not seen[str(parent)]:
                raise ValueError("Archive file/directory collision")


def _xml(data: bytes | None) -> ET.Element:
    if data is None:
        return ET.Element("ComicInfo")
    # Decode before rejecting declarations, including UTF-16 encodings.
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("ComicInfo must be UTF-8") from exc
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper() or "\x00" in text:
        raise ValueError("XML declarations or NUL require review")
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    try:
        root = ET.fromstring(text, parser=parser)
    except ET.ParseError as exc:
        raise ValueError("Malformed ComicInfo.xml") from exc
    if root.tag != "ComicInfo":
        raise ValueError("Unexpected ComicInfo root")
    _tags(root)
    return root


def _tags(root: ET.Element) -> dict[str, str]:
    result: dict[str, str] = {}
    for child in root:
        if not isinstance(child.tag, str):
            continue
        if child.tag in result:
            raise ValueError("Repeated metadata field; review required")
        result[child.tag] = child.text or ""
    return result


class InspectionCancelled(RuntimeError):
    """Raised when cooperative cancellation interrupts a long archive inspection."""


def _inspect_zip(
    path: Path,
    limits: ArchiveLimits,
    on_member_chunk: Callable[[str, bytes], None] | None = None,
    *,
    stopping: Callable[[], bool] | None = None,
    on_bytes_read: Callable[[int], None] | None = None,
) -> tuple[tuple[tuple[str, int, str], ...], bytes | None, bytes]:
    entries = []
    metadata = None
    total_read = 0
    _check_directory_budget(path, limits)
    with zipfile.ZipFile(path) as archive:
        _validate_members(archive, limits)
        for info in archive.infolist():
            if stopping is not None and stopping():
                raise InspectionCancelled("Archive inspection cancelled")
            if info.filename == METADATA:
                metadata = archive.read(info)
                total_read += len(metadata)
                if on_bytes_read is not None:
                    on_bytes_read(total_read)
                continue
            digest = hashlib.sha256()
            count = 0
            with archive.open(info) as stream:
                for block in iter(lambda: stream.read(BLOCK), b""):
                    if stopping is not None and stopping():
                        raise InspectionCancelled("Archive inspection cancelled")
                    count += len(block)
                    total_read += len(block)
                    if count > info.file_size:
                        raise ValueError("Archive member exceeds declared size")
                    digest.update(block)
                    if on_member_chunk is not None:
                        on_member_chunk(info.filename, block)
                    if on_bytes_read is not None and (total_read % (4 * 1024 * 1024) < len(block)):
                        on_bytes_read(total_read)
            if count != info.file_size:
                raise ValueError("Incomplete archive member")
            entries.append((info.filename, count, digest.hexdigest()))
            if on_bytes_read is not None:
                on_bytes_read(total_read)
        return tuple(entries), metadata, archive.comment


def inspect_archive(
    path: Path,
    root: Path,
    *,
    limits: ArchiveLimits = DEFAULT_LIMITS,
    on_member_chunk: Callable[[str, bytes], None] | None = None,
    stopping: Callable[[], bool] | None = None,
    on_bytes_read: Callable[[int], None] | None = None,
) -> ArchiveSnapshot:
    path = _source(path, root)
    _check_directory_budget(path, limits)
    if stopping is not None and stopping():
        raise InspectionCancelled("Archive inspection cancelled")
    before = _identity(path)
    if on_member_chunk is None and stopping is None and on_bytes_read is None:
        members, metadata, comment = _inspect_zip(path, limits)
    else:
        members, metadata, comment = _inspect_zip(
            path,
            limits,
            on_member_chunk,
            stopping=stopping,
            on_bytes_read=on_bytes_read,
        )
    tags = _tags(_xml(metadata))
    if _identity(path) != before:
        raise ValueError("Source changed during inspection")
    return ArchiveSnapshot(before, members, metadata, comment, tags)


def plan_metadata_from_snapshot(
    path: Path, snapshot: ArchiveSnapshot, values: Mapping[str, str]
) -> MetadataPlan:
    """Build a read-only metadata plan from an already-verified ArchiveSnapshot (zero extra I/O)."""
    changes = []
    for field, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", field) or not isinstance(value, str):
            raise ValueError("Invalid metadata field or value")
        if snapshot.tags.get(field) != value:
            changes.append((field, snapshot.tags.get(field), value))
    return MetadataPlan(path, snapshot.source, tuple(changes))


def plan_metadata(
    path: Path,
    root: Path,
    values: Mapping[str, str],
    *,
    limits: ArchiveLimits = DEFAULT_LIMITS,
    snapshot: ArchiveSnapshot | None = None,
) -> MetadataPlan:
    """Read-only; callers own mapping and field policy."""
    path = _source(path, root)
    verified = snapshot if snapshot is not None else inspect_archive(path, root, limits=limits)
    return plan_metadata_from_snapshot(path, verified, values)


def _replacement(snapshot: ArchiveSnapshot, plan: MetadataPlan, limits: ArchiveLimits) -> bytes:
    xml = _xml(snapshot.metadata)
    for field, before, after in plan.changes:
        if (
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", field)
            or snapshot.tags.get(field) != before
            or not isinstance(after, str)
        ):
            raise ValueError("Invalid or stale metadata change")
        child = xml.find(field)
        if child is None:
            child = ET.SubElement(xml, field)
        elif len(child) or child.attrib:
            raise ValueError("Structured metadata field requires review")
        child.text = after
    data = ET.tostring(xml, encoding="utf-8", xml_declaration=True)
    if len(data) > limits.xml_bytes:
        raise ValueError("Metadata exceeds limit")
    parsed = _tags(_xml(data))
    expected = snapshot.tags | {field: after for field, _, after in plan.changes}
    if parsed != expected:
        raise ValueError("Metadata verification failed")
    return data


def _state_dir(directory: Path, root: Path) -> Path:
    directory = directory.resolve()
    if directory.is_relative_to(root.resolve()):
        raise ValueError("Metadata backups and locks must be outside the library")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@contextmanager
def _writer_lock(path: Path, directory: Path) -> Iterator[None]:
    # All Core writers must share the same state directory; stable across replacement.
    import fcntl

    key = hashlib.sha256(os.fsencode(path)).hexdigest()
    fd = os.open(directory / f"{key}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Archive already has a writer") from exc
        yield
    finally:
        os.close(fd)


def _sync_dir(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def _backup(snapshot: ArchiveSnapshot, directory: Path) -> Path:
    data = {
        "schema": 1,
        "original_archive_sha256": snapshot.source.digest,
        "metadata_members": {}
        if snapshot.metadata is None
        else {METADATA: base64.b64encode(snapshot.metadata).decode("ascii")},
        "archive_comment": base64.b64encode(snapshot.comment).decode("ascii"),
        "members": [list(member) for member in snapshot.members],
    }
    path = directory / f"{snapshot.source.digest}.metadata.json"
    fd, temp_name = tempfile.mkstemp(prefix=".metadata-", dir=directory)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, path)
        except FileExistsError:
            pass
        if path.is_symlink() or path.stat().st_size != temp.stat().st_size:
            raise ValueError("Existing metadata backup differs")
        if json.loads(path.read_text(encoding="utf-8")) != data:
            raise ValueError("Existing metadata backup differs")
        if not _sync_dir(directory):
            raise OSError("Could not sync metadata backup directory")
        return path
    finally:
        temp.unlink(missing_ok=True)


def _publish(
    path: Path,
    root: Path,
    snapshot: ArchiveSnapshot,
    metadata: bytes | None,
    backup: Path,
    limits: ArchiveLimits,
) -> WriteResult:
    # Bound temp space pessimistically using uncompressed sizes, plus ZIP overhead.
    required = sum(size for _, size, _ in snapshot.members) + len(metadata or b"")
    required += snapshot.source.size + max(1024**2, required // 100)
    if shutil.disk_usage(path.parent).free < required + limits.reserve_bytes:
        raise ValueError("Insufficient archive working space")
    source_stat = path.stat()
    mode = stat.S_IMODE(source_stat.st_mode)
    fd, name = tempfile.mkstemp(prefix=".comicforge-", suffix=".tmp", dir=path.parent)
    os.close(fd)
    temp = Path(name)
    try:
        _check_directory_budget(path, limits)
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(temp, "w", allowZip64=True) as dst:
            _validate_members(src, limits)
            dst.comment = src.comment
            seen_metadata = False
            for info in src.infolist():
                if info.filename == METADATA:
                    seen_metadata = True
                    if metadata is not None:
                        dst.writestr(copy(info), metadata)
                    continue
                with src.open(info) as inp, dst.open(copy(info), "w", force_zip64=True) as out:
                    shutil.copyfileobj(inp, out, BLOCK)
            if not seen_metadata and metadata is not None:
                dst.writestr(METADATA, metadata, compress_type=zipfile.ZIP_DEFLATED)
        members, actual_metadata, comment = _inspect_zip(temp, limits)
        if (members, actual_metadata, comment) != (snapshot.members, metadata, snapshot.comment):
            raise ValueError("Staged archive content verification failed")
        _xml(actual_metadata)
        digest = sha256(temp)
        temp_stat = temp.stat()
        if (temp_stat.st_uid, temp_stat.st_gid) != (source_stat.st_uid, source_stat.st_gid):
            os.chown(temp, source_stat.st_uid, source_stat.st_gid)
        os.chmod(temp, mode & 0o777)
        with temp.open("rb") as stream:
            os.fsync(stream.fileno())
        backup_digest = sha256(backup)
        if _source(path, root) != path or _identity(path) != snapshot.source:
            raise ValueError("Source changed during rewrite")
        os.replace(temp, path)
        return WriteResult(
            path, snapshot.source.digest, digest, backup, backup_digest, _sync_dir(path.parent)
        )
    finally:
        temp.unlink(missing_ok=True)


def replace_archive(
    path: Path,
    staged: Path,
    root: Path,
    expected: SourceIdentity,
    *,
    write: bool = False,
    before_publish: Callable[[], None] | None = None,
    limits: ArchiveLimits = DEFAULT_LIMITS,
) -> tuple[str, bool]:
    """Atomically replace a CBZ with a verified same-filesystem staged archive.

    Caller must hold `_writer_lock(path, state_dir)`. Preserves permissions/ownership,
    fsyncs the staged file, re-verifies source identity, replaces atomically, and syncs
    the parent directory.
    """
    if write is not True:
        raise PermissionError("Explicit write authorization required")
    target = _source(path, root)
    if staged.parent.resolve() != target.parent.resolve():
        raise ValueError("Staged archive must reside on the same filesystem directory")
    inspect_archive(staged, root, limits=limits)
    digest = sha256(staged)
    source_stat = target.stat(follow_symlinks=False)
    staged_stat = staged.stat(follow_symlinks=False)
    if (staged_stat.st_uid, staged_stat.st_gid) != (source_stat.st_uid, source_stat.st_gid):
        os.chown(staged, source_stat.st_uid, source_stat.st_gid)
    os.chmod(staged, stat.S_IMODE(source_stat.st_mode) & 0o777)
    with staged.open("rb") as stream:
        os.fsync(stream.fileno())
    if before_publish is not None:
        before_publish()
    if _source(path, root) != target or _identity(target) != expected:
        raise ValueError("Source changed during archive replacement")
    os.replace(staged, target)
    return digest, _sync_dir(target.parent)


def apply_metadata(
    plan: MetadataPlan,
    root: Path,
    backups: Path,
    *,
    write: bool = False,
    limits: ArchiveLimits = DEFAULT_LIMITS,
) -> WriteResult:
    if not write:
        raise PermissionError("Explicit write authorization required")
    path = _source(plan.path, root)
    if not plan.changes:
        raise ValueError("No changes to apply")
    directory = _state_dir(backups, root)
    with _writer_lock(path, directory):
        snapshot = inspect_archive(path, root, limits=limits)
        if snapshot.source != plan.source:
            raise ValueError("Source no longer matches reviewed plan")
        metadata = _replacement(snapshot, plan, limits)
        backup = _backup(snapshot, directory)
        return _publish(path, root, snapshot, metadata, backup, limits)


def restore_metadata(
    result: WriteResult,
    root: Path,
    backups: Path,
    *,
    write: bool = False,
    limits: ArchiveLimits = DEFAULT_LIMITS,
) -> WriteResult:
    """Restore original metadata bytes, not the original compressed archive bytes."""
    if not write:
        raise PermissionError("Explicit write authorization required")
    path = _source(result.path, root)
    directory = _state_dir(backups, root)
    if not re.fullmatch(r"[0-9a-f]{64}", result.before_sha256):
        raise ValueError("Invalid backup identity")
    backup = directory / f"{result.before_sha256}.metadata.json"
    if backup != result.backup or not backup.is_file() or backup.is_symlink():
        raise ValueError("Invalid metadata backup")
    with _writer_lock(path, directory):
        snapshot = inspect_archive(path, root, limits=limits)
        if snapshot.source.digest != result.after_sha256:
            raise ValueError("Archive changed since metadata write")
        if backup.stat().st_size > limits.xml_bytes * 2 + limits.members * 8192 + 1024**2:
            raise ValueError("Metadata backup exceeds limit")
        if sha256(backup) != result.backup_sha256:
            raise ValueError("Metadata backup changed since write")
        data = json.loads(backup.read_text(encoding="utf-8"))
        if (
            data.get("schema") != 1
            or data.get("original_archive_sha256") != result.before_sha256
            or data.get("members") != [list(member) for member in snapshot.members]
            or base64.b64decode(data["archive_comment"], validate=True) != snapshot.comment
        ):
            raise ValueError("Metadata backup does not match archive")
        encoded = data["metadata_members"]
        if set(encoded) - {METADATA}:
            raise ValueError("Invalid metadata backup members")
        original = (
            base64.b64decode(encoded[METADATA], validate=True) if METADATA in encoded else None
        )
        if original is not None and len(original) > limits.xml_bytes:
            raise ValueError("Metadata backup exceeds limit")
        _xml(original)
        undo = _backup(snapshot, directory)
        return _publish(path, root, snapshot, original, undo, limits)
