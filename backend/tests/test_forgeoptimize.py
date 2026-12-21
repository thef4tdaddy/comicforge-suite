"""Tests for ForgeOptimize quality-first image compression (#12)."""

from __future__ import annotations

import io
import math
import os
import time
import zipfile
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw

from comicforge.core import archive
from comicforge.core.flows import Flow, FlowStore
from comicforge.core.jobs import JobStore
from comicforge.modules.flow_plugins import builtins
from comicforge.modules.optimize import (
    OptimizationProfile,
    OptimizationService,
    benchmark_archive,
    optimize_archive,
)


def _synthetic_page(
    fmt: str,
    *,
    size: tuple[int, int] = (512, 768),
    seed: int = 0,
    rgba: bool = False,
    quality: int = 98,
) -> bytes:
    """Generate a deterministic non-copyrighted synthetic color comic-like test page."""
    w, h = size
    # Smooth 2D color shading with subtle deterministic variation (realistic painted comic art).
    data = bytearray(w * h * (4 if rgba else 3))
    idx = 0
    s = (seed * 13) % 40
    for y in range(h):
        gy = (y * 160) // h
        for x in range(w):
            gx = (x * 160) // w
            r = 30 + gx + s
            g = 40 + gy + (s // 2)
            b = 200 - (gy // 2) - (s // 2)
            data[idx] = r
            data[idx + 1] = g
            data[idx + 2] = b
            if rgba:
                data[idx + 3] = 240
                idx += 4
            else:
                idx += 3
    img = Image.frombytes("RGBA" if rgba else "RGB", (w, h), bytes(data))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, w - 20, h // 2 - 10], outline=(15, 15, 15), width=4)
    draw.rectangle([20, h // 2 + 10, w - 20, h - 20], outline=(15, 15, 15), width=4)
    draw.ellipse([80, 80, w - 80, h // 2 - 40], fill=(195, 75, 65), outline=(20, 20, 20), width=3)

    buf = io.BytesIO()
    if fmt == "PNG":
        img.save(buf, format="PNG", compress_level=1)
    elif fmt == "JPEG":
        img.convert("RGB").save(buf, format="JPEG", quality=quality, subsampling=0)
    elif fmt == "WEBP":
        img.save(buf, format="WEBP", quality=quality)
    else:
        raise ValueError(fmt)
    return buf.getvalue()


def _make_cbz(
    path: Path,
    members: list[tuple[str, bytes]],
    *,
    comic_info: bytes | None = None,
    comment: bytes = b"comicforge-test",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.comment = comment
        for name, data in members:
            zf.writestr(name, data)
        if comic_info is not None:
            zf.writestr("ComicInfo.xml", comic_info)
    return path


SAMPLE_XML = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b"<ComicInfo><Series>Test Series</Series><Number>1</Number></ComicInfo>"
)


def test_dry_run_benchmark_demonstrates_savings_without_mutation(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    cbz = _make_cbz(
        root / "issue1.cbz",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=0)),
            ("001.png", _synthetic_page("PNG", seed=1)),
            ("002.jpg", _synthetic_page("JPEG", seed=2, quality=98)),
        ],
        comic_info=SAMPLE_XML,
    )
    before = cbz.read_bytes()

    entries = benchmark_archive(cbz, root)
    assert cbz.read_bytes() == before  # benchmark is strictly read-only

    by_name = {e.name: e for e in entries}
    assert by_name["webp-q85-preserve-cover"].status == "completed"
    assert by_name["webp-q85-preserve-cover"].bytes_saved > 0
    assert by_name["webp-q85-preserve-cover"].avg_psnr_db is not None
    assert by_name["webp-q85-preserve-cover"].avg_psnr_db >= 35.0
    assert by_name["webp-lossless"].status == "completed"
    assert by_name["webp-lossless"].bytes_saved > 0


def test_preview_and_verified_write_preserve_cover_order_metadata_and_non_images(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    cover_bytes = _synthetic_page("PNG", seed=0)
    page1_bytes = _synthetic_page("PNG", seed=1)
    page2_bytes = _synthetic_page("JPEG", seed=2, quality=98)
    note_bytes = b"scan notes: preserve verbatim\n"

    cbz = _make_cbz(
        root / "Series" / "issue1.cbz",
        [
            ("000_cover.png", cover_bytes),
            ("001_page.png", page1_bytes),
            ("002_page.jpg", page2_bytes),
            ("notes.txt", note_bytes),
        ],
        comic_info=SAMPLE_XML,
        comment=b"keep-comment",
    )
    original_bytes = cbz.read_bytes()
    profile = OptimizationProfile(
        target_format="webp",
        mode="lossy",
        allow_lossy=True,
        quality=85,
        cover_policy="preserve",
        min_savings_bytes=1024,
        min_savings_percent=5.0,
    )

    # Preview never modifies the archive.
    prev = optimize_archive(cbz, root, profile, write=False)
    assert prev.mode == "preview"
    assert prev.status == "completed"
    assert prev.bytes_saved > 0
    assert prev.pages_total == 3
    assert prev.pages_converted == 2
    assert prev.pages_kept == 1
    assert cbz.read_bytes() == original_bytes

    # Explicit write replaces atomically through shared Core archive service.
    res = optimize_archive(cbz, root, profile, state_dir=state, write=True)
    assert res.mode == "write"
    assert res.status == "completed"
    assert res.directory_synced is True
    assert res.bytes_after < res.bytes_before
    assert res.target_sha256 == archive.sha256(cbz)

    snap = archive.inspect_archive(cbz, root)
    assert snap.metadata == SAMPLE_XML
    assert snap.comment == b"keep-comment"
    member_names = [name for name, _, _ in snap.members]
    assert member_names == ["000_cover.png", "001_page.webp", "002_page.webp", "notes.txt"]

    with zipfile.ZipFile(cbz) as zf:
        assert zf.read("000_cover.png") == cover_bytes  # cover preserved byte-for-byte!
        assert zf.read("notes.txt") == note_bytes  # non-image preserved byte-for-byte!
        for page_name in ("001_page.webp", "002_page.webp"):
            with Image.open(io.BytesIO(zf.read(page_name))) as img:
                assert img.format == "WEBP"
                assert img.size == (512, 768)


def test_lossless_mode_is_pixel_exact(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    page_bytes = _synthetic_page("PNG", seed=3)
    cbz = _make_cbz(
        root / "lossless.cbz",
        [("001.png", page_bytes), ("002.png", _synthetic_page("PNG", seed=4))],
    )
    profile = OptimizationProfile(
        target_format="webp",
        mode="lossless",
        cover_policy="lossless",
        min_savings_bytes=1024,
        min_savings_percent=1.0,
    )
    res = optimize_archive(cbz, root, profile, state_dir=state, write=True)
    assert res.status == "completed"
    assert res.pages_converted == 2
    assert res.bytes_saved > 0

    with zipfile.ZipFile(cbz) as zf:
        orig = Image.open(io.BytesIO(page_bytes)).convert("RGB")
        conv = Image.open(io.BytesIO(zf.read("001.webp"))).convert("RGB")
        assert ImageChops.difference(orig, conv).getbbox() is None


def test_skips_already_optimized_insignificant_savings_quality_and_unsupported(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()

    # 1. Already WebP -> skipped without re-encoding.
    webp_cbz = _make_cbz(
        root / "already.cbz",
        [("001.webp", _synthetic_page("WEBP", seed=1, quality=85))],
    )
    webp_before = webp_cbz.read_bytes()
    r_already = optimize_archive(
        webp_cbz,
        root,
        OptimizationProfile(cover_policy="same", min_savings_bytes=1, min_savings_percent=0.1),
        state_dir=state,
        write=True,
    )
    assert r_already.status == "skipped"
    assert r_already.reason == "already_optimized"
    assert webp_cbz.read_bytes() == webp_before

    # 2. Insignificant savings threshold -> skipped, original untouched.
    png_cbz = _make_cbz(
        root / "small.cbz",
        [("001.png", _synthetic_page("PNG", seed=1)), ("002.png", _synthetic_page("PNG", seed=2))],
    )
    png_before = png_cbz.read_bytes()
    r_small = optimize_archive(
        png_cbz,
        root,
        OptimizationProfile(min_savings_bytes=10_000_000),
        state_dir=state,
        write=True,
    )
    assert r_small.status == "skipped"
    assert r_small.reason == "insignificant_savings"
    assert png_cbz.read_bytes() == png_before

    # 3. Quality below threshold -> pages kept, archive untouched.
    r_qual = optimize_archive(
        png_cbz,
        root,
        OptimizationProfile(
            mode="lossy",
            allow_lossy=True,
            min_psnr_db=99.0,
            min_savings_bytes=1,
            min_savings_percent=0.1,
        ),
        state_dir=state,
        write=True,
    )
    assert r_qual.status == "skipped"
    assert png_cbz.read_bytes() == png_before

    # 4. Alpha PNG targeting JPEG & animated GIF -> kept verbatim without error.
    gif_buf = io.BytesIO()
    f1 = Image.new("RGB", (40, 40), (255, 0, 0))
    f2 = Image.new("RGB", (40, 40), (0, 255, 0))
    f1.save(gif_buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    mixed = _make_cbz(
        root / "mixed.cbz",
        [
            ("001.png", _synthetic_page("PNG", seed=5, rgba=True)),
            ("002.gif", gif_buf.getvalue()),
        ],
    )
    r_mixed = optimize_archive(
        mixed,
        root,
        OptimizationProfile(
            target_format="jpeg",
            mode="lossy",
            cover_policy="same",
            min_savings_bytes=1,
            min_savings_percent=0.1,
        ),
        write=False,
    )
    assert r_mixed.status == "skipped"
    assert {p.reason for p in r_mixed.page_outcomes} == {
        "alpha_channel_incompatible_with_jpeg",
        "unsupported_format",
    }


def test_source_change_during_write_fails_closed_and_keeps_original(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    cbz = _make_cbz(
        root / "race.cbz",
        [("001.png", _synthetic_page("PNG", seed=1)), ("002.png", _synthetic_page("PNG", seed=2))],
    )

    def mutate_source():
        with zipfile.ZipFile(cbz, "a") as zf:
            zf.writestr("extra.txt", b"concurrent edit")

    with pytest.raises(ValueError, match="Source changed"):
        optimize_archive(
            cbz,
            root,
            OptimizationProfile(min_savings_bytes=1024, min_savings_percent=1.0),
            state_dir=state,
            write=True,
            before_publish=mutate_source,
        )
    # No leftover staged temp files in library directory.
    assert [p.name for p in root.iterdir()] == ["race.cbz"]


def test_reuses_cbr_conversion_service_for_cbr_inputs(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    cbr_path = _make_cbz(
        root / "legacy.cbr",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=0)),
            ("001.png", _synthetic_page("PNG", seed=1)),
        ],
        comic_info=SAMPLE_XML,
    )
    profile = OptimizationProfile(min_savings_bytes=1024, min_savings_percent=1.0)

    # Preview inspects via #32 without creating CBZ or touching CBR.
    prev = optimize_archive(cbr_path, root, profile, write=False)
    assert prev.status == "skipped"
    assert prev.reason == "cbr_conversion_required_first"
    assert not cbr_path.with_suffix(".cbz").exists()

    # Remove-source requires write=True.
    with pytest.raises(PermissionError):
        optimize_archive(cbr_path, root, profile, write=False, remove_cbr_source=True)

    # Explicit write converts via #32 and optimizes the published CBZ; retains CBR by default.
    res = optimize_archive(cbr_path, root, profile, state_dir=state, write=True)
    assert res.status == "completed"
    assert res.path == cbr_path.with_suffix(".cbz")
    assert res.path.is_file()
    assert cbr_path.is_file()  # remove_cbr_source=False default
    snap = archive.inspect_archive(res.path, root)
    assert snap.metadata == SAMPLE_XML
    assert [m[0] for m in snap.members] == ["000_cover.png", "001.webp"]


def test_optimization_service_tracks_history_and_savings_and_flow_plugin_works(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    _make_cbz(
        root / "Series" / "issue1.cbz",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=0)),
            ("001.png", _synthetic_page("PNG", seed=1)),
        ],
    )
    jobs = JobStore(state)
    jobs.register_library("comics", root)
    service = OptimizationService(jobs)
    profile = OptimizationProfile(min_savings_bytes=1024, min_savings_percent=1.0)

    # Preview run tracked in history; does not count toward write savings.
    r_prev = service.run("comics", "Series/issue1.cbz", profile, write=False)
    assert r_prev.status == "completed"
    assert service.summary()["write_bytes_saved"] == 0

    # Write run tracked in history & savings summary.
    r_write = service.run("comics", "Series/issue1.cbz", profile, write=True)
    assert r_write.status == "completed"
    summary = service.summary()
    assert summary["total_runs"] == 2
    assert summary["completed"] == 2
    assert summary["write_bytes_saved"] == r_write.bytes_saved
    assert summary["write_bytes_saved"] > 0

    # Flow plugin works through FlowStore in preview & write mode.
    cbz2 = _make_cbz(
        root / "Series" / "issue2.cbz",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=2)),
            ("001.png", _synthetic_page("PNG", seed=3)),
        ],
    )
    old = time.time() - 600
    os.utime(cbz2, (old, old))
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=True)

    registry = builtins()
    flow_store = FlowStore(jobs, registry)
    flow = Flow.model_validate(
        {
            "id": "optimize-flow",
            "version": 1,
            "steps": [
                {
                    "id": "opt",
                    "plugin": "optimize.images",
                    "settings": {"min_savings_bytes": 1024, "min_savings_percent": 1.0},
                }
            ],
        }
    )
    flow_store.save(flow)
    flow_store.assign("comics", "optimize-flow", 1)

    prev_job = flow_store.enqueue("comics", "Series/issue2.cbz", mode="preview")
    with jobs.worker() as worker:
        done_prev = worker.run_one({"flow": registry.run})
    assert done_prev is not None and done_prev.id == prev_job.id
    assert done_prev.status == "completed"
    assert done_prev.result["steps"][0]["result"]["action"] == "proposed"

    write_job = flow_store.enqueue("comics", "Series/issue2.cbz", mode="write", authorized=True)
    with jobs.worker() as worker:
        done_write = worker.run_one({"flow": registry.run})
    assert done_write is not None and done_write.id == write_job.id
    assert done_write.status == "completed"
    assert done_write.result["steps"][0]["result"]["action"] == "optimized"
    assert archive.sha256(cbz2) == done_write.result["steps"][0]["result"]["sha256"]


def test_shuffled_zip_order_explicit_cover_metadata_mixed_extensions_and_collisions(tmp_path):
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    p1 = _synthetic_page("PNG", seed=10)
    p2 = _synthetic_page("PNG", seed=11)
    p3 = _synthetic_page("PNG", seed=12)

    # 1. Shuffled ZIP entry order (003, 001, 002): reader-visible cover is 001.png, NOT 003.png.
    shuffled = _make_cbz(
        root / "shuffled.cbz",
        [("003.png", p3), ("001.png", p1), ("002.png", p2)],
    )
    prof = OptimizationProfile(min_savings_bytes=1024, min_savings_percent=1.0)
    res = optimize_archive(shuffled, root, prof, state_dir=state, write=True)
    assert res.status == "completed"
    with zipfile.ZipFile(shuffled) as zf:
        assert zf.read("001.png") == p1  # cover preserved despite being 2nd ZIP entry
        assert "002.webp" in zf.namelist()
        assert "003.webp" in zf.namelist()

    # 2. Explicit FrontCover metadata in ComicInfo.xml selects page index 1 (002.png) as cover.
    cover_xml = (
        b"<ComicInfo><Series>CoverTest</Series>"
        b'<Pages><Page Image="1" Type="FrontCover" /></Pages></ComicInfo>'
    )
    explicit_cover = _make_cbz(
        root / "explicit_cover.cbz",
        [("003.png", p3), ("001.png", p1), ("002.png", p2)],
        comic_info=cover_xml,
    )
    res_cov = optimize_archive(explicit_cover, root, prof, state_dir=state, write=True)
    assert res_cov.status == "completed"
    with zipfile.ZipFile(explicit_cover) as zf:
        assert zf.read("002.png") == p2  # explicit FrontCover preserved byte-for-byte
        assert "001.webp" in zf.namelist()
        assert "003.webp" in zf.namelist()

    # 3. Invalid/out-of-range FrontCover metadata -> skip archive without modifying.
    bad_xml = (
        b"<ComicInfo><Series>BadCover</Series>"
        b'<Pages><Page Image="99" Type="FrontCover" /></Pages></ComicInfo>'
    )
    bad_cover = _make_cbz(
        root / "bad_cover.cbz", [("001.png", p1), ("002.png", p2)], comic_info=bad_xml
    )
    bad_before = bad_cover.read_bytes()
    res_bad = optimize_archive(bad_cover, root, prof, state_dir=state, write=True)
    assert res_bad.status == "skipped"
    assert res_bad.reason == "unsafe_cover_metadata"
    assert bad_cover.read_bytes() == bad_before

    # 4. Ambiguous natural page order (01.png and 001.png) -> skip archive without modifying.
    ambiguous = _make_cbz(root / "ambiguous.cbz", [("01.png", p1), ("001.png", p2)])
    amb_before = ambiguous.read_bytes()
    res_amb = optimize_archive(ambiguous, root, prof, state_dir=state, write=True)
    assert res_amb.status == "skipped"
    assert res_amb.reason == "ambiguous_page_order"
    assert ambiguous.read_bytes() == amb_before

    # 5. Collision with LATER ZIP entry (002.png before 002.webp) -> 002.png kept safely.
    existing_webp = _synthetic_page("WEBP", seed=13, quality=85)
    collision = _make_cbz(
        root / "collision.cbz",
        [
            ("001.png", p1),
            ("002.png", p2),
            ("002.webp", existing_webp),
            ("003.png", p3),
        ],
    )
    res_col = optimize_archive(collision, root, prof, state_dir=state, write=True)
    assert res_col.status == "completed"
    with zipfile.ZipFile(collision) as zf:
        assert zf.read("002.png") == p2
        assert zf.read("002.webp") == existing_webp
        assert "003.webp" in zf.namelist()


def test_rgba_psnr_measures_rgb_changes_and_lossless_verifies_pixels_and_alpha(tmp_path):
    from comicforge.modules.optimize.images import _compute_psnr, _pixels_match_exact

    # Two RGBA images with IDENTICAL alpha (255) but completely different RGB pixels.
    a = Image.new("RGBA", (64, 64), (10, 20, 30, 255))
    b = Image.new("RGBA", (64, 64), (200, 150, 100, 255))
    psnr = _compute_psnr(a, b)
    assert math.isfinite(psnr) and psnr < 15.0
    assert not _pixels_match_exact(a, b)

    # Identical RGB, different alpha -> also detected.
    c = Image.new("RGBA", (64, 64), (10, 20, 30, 128))
    psnr_alpha = _compute_psnr(a, c)
    assert math.isfinite(psnr_alpha) and psnr_alpha < 20.0
    assert not _pixels_match_exact(a, c)

    # Exact RGBA match -> infinite PSNR and exact pixel+alpha match.
    d = Image.new("RGBA", (64, 64), (10, 20, 30, 255))
    assert math.isinf(_compute_psnr(a, d))
    assert _pixels_match_exact(a, d)

    # Lossless WebP on RGBA PNG preserves both RGB and alpha exactly.
    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    rgba_bytes = _synthetic_page("PNG", seed=20, rgba=True)
    cbz = _make_cbz(
        root / "rgba.cbz",
        [("000_cover.png", _synthetic_page("PNG", seed=21)), ("001_rgba.png", rgba_bytes)],
    )
    res = optimize_archive(
        cbz,
        root,
        OptimizationProfile(mode="lossless", min_savings_bytes=1024, min_savings_percent=1.0),
        state_dir=state,
        write=True,
    )
    assert res.status == "completed"
    with zipfile.ZipFile(cbz) as zf:
        orig_rgba = Image.open(io.BytesIO(rgba_bytes)).convert("RGBA")
        conv_rgba = Image.open(io.BytesIO(zf.read("001_rgba.webp"))).convert("RGBA")
        assert orig_rgba.tobytes() == conv_rgba.tobytes()


def test_icc_profile_and_exif_orientation_preserved_or_original_kept(tmp_path):
    from PIL import ImageCms

    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()

    # Build a valid sRGB ICC profile and a rotated JPEG (EXIF Orientation=6: 90 deg CW).
    srgb_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    # Raw stored pixels: 768x512 (landscape), EXIF Orientation=6 -> display is 512x768 (portrait).
    raw_img = Image.new("RGB", (768, 512), (240, 235, 220))
    draw = ImageDraw.Draw(raw_img)
    draw.rectangle((0, 0, 200, 512), fill=(20, 40, 200))
    exif = raw_img.getexif()
    exif[274] = 6  # Rotate 90 CW for display

    jpg_buf = io.BytesIO()
    raw_img.save(jpg_buf, format="JPEG", quality=98, icc_profile=srgb_profile, exif=exif)
    rotated_jpg = jpg_buf.getvalue()

    png_buf = io.BytesIO()
    png_img = Image.open(io.BytesIO(_synthetic_page("PNG", seed=30)))
    png_img.save(png_buf, format="PNG", compress_level=1, icc_profile=srgb_profile)
    icc_png = png_buf.getvalue()

    cbz = _make_cbz(
        root / "icc_exif.cbz",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=31)),
            ("001_icc.png", icc_png),
            ("002_rot.jpg", rotated_jpg),
        ],
    )
    profile = OptimizationProfile(
        target_format="webp",
        mode="lossy",
        allow_lossy=True,
        quality=90,
        min_savings_bytes=100,
        min_savings_percent=1.0,
    )
    res = optimize_archive(cbz, root, profile, state_dir=state, write=True)
    assert res.status == "completed"
    with zipfile.ZipFile(cbz) as zf:
        with Image.open(io.BytesIO(zf.read("001_icc.webp"))) as conv_icc_img:
            assert conv_icc_img.info.get("icc_profile") == srgb_profile
        with Image.open(io.BytesIO(zf.read("002_rot.webp"))) as conv_rot_img:
            # Display orientation baked into pixels: 512x768 portrait, ICC preserved.
            assert conv_rot_img.size == (512, 768)
            assert conv_rot_img.info.get("icc_profile") == srgb_profile
            assert conv_rot_img.getexif().get(274, 1) == 1


def test_lossy_writes_require_explicit_opt_in_and_cbr_conversion_outcomes_stay_distinct(
    tmp_path, monkeypatch
):
    from comicforge.modules.optimize import images as opt_images

    root = tmp_path / "library"
    state = tmp_path / "state"
    root.mkdir()
    cbz = _make_cbz(
        root / "optin.cbz",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=1)),
            ("001.png", _synthetic_page("PNG", seed=2)),
        ],
    )

    # Lossy write without allow_lossy=True is refused; preview is allowed.
    lossy_no_optin = OptimizationProfile(
        mode="lossy", quality=85, min_savings_bytes=1, min_savings_percent=1.0
    )
    assert optimize_archive(cbz, root, lossy_no_optin, write=False).status == "completed"
    with pytest.raises(PermissionError, match="allow_lossy"):
        optimize_archive(cbz, root, lossy_no_optin, state_dir=state, write=True)

    # CBR with failed optimization after conversion: leaves usable CBZ, retains CBR original,
    # and reports conversion_status="converted" + optimization_status="failed".
    cbr_path = _make_cbz(
        root / "Series" / "issue_fail.cbr",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=0)),
            ("001.png", _synthetic_page("PNG", seed=1)),
        ],
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated optimizer crash")

    monkeypatch.setattr(opt_images, "_run_cbz_optimization", _boom)
    res_fail = optimize_archive(
        cbr_path,
        root,
        OptimizationProfile(mode="lossless"),
        state_dir=state,
        write=True,
        remove_cbr_source=True,
    )
    assert res_fail.status == "failed"
    assert res_fail.conversion_status == "converted"
    assert res_fail.optimization_status == "failed"
    assert res_fail.cbr_source_removed is False
    assert cbr_path.is_file()  # CBR original retained when optimization fails!
    assert res_fail.converted_path == cbr_path.with_suffix(".cbz")
    assert res_fail.converted_path.is_file()  # converted CBZ remains usable!
    monkeypatch.undo()

    # CBR with remove_cbr_source=True when unlink fails: CBZ usable, cbr_source_removed=False.
    cbr_path2 = _make_cbz(
        root / "Series" / "issue_unlink_fail.cbr",
        [
            ("000_cover.png", _synthetic_page("PNG", seed=3)),
            ("001.png", _synthetic_page("PNG", seed=4)),
        ],
    )
    real_unlink = Path.unlink

    def _failing_unlink(self, *args, **kwargs):
        if self == cbr_path2:
            raise OSError("simulated unlink permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _failing_unlink)
    res_unlink = optimize_archive(
        cbr_path2,
        root,
        OptimizationProfile(mode="lossless", min_savings_bytes=1024, min_savings_percent=1.0),
        state_dir=state,
        write=True,
        remove_cbr_source=True,
    )
    assert res_unlink.conversion_status == "converted"
    assert res_unlink.optimization_status == "completed"
    assert res_unlink.cbr_source_removed is False
    assert res_unlink.reason == "cbr_source_removal_failed"
    assert cbr_path2.with_suffix(".cbz").is_file()
