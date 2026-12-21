"""Verified streaming CBR-to-CBZ conversion, extracted from ForgeTag draft #25."""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from comicforge.core import archive

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp", ".tiff"}


@dataclass(frozen=True)
class ConversionPlan:
    source: Path
    target: Path
    identity: archive.SourceIdentity
    members: tuple[tuple[str, int, str], ...]
    metadata: bytes | None
    comment: bytes


@dataclass(frozen=True)
class ConversionResult:
    source: Path
    target: Path
    source_sha256: str
    target_sha256: str
    backup: Path
    source_removed: bool
    directory_synced: bool


def _read_source(
    source: Path,
    limits: archive.ArchiveLimits,
    output: zipfile.ZipFile | None = None,
    on_member_chunk: Callable[[str, bytes], None] | None = None,
) -> tuple[tuple[tuple[str, int, str], ...], bytes | None, bytes]:
    # Optional dependency: loading Core and ForgeTag never requires native libarchive.
    try:
        import libarchive
        from libarchive import ffi
    except (ImportError, OSError) as exc:
        raise RuntimeError("CBR conversion requires the conversion extra and libarchive") from exc

    size = source.stat().st_size
    if size > limits.container_bytes:
        raise ValueError("Archive container exceeds limit")
    with source.open("rb") as stream:
        prefix = stream.read(8)
    comment = b""
    if prefix.startswith(b"PK\x03\x04"):
        # Preserve the legacy behavior for ZIP files mislabeled CBR.
        archive._check_directory_budget(source, limits)
        with zipfile.ZipFile(source) as z:
            archive._validate_members(z, limits)
            comment = z.comment
    elif not prefix.startswith(b"Rar!\x1a\x07"):
        raise ValueError("Only RAR or ZIP-mislabeled CBR is supported")
    encrypted = getattr(ffi.libarchive, "archive_entry_is_encrypted", None)
    if encrypted is None:
        raise RuntimeError("Native libarchive lacks encryption detection")
    encrypted.argtypes = [ctypes.c_void_p]
    encrypted.restype = ctypes.c_int

    members: list[tuple[str, int, str]] = []
    metadata = None
    names: dict[str, bool] = {}
    expanded = 0
    with libarchive.file_reader(str(source)) as reader:
        for entry in reader:
            if len(names) >= limits.members:
                raise ValueError("Archive member count exceeds limit")
            name = entry.pathname
            if not isinstance(name, str):
                raise ValueError("Unsupported archive member name")
            if entry.isdir:
                name = name.rstrip("/") + "/"
            key = archive._member_key(name)
            if key in names:
                raise ValueError("Duplicate or colliding archive member")
            if encrypted(entry._entry_p) != 0:
                raise ValueError("Encrypted archive member")
            if entry.issym or entry.islnk or not (entry.isfile or entry.isdir):
                raise ValueError("Archive contains a link or special member")
            names[key] = entry.isdir
            for parent in Path(key).parents:
                if str(parent) in names and not names[str(parent)]:
                    raise ValueError("Archive file/directory collision")
            if not entry.isdir and any(other.startswith(key + "/") for other in names):
                raise ValueError("Archive file/directory collision")
            declared = entry.size
            if not isinstance(declared, int) or declared < 0:
                raise ValueError("Invalid archive member size")
            expanded += declared
            if (
                declared > limits.member_bytes
                or expanded > limits.total_bytes
                or expanded > max(size, 1) * limits.ratio
            ):
                raise ValueError("Archive expansion exceeds limit")
            is_metadata = Path(name).name.casefold() == archive.METADATA.casefold()
            if is_metadata and (
                name != archive.METADATA or declared > limits.xml_bytes or entry.isdir
            ):
                raise ValueError("Noncanonical or oversized ComicInfo.xml")
            if entry.isdir:
                if declared:
                    raise ValueError("Directory member contains data")
                if output is not None:
                    output.writestr(name, b"")
                members.append((name, 0, hashlib.sha256(b"").hexdigest()))
                continue
            digest = hashlib.sha256()
            count = 0
            xml = bytearray()
            with ExitStack() as stack:
                target = (
                    stack.enter_context(output.open(name, "w", force_zip64=True))
                    if output is not None
                    else None
                )
                for block in entry.get_blocks():
                    count += len(block)
                    if count > declared:
                        raise ValueError("Archive member exceeds declared size")
                    digest.update(block)
                    if is_metadata:
                        xml.extend(block)
                    if target is not None:
                        target.write(block)
                    if on_member_chunk is not None:
                        on_member_chunk(name, block)
            if count != declared:
                raise ValueError("Incomplete archive member")
            if is_metadata:
                metadata = bytes(xml)
                archive._xml(metadata)
            else:
                members.append((name, count, digest.hexdigest()))
    if not any(Path(name).suffix.lower() in IMAGE_SUFFIXES for name, _, _ in members):
        raise ValueError("No comic pages found")
    return tuple(members), metadata, comment


def plan_conversion(
    source: Path, root: Path, *, limits: archive.ArchiveLimits = archive.DEFAULT_LIMITS
) -> ConversionPlan:
    """Read-only streaming inspection; source and target identities are never guessed."""
    source = archive._source(source, root, suffixes=(".cbr",))
    target = source.with_suffix(".cbz")
    if os.path.lexists(target):
        raise ValueError("CBZ target already exists; review before conversion")
    if source.stat().st_size > limits.container_bytes:
        raise ValueError("Archive container exceeds limit")
    identity = archive._identity(source)
    members, metadata, comment = _read_source(source, limits)
    if archive._identity(source) != identity:
        raise ValueError("Source changed during inspection")
    return ConversionPlan(source, target, identity, members, metadata, comment)


def inspect_cbr(
    source: Path,
    root: Path,
    *,
    limits: archive.ArchiveLimits = archive.DEFAULT_LIMITS,
    on_member_chunk: Callable[[str, bytes], None] | None = None,
) -> archive.ArchiveSnapshot:
    """Inspect a CBR through the shared conversion adapter without publishing a CBZ."""
    source = archive._source(source, root, suffixes=(".cbr",))
    identity = archive._identity(source)
    members, metadata, comment = _read_source(source, limits, on_member_chunk=on_member_chunk)
    tags = archive._tags(archive._xml(metadata))
    if archive._identity(source) != identity:
        raise ValueError("Source changed during inspection")
    return archive.ArchiveSnapshot(identity, members, metadata, comment, tags)


def convert_cbr(
    plan: ConversionPlan,
    root: Path,
    state_dir: Path,
    *,
    write: bool = False,
    remove_source: bool = False,
    metadata_values: Mapping[str, str] | None = None,
    before_publish: Callable[[], None] | None = None,
    before_remove: Callable[[], None] | None = None,
    limits: archive.ArchiveLimits = archive.DEFAULT_LIMITS,
) -> ConversionResult:
    """Publish verified CBZ without overwriting; remove CBR only with separate authorization.

    Callbacks can check cancellation and persist downstream intent. If interrupted after
    publication, keep the valid CBZ and original CBR for review; never overwrite a collision.
    """
    if write is not True or type(remove_source) is not bool:
        raise PermissionError("Explicit conversion write authorization required")
    source = archive._source(plan.source, root, suffixes=(".cbr",))
    target = source.with_suffix(".cbz")
    if target != plan.target or os.path.lexists(target):
        raise ValueError("CBZ target already exists or plan is invalid")
    directory = archive._state_dir(state_dir, root)
    with archive._writer_lock(source, directory), archive._writer_lock(target, directory):
        if archive._identity(source) != plan.identity:
            raise ValueError("Source no longer matches reviewed plan")
        if os.path.lexists(target):
            raise ValueError("CBZ target already exists")
        expanded = sum(size for _, size, _ in plan.members) + len(plan.metadata or b"")
        required = expanded * (3 if metadata_values else 1) + plan.identity.size + 1024**2
        if shutil.disk_usage(source.parent).free < required + limits.reserve_bytes:
            raise ValueError("Insufficient conversion working space")
        original_stat = source.stat()
        fd, path = tempfile.mkstemp(prefix=".comicforge-cbr-", suffix=".cbz", dir=source.parent)
        os.close(fd)
        temp = Path(path)
        try:
            with zipfile.ZipFile(temp, "w", allowZip64=True) as output:
                members, metadata, comment = _read_source(source, limits, output)
                output.comment = comment
            if (members, metadata, comment) != (plan.members, plan.metadata, plan.comment):
                raise ValueError("Source content changed during conversion")
            snapshot = archive.inspect_archive(temp, root, limits=limits)
            if (snapshot.members, snapshot.metadata, snapshot.comment) != (
                members,
                metadata,
                comment,
            ):
                raise ValueError("Conversion content verification failed")
            # Save the original metadata under the original CBR digest using Core's backup contract.
            backup = archive._backup(replace(snapshot, source=plan.identity), directory)
            if metadata_values:
                if snapshot.tags.get("LocalizedSeries") or snapshot.tags.get("SeriesSort"):
                    raise ValueError("Grouping override requires review")
                metadata_plan = archive.plan_metadata(temp, root, metadata_values, limits=limits)
                if metadata_plan.changes:
                    archive.apply_metadata(
                        metadata_plan, root, directory, write=True, limits=limits
                    )
            final = archive.inspect_archive(temp, root, limits=limits)
            if final.members != plan.members or final.comment != plan.comment:
                raise ValueError("Conversion content verification failed")
            if before_publish is not None:
                before_publish()
            temp_stat = temp.stat()
            if (temp_stat.st_uid, temp_stat.st_gid) != (original_stat.st_uid, original_stat.st_gid):
                os.chown(temp, original_stat.st_uid, original_stat.st_gid)
            os.chmod(temp, stat.S_IMODE(original_stat.st_mode) & 0o777)
            with temp.open("rb") as stream:
                os.fsync(stream.fileno())
            if archive._identity(source) != plan.identity:
                raise ValueError("Source changed during conversion")
            # Same-filesystem hardlink is atomic and refuses collisions. The temporary
            # name is removed before verification so the final file has one link.
            os.link(temp, target)
            temp.unlink()
            published = archive.inspect_archive(target, root, limits=limits)
            if published.source.digest != final.source.digest:
                raise ValueError("Published conversion verification failed; retain source")
            synced = archive._sync_dir(target.parent)
            removed = False
            if remove_source:
                if not synced:
                    raise OSError("Cannot confirm target directory durability; retain source")
                if before_remove is not None:
                    before_remove()
                if (
                    archive._identity(source) != plan.identity
                    or archive._identity(target) != published.source
                ):
                    raise ValueError("Source or target changed before removal; retain source")
                source.unlink()
                removed = True
                synced = archive._sync_dir(source.parent)
            return ConversionResult(
                source,
                target,
                plan.identity.digest,
                published.source.digest,
                backup,
                removed,
                synced,
            )
        finally:
            temp.unlink(missing_ok=True)
