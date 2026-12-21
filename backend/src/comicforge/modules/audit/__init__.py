"""Read-only library health and storage reports."""

from __future__ import annotations

import json
import struct
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from comicforge.core import archive, scheduling
from comicforge.core.jobs import JobStore
from comicforge.modules.optimize.cbr import IMAGE_SUFFIXES, inspect_cbr

METADATA_FIELDS = ("Series", "Number", "Volume", "Year", "Publisher", "Writer")
HEADER_BYTES = 64 * 1024
DEFAULT_OPTIMIZATION_THRESHOLD = 100 * 1024**2


@dataclass(frozen=True)
class PageReport:
    path: str
    format: str
    size_bytes: int
    width: int | None
    height: int | None


@dataclass(frozen=True)
class ArchiveReport:
    path: str
    status: str
    size_bytes: int
    sha256: str | None
    page_count: int
    pages: tuple[PageReport, ...]
    metadata: dict[str, str]
    metadata_gaps: tuple[str, ...]
    error: str | None = None


@dataclass(frozen=True)
class DuplicateReport:
    sha256: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class PotentialDuplicateReport:
    series: str
    number: str
    volume: str
    year: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class AuditReport:
    library_id: str
    archive_count: int
    verified_count: int
    review_count: int
    missing_count: int
    archives: tuple[ArchiveReport, ...]
    review_items: tuple[tuple[str, str], ...]
    duplicate_hashes: tuple[DuplicateReport, ...]
    potential_same_issue_duplicates: tuple[PotentialDuplicateReport, ...]
    storage_by_image_format: dict[str, int]
    storage_by_series: dict[str, int]
    optimization_candidates: tuple[tuple[str, int], ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible structured report."""
        return asdict(self)

    def to_json(self) -> str:
        """Serialize the report deterministically for export."""
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


def _dimensions(data: bytes) -> tuple[int, int] | None:
    if data.startswith((b"II*\x00", b"MM\x00*")) and len(data) >= 8:
        byte_order = "little" if data[:2] == b"II" else "big"
        width = height = None
        offset = int.from_bytes(data[4:8], byte_order)
        if offset + 2 > len(data):
            return None
        count = int.from_bytes(data[offset : offset + 2], byte_order)
        for index in range(count):
            entry = offset + 2 + index * 12
            if entry + 12 > len(data):
                return None
            tag = int.from_bytes(data[entry : entry + 2], byte_order)
            kind = int.from_bytes(data[entry + 2 : entry + 4], byte_order)
            values = int.from_bytes(data[entry + 4 : entry + 8], byte_order)
            if tag not in (256, 257) or values != 1 or kind not in (3, 4):
                continue
            raw_value = data[entry + 8 : entry + 12]
            value = int.from_bytes(raw_value[:2] if kind == 3 else raw_value, byte_order)
            if tag == 256:
                width = value
            else:
                height = value
        if width and height:
            return width, height
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack_from(">II", data, 16)
        return (width, height) if width and height else None
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
        width, height = struct.unpack_from("<HH", data, 6)
        return (width, height) if width and height else None
    if data.startswith(b"BM") and len(data) >= 26:
        width, height = struct.unpack_from("<ii", data, 18)
        return (width, abs(height)) if width > 0 and height else None
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        if data[12:16] == b"VP8X" and len(data) >= 30:
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
            return width, height
        if data[12:16] == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
            return (width, height) if width and height else None
        if data[12:16] == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if len(data) >= 16 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        offset = data.find(b"ispe")
        if offset >= 4 and offset + 16 <= len(data):
            size = int.from_bytes(data[offset - 4 : offset], "big")
            if size < 20 or offset - 4 + size > len(data):
                return None
            width, height = struct.unpack_from(">II", data, offset + 8)
            return (width, height) if width and height else None
    if data.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 4 <= len(data):
            if data[offset] != 0xFF:
                offset += 1
                continue
            while offset < len(data) and data[offset] == 0xFF:
                offset += 1
            if offset >= len(data):
                break
            marker = data[offset]
            offset += 1
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            if offset + 2 > len(data):
                break
            length = int.from_bytes(data[offset : offset + 2], "big")
            if length < 2 or offset + length > len(data):
                break
            if marker in (
                0xC0,
                0xC1,
                0xC2,
                0xC3,
                0xC5,
                0xC6,
                0xC7,
                0xC9,
                0xCA,
                0xCB,
                0xCD,
                0xCE,
                0xCF,
            ):
                height, width = struct.unpack_from(">HH", data, offset + 3)
                return (width, height) if width and height else None
            offset += length
    return None


def _header_format(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "avif"
    return "unknown"


def _image_format(name: str) -> str | None:
    if name.endswith("/"):
        return None
    suffix = Path(name).suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        return None
    return {"jpeg": "jpg", "tif": "tiff"}.get(suffix[1:], suffix[1:])


def _issue_key(metadata: dict[str, str]) -> tuple[str, str, str, str] | None:
    series, number = metadata.get("Series", "").strip(), metadata.get("Number", "").strip()
    if not series or not number:
        return None
    normalized = tuple(
        unicodedata.normalize("NFC", value).casefold()
        for value in (
            series,
            number,
            metadata.get("Volume", "").strip(),
            metadata.get("Year", "").strip(),
        )
    )
    return normalized[0], normalized[1], normalized[2], normalized[3]


def run_audit(
    store: JobStore,
    library_id: str,
    *,
    settle: float = 300,
    optimization_threshold_bytes: int = DEFAULT_OPTIMIZATION_THRESHOLD,
) -> AuditReport:
    """Audit the Core inventory without modifying any library archive."""
    if type(optimization_threshold_bytes) is not int or optimization_threshold_bytes < 0:
        raise ValueError("Invalid optimization candidate threshold")
    root = store.library_root(library_id)
    inventory = store.scan_library(library_id, settle=settle, inspect=False)
    archives: list[ArchiveReport] = []
    review_items: list[tuple[str, str]] = []
    missing_count = 0
    format_sizes: dict[str, int] = defaultdict(int)
    series_sizes: dict[str, int] = defaultdict(int)
    same_issue: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
    uncertain_images: set[str] = set()

    for item in inventory:
        if item.status == "missing":
            missing_count += 1
            continue
        if item.status not in ("verified", "ready", "unchanged", "review"):
            reason = item.status
            review_items.append((item.relative_path, reason))
            archives.append(
                ArchiveReport(
                    item.relative_path,
                    "review",
                    item.fingerprint.size if item.fingerprint else 0,
                    None,
                    0,
                    (),
                    {},
                    (),
                    reason,
                )
            )
            continue

        path = root / item.relative_path
        current_name: str | None = None
        current_data = bytearray()
        page_dimensions: dict[str, tuple[int, int] | None] = {}
        page_formats: dict[str, str] = {}

        def finish_header() -> None:
            nonlocal current_name, current_data
            if current_name is not None:
                data = bytes(current_data)
                page_dimensions[current_name] = _dimensions(data)
                page_formats[current_name] = _header_format(data)
            current_name = None
            current_data = bytearray()

        def capture(name: str, chunk: bytes) -> None:
            nonlocal current_name, current_data
            if _image_format(name) is None:
                return
            if current_name != name:
                finish_header()
                current_name = name
            if len(current_data) < HEADER_BYTES:
                current_data.extend(chunk[: HEADER_BYTES - len(current_data)])

        try:
            if item.fingerprint is None or scheduling.fingerprint(path) != item.fingerprint:
                raise ValueError("Source changed after inventory observation")
            if path.suffix.lower() == ".cbz":
                snapshot = archive.inspect_archive(path, root, on_member_chunk=capture)
            else:
                snapshot = inspect_cbr(path, root, on_member_chunk=capture)
            if scheduling.fingerprint(path) != item.fingerprint:
                raise ValueError("Source changed during audit")
            finish_header()
            page_members = [
                (name, size)
                for name, size, _ in snapshot.members
                if _image_format(name) is not None
            ]
            pages = tuple(
                PageReport(
                    name,
                    page_formats.get(name, "unknown"),
                    size,
                    *(page_dimensions.get(name) or (None, None)),
                )
                for name, size in page_members
            )
            gaps = tuple(
                field for field in METADATA_FIELDS if not snapshot.tags.get(field, "").strip()
            )
            status = "verified"
            if not pages:
                review_items.append((item.relative_path, "No image pages found"))
            if pages and any(page.width is None or page.height is None for page in pages):
                uncertain_images.add(item.relative_path)
                review_items.append(
                    (item.relative_path, "One or more image resolutions could not be read")
                )
            if any(page.format != _image_format(page.path) for page in pages):
                uncertain_images.add(item.relative_path)
                review_items.append((item.relative_path, "Image header and filename format differ"))
            if snapshot.tags.get("SeriesSort") or snapshot.tags.get("LocalizedSeries"):
                review_items.append(
                    (item.relative_path, "Custom series grouping metadata needs review")
                )
            if (
                not snapshot.tags.get("Series", "").strip()
                or not snapshot.tags.get("Number", "").strip()
            ):
                review_items.append((item.relative_path, "Missing series or issue number metadata"))
            archive_report = ArchiveReport(
                item.relative_path,
                status,
                snapshot.source.size,
                snapshot.source.digest,
                len(pages),
                pages,
                dict(snapshot.tags),
                gaps,
            )
            archives.append(archive_report)
            series = snapshot.tags.get("Series", "").strip() or "(Unknown)"
            series_sizes[series] += snapshot.source.size
            for page in pages:
                format_sizes[page.format] += page.size_bytes
            issue_key = _issue_key(snapshot.tags)
            if issue_key is not None:
                same_issue[issue_key].append(item.relative_path)
        except Exception as exc:
            # Known archive validation errors have safe diagnostic text; unexpected
            # failures may contain absolute paths or sensitive metadata.
            message = str(exc)[:400] if isinstance(exc, ValueError) else type(exc).__name__
            review_items.append((item.relative_path, message))
            archives.append(
                ArchiveReport(
                    item.relative_path,
                    "review",
                    item.fingerprint.size if item.fingerprint else 0,
                    None,
                    0,
                    (),
                    {},
                    (),
                    message,
                )
            )

    digest_groups: dict[str, list[str]] = defaultdict(list)
    for item in archives:
        if item.status == "verified" and item.sha256:
            digest_groups[item.sha256].append(item.path)
    duplicates = tuple(
        DuplicateReport(digest, tuple(sorted(paths)))
        for digest, paths in sorted(digest_groups.items())
        if len(paths) > 1
    )
    for duplicate in duplicates:
        review_items.extend(
            (path, "Identical archive content; review before taking any action")
            for path in duplicate.paths
        )
    potential_duplicates = tuple(
        PotentialDuplicateReport(key[0], key[1], key[2], key[3], tuple(sorted(paths)))
        for key, paths in sorted(same_issue.items())
        if len(paths) > 1
    )
    for duplicate in potential_duplicates:
        review_items.extend(
            (path, "Potential same-issue duplicate; confirm issue identity")
            for path in duplicate.paths
        )
    candidates = tuple(
        sorted(
            (item.path, item.size_bytes)
            for item in archives
            if item.status == "verified"
            and item.page_count
            and item.path not in uncertain_images
            and item.size_bytes >= optimization_threshold_bytes
        )
    )
    return AuditReport(
        library_id=library_id,
        archive_count=sum(item.status != "missing" for item in inventory),
        verified_count=sum(item.status == "verified" for item in archives),
        review_count=len({path for path, _ in review_items}),
        missing_count=missing_count,
        archives=tuple(sorted(archives, key=lambda item: item.path)),
        review_items=tuple(sorted(set(review_items))),
        duplicate_hashes=duplicates,
        potential_same_issue_duplicates=potential_duplicates,
        storage_by_image_format=dict(sorted(format_sizes.items())),
        storage_by_series=dict(sorted(series_sizes.items())),
        optimization_candidates=candidates,
    )
