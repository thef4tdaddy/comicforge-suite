"""Quality-first image optimization using shared Core archive and CBR services (#12)."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

from comicforge.core import archive
from comicforge.core.jobs import JobStore
from comicforge.modules.optimize import cbr

_SCHEMA_VERSION = 1
_MAX_IMAGE_PIXELS = 100_000_000
_OPTIMIZABLE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
_FORMAT_TO_SUFFIX = {
    "webp": ".webp",
    "jpeg": ".jpg",
    "png": ".png",
}
_SUFFIX_TO_FORMAT = {
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".png": "png",
    ".webp": "webp",
}

TargetFormat = Literal["webp", "jpeg", "png", "preserve"]
CompressionMode = Literal["lossy", "lossless"]
CoverPolicy = Literal["preserve", "lossless", "same"]


@dataclass(frozen=True)
class OptimizationProfile:
    """Quality-first image optimization policy (lossless by default; lossy writes opt-in)."""

    target_format: TargetFormat = "webp"
    mode: CompressionMode = "lossless"
    allow_lossy: bool = False
    quality: int = 85
    cover_policy: CoverPolicy = "preserve"
    preserve_dimensions: bool = True
    skip_already_target_format: bool = True
    min_savings_percent: float = 5.0
    min_savings_bytes: int = 65_536
    min_psnr_db: float = 35.0
    webp_method: int = 4

    def __post_init__(self) -> None:
        if self.target_format not in ("webp", "jpeg", "png", "preserve"):
            raise ValueError("Unsupported target format")
        if self.mode not in ("lossy", "lossless"):
            raise ValueError("Unsupported compression mode")
        if type(self.allow_lossy) is not bool:
            raise ValueError("allow_lossy must be a boolean")
        if self.cover_policy not in ("preserve", "lossless", "same"):
            raise ValueError("Unsupported cover policy")
        if type(self.quality) is not int or not 50 <= self.quality <= 100:
            raise ValueError("Quality must be an integer between 50 and 100")
        if not 0.0 <= self.min_savings_percent <= 100.0:
            raise ValueError("Minimum savings percent must be between 0 and 100")
        if type(self.min_savings_bytes) is not int or self.min_savings_bytes < 0:
            raise ValueError("Minimum savings bytes must be non-negative")
        if self.min_psnr_db < 0.0:
            raise ValueError("Minimum PSNR must be non-negative")
        if type(self.webp_method) is not int or not 0 <= self.webp_method <= 6:
            raise ValueError("WebP method must be an integer between 0 and 6")


@dataclass(frozen=True)
class PageOutcome:
    source_name: str
    target_name: str
    status: str  # converted | kept | skipped
    reason: str | None
    bytes_before: int
    bytes_after: int
    dimensions: tuple[int, int] | None = None
    psnr_db: float | None = None


@dataclass(frozen=True)
class OptimizationResult:
    path: Path
    mode: Literal["preview", "write"]
    status: Literal["completed", "skipped", "failed"]
    reason: str | None
    source_sha256: str
    target_sha256: str | None
    bytes_before: int
    bytes_after: int
    bytes_saved: int
    savings_percent: float
    pages_total: int
    pages_converted: int
    pages_kept: int
    avg_psnr_db: float | None
    page_outcomes: tuple[PageOutcome, ...] = ()
    directory_synced: bool | None = None
    conversion_status: Literal["not_needed", "converted", "failed"] = "not_needed"
    optimization_status: Literal["completed", "skipped", "failed"] | None = None
    converted_path: Path | None = None
    cbr_source_removed: bool = False


@dataclass(frozen=True)
class BenchmarkEntry:
    name: str
    profile: OptimizationProfile
    status: str
    reason: str | None
    bytes_before: int
    bytes_after: int
    bytes_saved: int
    savings_percent: float
    pages_converted: int
    avg_psnr_db: float | None
    elapsed_ms: float = 0.0


def _require_pillow():
    try:
        from PIL import Image, ImageChops, ImageOps, ImageStat
    except ImportError as exc:
        raise RuntimeError("Image optimization requires the optimize extra and Pillow") from exc
    return Image, ImageChops, ImageOps, ImageStat


_NAT_CHUNK_RE = re.compile(r"(\d+)")


class _UnsafeArchiveOrder(ValueError):
    """Raised when safe reader-visible page order or cover identity cannot be established."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _natural_sort_key(name: str) -> tuple[tuple[tuple[int, Any], ...], ...]:
    """Natural case-insensitive sort key per archive path segment (matching comic readers)."""
    segments: list[tuple[tuple[int, Any], ...]] = []
    for part in Path(name).parts:
        chunks: list[tuple[int, Any]] = []
        for piece in _NAT_CHUNK_RE.split(part):
            if not piece:
                continue
            if piece.isdigit():
                chunks.append((0, int(piece)))
            else:
                chunks.append((1, piece.casefold()))
        segments.append(tuple(chunks))
    return tuple(segments)


def _resolve_cover_and_order(
    image_names: list[str], metadata_bytes: bytes | None
) -> tuple[list[str], str | None]:
    """Return reader-visible natural order and cover name; fail closed on ambiguous order/cover."""
    if not image_names:
        return [], None
    keyed = [(_natural_sort_key(n), n) for n in image_names]
    keys_only = [k for k, _ in keyed]
    if len(set(keys_only)) != len(keys_only):
        raise _UnsafeArchiveOrder("ambiguous_page_order")
    ordered = [n for _, n in sorted(keyed, key=lambda item: item[0])]

    if metadata_bytes is None:
        return ordered, ordered[0]

    try:
        root_el = ET.fromstring(metadata_bytes)
    except ET.ParseError:
        raise _UnsafeArchiveOrder("unsafe_cover_metadata") from None

    pages_el = None
    for child in root_el:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "Pages":
            pages_el = child
            break
    if pages_el is None:
        return ordered, ordered[0]

    front_cover_indices: list[int] = []
    for page_el in pages_el:
        tag = page_el.tag.rsplit("}", 1)[-1]
        if tag != "Page":
            continue
        page_type = (page_el.attrib.get("Type") or "").strip()
        tokens = {tok.casefold() for tok in re.split(r"[\s,]+", page_type) if tok}
        if "frontcover" not in tokens:
            continue
        raw_index = (page_el.attrib.get("Image") or "").strip()
        if not raw_index.isdigit():
            raise _UnsafeArchiveOrder("unsafe_cover_metadata")
        idx = int(raw_index)
        if not 0 <= idx < len(ordered):
            raise _UnsafeArchiveOrder("unsafe_cover_metadata")
        front_cover_indices.append(idx)

    if len(front_cover_indices) > 1:
        raise _UnsafeArchiveOrder("unsafe_cover_metadata")
    if len(front_cover_indices) == 1:
        return ordered, ordered[front_cover_indices[0]]
    return ordered, ordered[0]


def _decode_image_info(data: bytes) -> tuple[Any, bytes | None, int]:
    """Decode image with EXIF orientation applied; return (img, icc_profile, exif_orient)."""
    Image, _, ImageOps, _ = _require_pillow()
    prev_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
    try:
        with Image.open(io.BytesIO(data)) as raw:
            if getattr(raw, "is_animated", False) or getattr(raw, "n_frames", 1) > 1:
                raise ValueError("animated_image")
            icc_raw = raw.info.get("icc_profile")
            icc_profile = (
                bytes(icc_raw) if isinstance(icc_raw, (bytes, bytearray)) and icc_raw else None
            )
            orientation = 1
            try:
                exif = raw.getexif()
                if exif:
                    raw_orient = exif.get(274, 1)
                    if isinstance(raw_orient, int):
                        orientation = raw_orient
            except Exception:
                orientation = 1
            raw.load()
            try:
                img = ImageOps.exif_transpose(raw)
            except Exception as exc:
                if orientation != 1:
                    raise ValueError("orientation_not_preserved") from exc
                img = raw
            if img is raw:
                img = raw.copy()
            if icc_profile is not None:
                img.info["icc_profile"] = icc_profile
            return img, icc_profile, orientation
    finally:
        Image.MAX_IMAGE_PIXELS = prev_limit


def _decode_image(data: bytes):
    img, _, _ = _decode_image_info(data)
    return img


def _pixels_match_exact(original, converted) -> bool:
    """Verify exact decoded pixel and alpha equality (never relying on RGBA getbbox())."""
    if original.size != converted.size:
        return False
    has_alpha = "A" in original.getbands() or "A" in converted.getbands()
    compare_mode = "RGBA" if has_alpha else "RGB"
    return original.convert(compare_mode).tobytes() == converted.convert(compare_mode).tobytes()


def _compute_psnr(original, converted) -> float:
    """Compute PSNR measuring RGB error directly even when alpha is unchanged."""
    _, ImageChops, _, ImageStat = _require_pillow()
    has_alpha = "A" in original.getbands() or "A" in converted.getbands()

    rgb_a = original.convert("RGB")
    rgb_b = converted.convert("RGB")
    rgb_diff = ImageChops.difference(rgb_a, rgb_b)
    rgb_stat = ImageStat.Stat(rgb_diff)
    rgb_mse = sum(r * r for r in rgb_stat.rms) / 3.0

    effective_mse = rgb_mse
    if has_alpha:
        rgba_a = original.convert("RGBA")
        rgba_b = converted.convert("RGBA")
        rgba_diff = ImageChops.difference(rgba_a, rgba_b)
        rgba_stat = ImageStat.Stat(rgba_diff)
        rgba_mse = sum(r * r for r in rgba_stat.rms) / 4.0
        alpha_mse = rgba_stat.rms[3] ** 2
        effective_mse = max(rgb_mse, rgba_mse, alpha_mse)

    if effective_mse <= 0.0:
        return float("inf") if _pixels_match_exact(original, converted) else 0.0
    return 20.0 * math.log10(255.0 / math.sqrt(effective_mse))


def _encode_image(
    img,
    target_format: str,
    *,
    lossless: bool,
    quality: int,
    webp_method: int,
    icc_profile: bytes | None = None,
) -> bytes:
    buf = io.BytesIO()
    extra_kwargs: dict[str, Any] = {}
    if icc_profile:
        extra_kwargs["icc_profile"] = icc_profile
    if target_format == "webp":
        save_img = img if img.mode in ("RGB", "RGBA") else img.convert("RGB")
        if lossless:
            save_img.save(
                buf, format="WEBP", lossless=True, quality=100, method=webp_method, **extra_kwargs
            )
        else:
            save_img.save(
                buf,
                format="WEBP",
                lossless=False,
                quality=quality,
                method=webp_method,
                **extra_kwargs,
            )
    elif target_format == "jpeg":
        if "A" in img.getbands():
            raise ValueError("alpha_channel_incompatible_with_jpeg")
        save_img = img if img.mode in ("RGB", "L") else img.convert("RGB")
        save_img.save(
            buf, format="JPEG", quality=quality, optimize=True, progressive=True, **extra_kwargs
        )
    elif target_format == "png":
        save_img = img
        save_img.save(buf, format="PNG", optimize=True, compress_level=9, **extra_kwargs)
    else:
        raise ValueError("unsupported_target_format")
    return buf.getvalue()


def _optimize_page(
    name: str,
    data: bytes,
    profile: OptimizationProfile,
    *,
    is_cover: bool,
) -> tuple[str, bytes, PageOutcome]:
    suffix = Path(name).suffix.casefold()
    src_format = _SUFFIX_TO_FORMAT.get(suffix)
    if suffix not in _OPTIMIZABLE_SUFFIXES or src_format is None:
        return (
            name,
            data,
            PageOutcome(name, name, "skipped", "unsupported_format", len(data), len(data)),
        )

    if is_cover and profile.cover_policy == "preserve":
        return (
            name,
            data,
            PageOutcome(name, name, "kept", "cover_preserved", len(data), len(data)),
        )

    lossless = profile.mode == "lossless" or (is_cover and profile.cover_policy == "lossless")
    target_fmt = src_format if profile.target_format == "preserve" else profile.target_format
    if lossless and target_fmt == "jpeg":
        # JPEG has no lossless re-encode in Pillow; preserve original bytes.
        return (
            name,
            data,
            PageOutcome(name, name, "kept", "lossless_jpeg_unsupported", len(data), len(data)),
        )
    if (
        profile.skip_already_target_format
        and profile.target_format != "preserve"
        and src_format == target_fmt
    ):
        return (
            name,
            data,
            PageOutcome(name, name, "skipped", "already_target_format", len(data), len(data)),
        )

    try:
        orig_img, orig_icc, _ = _decode_image_info(data)
    except ValueError as exc:
        msg = str(exc)
        reason = (
            msg if msg in ("animated_image", "orientation_not_preserved") else "unreadable_image"
        )
        return (
            name,
            data,
            PageOutcome(name, name, "skipped", reason, len(data), len(data)),
        )
    except Exception:
        return (
            name,
            data,
            PageOutcome(name, name, "skipped", "unreadable_image", len(data), len(data)),
        )

    orig_dims = orig_img.size
    try:
        encoded = _encode_image(
            orig_img,
            target_fmt,
            lossless=lossless,
            quality=profile.quality,
            webp_method=profile.webp_method,
            icc_profile=orig_icc,
        )
    except ValueError as exc:
        return (
            name,
            data,
            PageOutcome(name, name, "kept", str(exc), len(data), len(data), orig_dims),
        )

    if len(encoded) >= len(data):
        return (
            name,
            data,
            PageOutcome(name, name, "kept", "no_page_savings", len(data), len(data), orig_dims),
        )

    # Decode converted bytes to verify decodability, dimensions, ICC, orientation, and quality.
    try:
        conv_img, conv_icc, conv_orientation = _decode_image_info(encoded)
    except Exception:
        return (
            name,
            data,
            PageOutcome(
                name, name, "kept", "converted_decode_failed", len(data), len(data), orig_dims
            ),
        )

    if orig_icc is not None and conv_icc != orig_icc:
        return (
            name,
            data,
            PageOutcome(
                name, name, "kept", "icc_profile_not_preserved", len(data), len(data), orig_dims
            ),
        )

    if conv_orientation != 1:
        return (
            name,
            data,
            PageOutcome(
                name, name, "kept", "orientation_not_preserved", len(data), len(data), orig_dims
            ),
        )

    if profile.preserve_dimensions and conv_img.size != orig_dims:
        return (
            name,
            data,
            PageOutcome(name, name, "kept", "dimension_mismatch", len(data), len(data), orig_dims),
        )

    if lossless:
        if not _pixels_match_exact(orig_img, conv_img):
            return (
                name,
                data,
                PageOutcome(
                    name,
                    name,
                    "kept",
                    "lossless_verification_failed",
                    len(data),
                    len(data),
                    orig_dims,
                ),
            )
        psnr = float("inf")
    else:
        psnr = _compute_psnr(orig_img, conv_img)
        if psnr < profile.min_psnr_db:
            return (
                name,
                data,
                PageOutcome(
                    name,
                    name,
                    "kept",
                    "quality_below_threshold",
                    len(data),
                    len(data),
                    orig_dims,
                    psnr,
                ),
            )

    new_suffix = _FORMAT_TO_SUFFIX[target_fmt]
    target_name = str(Path(name).with_suffix(new_suffix)) if suffix != new_suffix else name
    return (
        target_name,
        encoded,
        PageOutcome(
            name,
            target_name,
            "converted",
            None,
            len(data),
            len(encoded),
            orig_dims,
            None if math.isinf(psnr) else round(psnr, 2),
        ),
    )


def _is_image_member(name: str) -> bool:
    return not name.endswith("/") and Path(name).suffix.casefold() in cbr.IMAGE_SUFFIXES


def _run_cbz_optimization(
    path: Path,
    root: Path,
    state_dir: Path | None,
    profile: OptimizationProfile,
    *,
    write: bool,
    before_publish: Callable[[], None] | None,
    limits: archive.ArchiveLimits,
) -> OptimizationResult:
    _require_pillow()
    source = archive._source(path, root)
    snapshot = archive.inspect_archive(source, root, limits=limits)
    bytes_before = snapshot.source.size

    if write:
        if state_dir is None:
            raise ValueError("State directory is required for optimization writes")
        lock_dir = archive._state_dir(state_dir, root)
        lock_cm = archive._writer_lock(source, lock_dir)
    else:
        lock_cm = None

    def _execute() -> OptimizationResult:
        live_snap = archive.inspect_archive(source, root, limits=limits)
        if live_snap.source != snapshot.source:
            raise ValueError("Source changed before optimization")

        required = sum(size for _, size, _ in live_snap.members) + live_snap.source.size + 1024**2
        stage_dir = source.parent if write else Path(tempfile.gettempdir()).resolve()
        if shutil.disk_usage(stage_dir).free < required + limits.reserve_bytes:
            raise ValueError("Insufficient optimization working space")

        fd, temp_name = tempfile.mkstemp(prefix=".comicforge-opt-", suffix=".cbz", dir=stage_dir)
        os.close(fd)
        temp = Path(temp_name)
        try:
            page_outcomes: list[PageOutcome] = []
            expected_non_images: list[tuple[str, int, str]] = []
            expected_page_dims: dict[str, tuple[int, int]] = {}

            archive._check_directory_budget(source, limits)
            with zipfile.ZipFile(source) as src:
                archive._validate_members(src, limits)
                infos = src.infolist()
                image_names = [
                    info.filename
                    for info in infos
                    if not info.is_dir()
                    and info.filename != archive.METADATA
                    and _is_image_member(info.filename)
                ]
                try:
                    reader_order, cover_name = _resolve_cover_and_order(
                        image_names, live_snap.metadata
                    )
                except _UnsafeArchiveOrder as exc:
                    return OptimizationResult(
                        path=source,
                        mode="write" if write else "preview",
                        status="skipped",
                        reason=exc.reason,
                        source_sha256=live_snap.source.digest,
                        target_sha256=None,
                        bytes_before=bytes_before,
                        bytes_after=bytes_before,
                        bytes_saved=0,
                        savings_percent=0.0,
                        pages_total=len(image_names),
                        pages_converted=0,
                        pages_kept=len(image_names),
                        avg_psnr_db=None,
                        optimization_status="skipped",
                    )

                all_source_keys = {archive._member_key(info.filename) for info in infos}
                non_image_keys = {
                    archive._member_key(info.filename)
                    for info in infos
                    if info.is_dir()
                    or info.filename == archive.METADATA
                    or not _is_image_member(info.filename)
                }
                claimed_target_keys: set[str] = set(non_image_keys)

                # First pass: optimize images and guard against collisions with any archive member.
                planned_images: dict[str, tuple[str, bytes, PageOutcome]] = {}
                raw_images: dict[str, bytes] = {}
                for info in infos:
                    name = info.filename
                    if info.is_dir() or name == archive.METADATA or not _is_image_member(name):
                        continue
                    raw = src.read(info)
                    raw_images[name] = raw
                    target_name, out_bytes, outcome = _optimize_page(
                        name, raw, profile, is_cover=(name == cover_name)
                    )
                    src_key = archive._member_key(name)
                    target_key = archive._member_key(target_name)
                    collides_other_source = target_key != src_key and target_key in all_source_keys
                    if target_key in claimed_target_keys or collides_other_source:
                        target_name = name
                        out_bytes = raw
                        target_key = src_key
                        outcome = PageOutcome(
                            name,
                            name,
                            "kept",
                            "target_name_collision",
                            len(raw),
                            len(raw),
                            outcome.dimensions,
                        )
                    claimed_target_keys.add(target_key)
                    planned_images[name] = (target_name, out_bytes, outcome)

                # Verify reader-visible natural sort order is preserved after extension renames.
                # If a rename would change relative order (e.g. mixed extensions on same stem),
                # revert the renamed page to its original name/bytes; if still unsafe, skip archive.
                def _order_preserved() -> bool:
                    mapped = [planned_images[n][0] for n in reader_order]
                    keys = [_natural_sort_key(m) for m in mapped]
                    if len(set(keys)) != len(keys):
                        return False
                    return mapped == [m for _, m in sorted(zip(keys, mapped), key=lambda x: x[0])]

                if not _order_preserved():
                    for n in reader_order:
                        t_name, _, out = planned_images[n]
                        if t_name == n:
                            continue
                        raw = raw_images[n]
                        planned_images[n] = (
                            n,
                            raw,
                            PageOutcome(
                                n,
                                n,
                                "kept",
                                "page_order_not_preserved",
                                len(raw),
                                len(raw),
                                out.dimensions,
                            ),
                        )
                        if _order_preserved():
                            break
                    if not _order_preserved():
                        return OptimizationResult(
                            path=source,
                            mode="write" if write else "preview",
                            status="skipped",
                            reason="page_order_not_preserved",
                            source_sha256=live_snap.source.digest,
                            target_sha256=None,
                            bytes_before=bytes_before,
                            bytes_after=bytes_before,
                            bytes_saved=0,
                            savings_percent=0.0,
                            pages_total=len(reader_order),
                            pages_converted=0,
                            pages_kept=len(reader_order),
                            avg_psnr_db=None,
                            optimization_status="skipped",
                        )

                # Second pass: write staged CBZ preserving metadata, non-images, and ZIP comment.
                with zipfile.ZipFile(temp, "w", allowZip64=True) as dst:
                    dst.comment = src.comment
                    for info in infos:
                        name = info.filename
                        if name == archive.METADATA:
                            meta_bytes = src.read(info)
                            dst.writestr(name, meta_bytes, compress_type=zipfile.ZIP_DEFLATED)
                            continue
                        if info.is_dir():
                            dst.writestr(name, b"")
                            expected_non_images.append((name, 0, hashlib.sha256(b"").hexdigest()))
                            continue
                        if not _is_image_member(name):
                            raw = src.read(info)
                            dst.writestr(name, raw, compress_type=zipfile.ZIP_DEFLATED)
                            expected_non_images.append(
                                (name, len(raw), hashlib.sha256(raw).hexdigest())
                            )
                            continue

                        target_name, out_bytes, outcome = planned_images[name]
                        compress = (
                            zipfile.ZIP_STORED
                            if Path(target_name).suffix.casefold()
                            in (".jpg", ".jpeg", ".webp", ".png")
                            else zipfile.ZIP_DEFLATED
                        )
                        dst.writestr(target_name, out_bytes, compress_type=compress)
                        page_outcomes.append(outcome)
                        if outcome.status == "converted" and outcome.dimensions is not None:
                            expected_page_dims[target_name] = outcome.dimensions

            pages_total = len(page_outcomes)
            pages_converted = sum(1 for p in page_outcomes if p.status == "converted")
            pages_kept = pages_total - pages_converted
            psnrs = [p.psnr_db for p in page_outcomes if p.psnr_db is not None]
            avg_psnr = round(sum(psnrs) / len(psnrs), 2) if psnrs else None

            if pages_converted == 0:
                reason = (
                    "already_optimized"
                    if all(
                        p.reason in ("already_target_format", "cover_preserved")
                        for p in page_outcomes
                    )
                    else "no_eligible_pages"
                )
                return OptimizationResult(
                    path=source,
                    mode="write" if write else "preview",
                    status="skipped",
                    reason=reason,
                    source_sha256=live_snap.source.digest,
                    target_sha256=None,
                    bytes_before=bytes_before,
                    bytes_after=bytes_before,
                    bytes_saved=0,
                    savings_percent=0.0,
                    pages_total=pages_total,
                    pages_converted=0,
                    pages_kept=pages_kept,
                    avg_psnr_db=avg_psnr,
                    page_outcomes=tuple(page_outcomes),
                    optimization_status="skipped",
                )

            # Verify staged archive integrity, metadata, non-image bytes, page count & decodability.
            staged_root = root if write else stage_dir
            staged_snap = archive.inspect_archive(temp, staged_root, limits=limits)
            if (
                staged_snap.metadata != live_snap.metadata
                or staged_snap.comment != live_snap.comment
            ):
                raise ValueError("Metadata or archive comment verification failed")
            staged_non_images = [m for m in staged_snap.members if not _is_image_member(m[0])]
            if staged_non_images != expected_non_images:
                raise ValueError("Non-image member verification failed")
            staged_images = [m[0] for m in staged_snap.members if _is_image_member(m[0])]
            expected_image_order = [p.target_name for p in page_outcomes]
            if staged_images != expected_image_order:
                raise ValueError("Page order or page count verification failed")
            expected_reader_order = [planned_images[n][0] for n in reader_order]
            staged_reader_order = sorted(staged_images, key=_natural_sort_key)
            if staged_reader_order != expected_reader_order:
                raise ValueError("Reader-visible page order verification failed")

            with zipfile.ZipFile(temp) as verify_zip:
                for target_name, dims in expected_page_dims.items():
                    decoded = _decode_image(verify_zip.read(target_name))
                    if profile.preserve_dimensions and decoded.size != dims:
                        raise ValueError("Staged image dimension verification failed")

            bytes_after = staged_snap.source.size
            bytes_saved = bytes_before - bytes_after
            savings_pct = (
                round((bytes_saved / bytes_before) * 100.0, 2) if bytes_before > 0 else 0.0
            )

            if (
                bytes_saved <= 0
                or bytes_saved < profile.min_savings_bytes
                or savings_pct < profile.min_savings_percent
            ):
                return OptimizationResult(
                    path=source,
                    mode="write" if write else "preview",
                    status="skipped",
                    reason="insignificant_savings",
                    source_sha256=live_snap.source.digest,
                    target_sha256=None,
                    bytes_before=bytes_before,
                    bytes_after=bytes_after,
                    bytes_saved=max(0, bytes_saved),
                    savings_percent=max(0.0, savings_pct),
                    pages_total=pages_total,
                    pages_converted=pages_converted,
                    pages_kept=pages_kept,
                    avg_psnr_db=avg_psnr,
                    page_outcomes=tuple(page_outcomes),
                    optimization_status="skipped",
                )

            if not write:
                return OptimizationResult(
                    path=source,
                    mode="preview",
                    status="completed",
                    reason=None,
                    source_sha256=live_snap.source.digest,
                    target_sha256=staged_snap.source.digest,
                    bytes_before=bytes_before,
                    bytes_after=bytes_after,
                    bytes_saved=bytes_saved,
                    savings_percent=savings_pct,
                    pages_total=pages_total,
                    pages_converted=pages_converted,
                    pages_kept=pages_kept,
                    avg_psnr_db=avg_psnr,
                    page_outcomes=tuple(page_outcomes),
                    optimization_status="completed",
                )

            # Atomic replacement through shared Core archive service.
            target_digest, synced = archive.replace_archive(
                source,
                temp,
                root,
                live_snap.source,
                write=True,
                before_publish=before_publish,
                limits=limits,
            )
            return OptimizationResult(
                path=source,
                mode="write",
                status="completed",
                reason=None,
                source_sha256=live_snap.source.digest,
                target_sha256=target_digest,
                bytes_before=bytes_before,
                bytes_after=bytes_after,
                bytes_saved=bytes_saved,
                savings_percent=savings_pct,
                pages_total=pages_total,
                pages_converted=pages_converted,
                pages_kept=pages_kept,
                avg_psnr_db=avg_psnr,
                page_outcomes=tuple(page_outcomes),
                directory_synced=synced,
                optimization_status="completed",
            )
        finally:
            temp.unlink(missing_ok=True)

    if lock_cm is not None:
        with lock_cm:
            return _execute()
    return _execute()


def optimize_archive(
    path: Path,
    root: Path,
    profile: OptimizationProfile = OptimizationProfile(),
    *,
    state_dir: Path | None = None,
    write: bool = False,
    remove_cbr_source: bool = False,
    before_publish: Callable[[], None] | None = None,
    limits: archive.ArchiveLimits = archive.DEFAULT_LIMITS,
) -> OptimizationResult:
    """Preview or apply quality-first image optimization; reuses #32 CBR conversion for .cbr."""
    if type(write) is not bool or type(remove_cbr_source) is not bool:
        raise PermissionError("Explicit boolean write authorization required")
    if remove_cbr_source and not write:
        raise PermissionError("Removing CBR source requires write=True")
    if write and profile.mode == "lossy" and not profile.allow_lossy:
        raise PermissionError("Lossy optimization writes require explicit allow_lossy=True opt-in")

    suffix = path.suffix.casefold()
    if suffix == ".cbr":
        plan = cbr.plan_conversion(path, root, limits=limits)
        if not write:
            # Preview conversion through #32 without mutating source or publishing a CBZ.
            return OptimizationResult(
                path=plan.source,
                mode="preview",
                status="skipped",
                reason="cbr_conversion_required_first",
                source_sha256=plan.identity.digest,
                target_sha256=None,
                bytes_before=plan.identity.size,
                bytes_after=plan.identity.size,
                bytes_saved=0,
                savings_percent=0.0,
                pages_total=sum(1 for m in plan.members if _is_image_member(m[0])),
                pages_converted=0,
                pages_kept=sum(1 for m in plan.members if _is_image_member(m[0])),
                avg_psnr_db=None,
                conversion_status="not_needed",
                optimization_status="skipped",
            )
        if state_dir is None:
            raise ValueError("State directory is required for CBR conversion and optimization")
        # Convert CBR -> CBZ first while keeping the CBR original intact until verified.
        conv = cbr.convert_cbr(
            plan,
            root,
            state_dir,
            write=True,
            remove_source=False,
            before_publish=before_publish,
            limits=limits,
        )
        try:
            opt = _run_cbz_optimization(
                conv.target,
                root,
                state_dir,
                profile,
                write=True,
                before_publish=before_publish,
                limits=limits,
            )
        except Exception as exc:
            # Conversion left a usable CBZ; keep CBR original and report failure accurately.
            cbz_size = conv.target.stat().st_size if conv.target.is_file() else 0
            page_count = sum(1 for m in plan.members if _is_image_member(m[0]))
            return OptimizationResult(
                path=conv.target,
                mode="write",
                status="failed",
                reason=f"optimization_failed:{type(exc).__name__}",
                source_sha256=plan.identity.digest,
                target_sha256=conv.target_sha256,
                bytes_before=plan.identity.size,
                bytes_after=cbz_size,
                bytes_saved=max(0, plan.identity.size - cbz_size),
                savings_percent=(
                    round((max(0, plan.identity.size - cbz_size) / plan.identity.size) * 100.0, 2)
                    if plan.identity.size > 0
                    else 0.0
                ),
                pages_total=page_count,
                pages_converted=0,
                pages_kept=page_count,
                avg_psnr_db=None,
                directory_synced=conv.directory_synced,
                conversion_status="converted",
                optimization_status="failed",
                converted_path=conv.target,
                cbr_source_removed=False,
            )

        cbr_removed = False
        removal_error: str | None = None
        if remove_cbr_source:
            try:
                live_id = archive._identity(plan.source)
                if live_id != plan.identity:
                    removal_error = "cbr_source_changed_before_removal"
                else:
                    plan.source.unlink()
                    cbr_removed = True
            except OSError:
                removal_error = "cbr_source_removal_failed"

        final_reason = removal_error or opt.reason
        final_target_sha = opt.target_sha256 or conv.target_sha256
        return replace(
            opt,
            reason=final_reason,
            target_sha256=final_target_sha,
            directory_synced=(
                opt.directory_synced if opt.directory_synced is not None else conv.directory_synced
            ),
            conversion_status="converted",
            optimization_status=opt.status,
            converted_path=conv.target,
            cbr_source_removed=cbr_removed,
        )

    return _run_cbz_optimization(
        path,
        root,
        state_dir,
        profile,
        write=write,
        before_publish=before_publish,
        limits=limits,
    )


def default_benchmark_profiles() -> list[tuple[str, OptimizationProfile]]:
    """Representative quality-first profiles for dry-run benchmarking."""
    return [
        (
            "webp-lossless",
            OptimizationProfile(
                target_format="webp",
                mode="lossless",
                cover_policy="lossless",
                min_savings_bytes=0,
                min_savings_percent=0.0,
            ),
        ),
        (
            "webp-q85-preserve-cover",
            OptimizationProfile(
                target_format="webp",
                mode="lossy",
                quality=85,
                cover_policy="preserve",
                min_savings_bytes=0,
                min_savings_percent=0.0,
            ),
        ),
        (
            "webp-q90-preserve-cover",
            OptimizationProfile(
                target_format="webp",
                mode="lossy",
                quality=90,
                cover_policy="preserve",
                min_savings_bytes=0,
                min_savings_percent=0.0,
            ),
        ),
        (
            "jpeg-q88-preserve-cover",
            OptimizationProfile(
                target_format="jpeg",
                mode="lossy",
                quality=88,
                cover_policy="preserve",
                min_savings_bytes=0,
                min_savings_percent=0.0,
            ),
        ),
    ]


def benchmark_archive(
    path: Path,
    root: Path,
    profiles: list[tuple[str, OptimizationProfile]] | None = None,
    *,
    limits: archive.ArchiveLimits = archive.DEFAULT_LIMITS,
) -> list[BenchmarkEntry]:
    """Dry-run benchmark across profiles; never mutates the archive."""
    entries: list[BenchmarkEntry] = []
    for name, prof in profiles or default_benchmark_profiles():
        t0 = time.perf_counter()
        res = optimize_archive(path, root, prof, write=False, limits=limits)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        entries.append(
            BenchmarkEntry(
                name=name,
                profile=prof,
                status=res.status,
                reason=res.reason,
                bytes_before=res.bytes_before,
                bytes_after=res.bytes_after,
                bytes_saved=res.bytes_saved,
                savings_percent=res.savings_percent,
                pages_converted=res.pages_converted,
                avg_psnr_db=res.avg_psnr_db,
                elapsed_ms=elapsed_ms,
            )
        )
    return entries


class OptimizationService:
    """Durable byte-savings and processing history backed by the shared Core SQLite DB."""

    def __init__(
        self,
        jobs: JobStore,
        *,
        clock: Callable[[], float] | None = None,
        limits: archive.ArchiveLimits = archive.DEFAULT_LIMITS,
    ) -> None:
        self.jobs = jobs
        self._clock = clock or jobs.clock
        self._limits = limits
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS forgeoptimize_schema (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                version INTEGER NOT NULL
            )""")
            db.execute(
                "INSERT OR IGNORE INTO forgeoptimize_schema VALUES (1,?)", (_SCHEMA_VERSION,)
            )
            if (
                db.execute("SELECT version FROM forgeoptimize_schema WHERE singleton=1").fetchone()[
                    0
                ]
                != _SCHEMA_VERSION
            ):
                raise ValueError("Unsupported ForgeOptimize schema")
            db.execute("""CREATE TABLE IF NOT EXISTS forgeoptimize_history (
                id TEXT PRIMARY KEY,
                library_id TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                source_sha256 TEXT,
                target_sha256 TEXT,
                bytes_before INTEGER NOT NULL,
                bytes_after INTEGER NOT NULL,
                bytes_saved INTEGER NOT NULL,
                pages_total INTEGER NOT NULL,
                pages_converted INTEGER NOT NULL,
                pages_kept INTEGER NOT NULL,
                profile_json TEXT NOT NULL,
                created REAL NOT NULL
            )""")

    def run(
        self,
        library_id: str,
        relative_path: str,
        profile: OptimizationProfile = OptimizationProfile(),
        *,
        write: bool = False,
        remove_cbr_source: bool = False,
    ) -> OptimizationResult:
        root = self.jobs.library_root(library_id)
        target = root / relative_path
        now = self._clock()
        rec_id = uuid.uuid4().hex
        profile_json = json.dumps(asdict(profile), sort_keys=True, allow_nan=False)
        try:
            result = optimize_archive(
                target,
                root,
                profile,
                state_dir=self.jobs.archive_state if write else None,
                write=write,
                remove_cbr_source=remove_cbr_source,
                limits=self._limits,
            )
        except Exception as exc:
            reason = type(exc).__name__
            with self.jobs._connect() as db:
                db.execute(
                    """INSERT INTO forgeoptimize_history VALUES (
                        ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                    )""",
                    (
                        rec_id,
                        library_id,
                        relative_path,
                        "write" if write else "preview",
                        "failed",
                        reason,
                        None,
                        None,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        profile_json,
                        now,
                    ),
                )
            raise

        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO forgeoptimize_history VALUES (
                    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                )""",
                (
                    rec_id,
                    library_id,
                    relative_path,
                    result.mode,
                    result.status,
                    result.reason,
                    result.source_sha256,
                    result.target_sha256,
                    result.bytes_before,
                    result.bytes_after,
                    result.bytes_saved,
                    result.pages_total,
                    result.pages_converted,
                    result.pages_kept,
                    profile_json,
                    now,
                ),
            )
        return result

    def history(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("Invalid history limit")
        with self.jobs._connect() as db:
            rows = db.execute(
                "SELECT * FROM forgeoptimize_history ORDER BY created DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": r["id"],
                "library_id": r["library_id"],
                "relative_path": r["relative_path"],
                "mode": r["mode"],
                "status": r["status"],
                "reason": r["reason"],
                "source_sha256": r["source_sha256"],
                "target_sha256": r["target_sha256"],
                "bytes_before": r["bytes_before"],
                "bytes_after": r["bytes_after"],
                "bytes_saved": r["bytes_saved"],
                "pages_total": r["pages_total"],
                "pages_converted": r["pages_converted"],
                "pages_kept": r["pages_kept"],
                "profile": json.loads(r["profile_json"]),
                "created": r["created"],
            }
            for r in rows
        ]

    def summary(self) -> dict[str, Any]:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT
                    COUNT(*) AS total_runs,
                    COALESCE(SUM(CASE WHEN mode='write' AND status='completed'
                        THEN bytes_before ELSE 0 END), 0) AS write_bytes_before,
                    COALESCE(SUM(CASE WHEN mode='write' AND status='completed'
                        THEN bytes_after ELSE 0 END), 0) AS write_bytes_after,
                    COALESCE(SUM(CASE WHEN mode='write' AND status='completed'
                        THEN bytes_saved ELSE 0 END), 0) AS write_bytes_saved,
                    COALESCE(SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END), 0) AS completed,
                    COALESCE(SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END), 0) AS skipped,
                    COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed
                FROM forgeoptimize_history"""
            ).fetchone()
        return {
            "total_runs": row["total_runs"],
            "completed": row["completed"],
            "skipped": row["skipped"],
            "failed": row["failed"],
            "write_bytes_before": row["write_bytes_before"],
            "write_bytes_after": row["write_bytes_after"],
            "write_bytes_saved": row["write_bytes_saved"],
        }
