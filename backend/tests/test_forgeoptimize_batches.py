"""Tests for ForgeOptimize selection, reading-list batches, and Observer mode (Issue #151)."""

from __future__ import annotations

import hashlib
import io
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from comicforge.core.jobs import JobStore
from comicforge.core.settings import (
    LibraryObserverSettings,
    OptimizeProfileSettings,
    RuntimeSettings,
    SettingsStore,
    SettingsUpdate,
)
from comicforge.modules.optimize.batches import (
    OPTIMIZE_JOB_KINDS,
    OptimizationBatchService,
)


def _make_compressible_png(width: int = 320, height: int = 480, seed: int = 0) -> bytes:
    """Create a synthetic flat-color comic PNG that compresses smaller as lossless WebP."""
    img = Image.new("RGB", (width, height), (240 - seed * 5, 238, 232))
    draw = ImageDraw.Draw(img)
    draw.rectangle((16, 16, width - 16, height - 16), outline=(20, 20, 20), width=4)
    draw.rectangle((32, 32, width - 32, height // 2 - 12), fill=(70 + seed * 10, 120, 180))
    draw.rectangle((32, height // 2 + 12, width - 32, height - 32), fill=(210, 175, 90))
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def _create_cbz(path: Path, *, pages: int = 3, seed: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for i in range(1, pages + 1):
            zf.writestr(f"page_{i:03d}.png", _make_compressible_png(seed=seed + i))
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _save_settings(store: SettingsStore, **updates: Any) -> dict[str, Any]:
    snap = store.snapshot()
    merged = {**snap["settings"], **updates}
    update = SettingsUpdate(
        revision=snap["revision"],
        settings=RuntimeSettings.model_validate(merged),
    )
    return store.update(update)


def _setup_env(tmp_path: Path, *, now_box: list[float] | None = None):
    clock_box = now_box if now_box is not None else [time.time() + 1000.0]
    state = tmp_path / "state"
    lib_a = tmp_path / "lib_a"
    lib_b = tmp_path / "lib_b"
    lib_a.mkdir()
    lib_b.mkdir()
    jobs = JobStore(state, clock=lambda: clock_box[0])
    settings = SettingsStore(jobs)
    _save_settings(
        settings,
        settle_seconds=0,
        libraries=[
            {"id": "comics", "root": str(lib_a), "kavita_root": "/kavita/comics"},
            {"id": "manga", "root": str(lib_b), "kavita_root": "/kavita/manga"},
        ],
    )
    return clock_box, state, lib_a, lib_b, jobs, settings


def _settle(jobs: JobStore, *library_ids: str) -> None:
    """Record initial observation so the subsequent scan observes the files as settled."""
    for lib_id in library_ids:
        jobs.scan_library(lib_id, settle=0, return_items=False)


def _small_lossless_profile() -> OptimizeProfileSettings:
    """Lossless WebP profile with low savings threshold for small synthetic test CBZs."""
    return OptimizeProfileSettings(
        target_format="webp",
        mode="lossless",
        allow_lossy=False,
        min_savings_percent=1.0,
        min_savings_bytes=128,
    )


def test_enabling_forgeoptimize_alone_schedules_nothing(tmp_path: Path) -> None:
    _, _, lib_a, _, jobs, settings = _setup_env(tmp_path)
    cbz = _create_cbz(lib_a / "Batman" / "Batman 01.cbz")
    before = _sha256(cbz)

    # Enable ForgeOptimize without enabling any Observer or starting any manual batch.
    _save_settings(
        settings,
        modules={
            "forgetag": False,
            "forgeoptimize": True,
            "forgeaudit": False,
            "forgelists": False,
            "forgesync": False,
        },
    )

    svc = OptimizationBatchService(jobs, settings)
    reconcile = svc.reconcile_observers()
    assert reconcile["enqueued_backfill"] == 0
    assert reconcile["enqueued_arrivals"] == 0
    assert svc.run_next_item() is None
    assert svc.list_batches() == []
    assert jobs.list_jobs() == []
    assert _sha256(cbz) == before


def test_explicit_selection_archives_series_and_library_trial_cap(tmp_path: Path) -> None:
    _, _, lib_a, _, jobs, settings = _setup_env(tmp_path)
    bat1 = _create_cbz(lib_a / "Batman" / "Batman 01.cbz", seed=1)
    bat2 = _create_cbz(lib_a / "Batman" / "Batman 02.cbz", seed=2)
    sup1 = _create_cbz(lib_a / "Superman" / "Superman 01.cbz", seed=3)
    _settle(jobs, "comics")

    _save_settings(
        settings,
        modules={
            "forgetag": False,
            "forgeoptimize": True,
            "forgeaudit": False,
            "forgelists": False,
            "forgesync": False,
        },
    )
    svc = OptimizationBatchService(jobs, settings)
    profile = _small_lossless_profile()

    # 1. Explicit individual archive selection + unresolved missing path.
    arch_preview = svc.preview_selection(
        scope_type="archives",
        library_id="comics",
        archives=[
            {"library_id": "comics", "relative_path": "Batman/Batman 01.cbz"},
            {"library_id": "comics", "relative_path": "Batman/Missing.cbz"},
        ],
        mode="preview",
        profile=profile,
    )
    assert arch_preview["eligible_count"] == 1
    assert arch_preview["unresolved_count"] == 1
    assert arch_preview["unresolved"][0]["reason"] == "missing_local_file"

    # 2. Series selection touches only Batman, reports unmatched series as unresolved.
    series_preview = svc.preview_selection(
        scope_type="series",
        library_id="comics",
        series=["Batman", "Nonexistent"],
        mode="preview",
        profile=profile,
    )
    assert series_preview["eligible_count"] == 2
    assert {e["relative_path"] for e in series_preview["eligible"]} == {
        "Batman/Batman 01.cbz",
        "Batman/Batman 02.cbz",
    }
    assert series_preview["unresolved_count"] == 1
    assert series_preview["unresolved"][0]["reason"] == "series_not_found"

    # 3. Full-library scope with max_archives trial cap.
    lib_preview = svc.preview_selection(
        scope_type="library",
        library_id="comics",
        mode="write",
        profile=profile,
        max_archives=1,
    )
    assert lib_preview["eligible_count"] == 1
    assert lib_preview["skipped_count"] == 2
    assert all(s["reason"] == "max_archives_limit" for s in lib_preview["skipped"])

    # Unselected files remain untouched during preview.
    assert bat1.exists() and bat2.exists() and sup1.exists()


def test_reading_list_resolution_deduplicates_and_reports_unresolved(tmp_path: Path) -> None:
    _, _, lib_a, _, jobs, settings = _setup_env(tmp_path)
    _create_cbz(lib_a / "Event" / "Issue 01.cbz", seed=1)
    issue2 = _create_cbz(lib_a / "Event" / "Issue 02.cbz", seed=2)
    other = _create_cbz(lib_a / "Other" / "Other 01.cbz", seed=3)
    _settle(jobs, "comics")
    other_before = _sha256(other)

    _save_settings(
        settings,
        modules={
            "forgetag": False,
            "forgeoptimize": True,
            "forgeaudit": False,
            "forgelists": False,
            "forgesync": False,
        },
    )

    class FakeKavita:
        def __init__(self) -> None:
            self.write_calls = 0

        def reading_list_items(self, list_id: int) -> dict[str, Any]:
            assert list_id == 42
            return {
                "id": 42,
                "title": "Crisis Reading Order",
                "items": [
                    {"chapterId": 101, "seriesName": "Event", "chapterNumber": "1"},
                    # Duplicate entry pointing to the same local archive.
                    {"chapterId": 101, "seriesName": "Event", "chapterNumber": "1"},
                    # Missing local file.
                    {"chapterId": 102, "seriesName": "Event", "chapterNumber": "99"},
                    # Ambiguous chapter pointing to two local files.
                    {"chapterId": 103, "seriesName": "Event", "chapterNumber": "2"},
                    # Unmapped root.
                    {"chapterId": 104, "seriesName": "External", "chapterNumber": "1"},
                ],
            }

        def chapter(self, chapter_id: int) -> dict[str, Any]:
            if chapter_id == 101:
                return {"id": 101, "files": [{"filePath": "/kavita/comics/Event/Issue 01.cbz"}]}
            if chapter_id == 102:
                return {"id": 102, "files": [{"filePath": "/kavita/comics/Event/Missing 99.cbz"}]}
            if chapter_id == 103:
                return {
                    "id": 103,
                    "files": [
                        {"filePath": "/kavita/comics/Event/Issue 01.cbz"},
                        {"filePath": "/kavita/comics/Event/Issue 02.cbz"},
                    ],
                }
            return {"id": 104, "files": [{"filePath": "/unmapped/External/Issue 01.cbz"}]}

        def mark_chapter_read(self, *args: Any, **kwargs: Any) -> None:
            self.write_calls += 1

    fake_kavita = FakeKavita()
    _save_settings(
        settings,
        kavita={"url": "http://kavita.local", "enabled": True, "confirmed_identity": None},
    )
    settings.update(
        SettingsUpdate(
            revision=settings.snapshot()["revision"],
            settings=RuntimeSettings.model_validate(settings.snapshot()["settings"]),
            secrets={"kavita_api_key": "test-kavita-key"},
        )
    )

    svc = OptimizationBatchService(
        jobs,
        settings,
        kavita_factory=lambda _u, _k: fake_kavita,  # type: ignore[arg-type]
    )
    profile = _small_lossless_profile()
    preview = svc.preview_selection(
        scope_type="reading_list",
        reading_list_id=42,
        mode="write",
        profile=profile,
    )
    assert preview["reading_list"]["title"] == "Crisis Reading Order"
    assert preview["eligible_count"] == 1
    assert preview["deduplicated_count"] == 1
    assert preview["unresolved_count"] == 3
    reasons = {item["reason"] for item in preview["unresolved"]}
    assert reasons == {"missing_local_file", "ambiguous_match", "unmapped_library_root"}
    assert fake_kavita.write_calls == 0

    # Confirmed write touches only Issue 01.cbz; Issue 02 and Other 01 remain untouched.
    issue2_before = _sha256(issue2)
    batch = svc.create_batch(
        scope_type="reading_list",
        reading_list_id=42,
        mode="write",
        profile=profile,
        confirm_write=True,
        expected_count=1,
    )
    outcome = svc.run_next_item()
    assert outcome is not None and outcome["status"] == "completed"
    assert svc.run_next_item() is None
    assert _sha256(issue2) == issue2_before
    assert _sha256(other) == other_before
    assert fake_kavita.write_calls == 0
    done_batch = svc.get_batch(batch["id"])
    assert done_batch["status"] == "completed"
    assert done_batch["completed_items"] == 1


def test_write_confirmation_lossy_opt_in_and_keep_originals(tmp_path: Path) -> None:
    _, state, lib_a, _, jobs, settings = _setup_env(tmp_path)
    cbz = _create_cbz(lib_a / "Trial" / "Issue 01.cbz", seed=1)
    _settle(jobs, "comics")
    orig_bytes = cbz.read_bytes()

    _save_settings(
        settings,
        modules={
            "forgetag": False,
            "forgeoptimize": True,
            "forgeaudit": False,
            "forgelists": False,
            "forgesync": False,
        },
    )
    svc = OptimizationBatchService(jobs, settings)
    profile = _small_lossless_profile()

    # Write without confirm_write=True is rejected.
    with pytest.raises(PermissionError, match="confirm_write"):
        svc.create_batch(
            scope_type="library",
            library_id="comics",
            mode="write",
            profile=profile,
            confirm_write=False,
        )

    # Lossy without allow_lossy=True is rejected by Pydantic settings validation.
    with pytest.raises(ValueError, match="allow_lossy"):
        OptimizeProfileSettings(mode="lossy", allow_lossy=False)

    # Count mismatch is rejected.
    with pytest.raises(ValueError, match="changed since preview"):
        svc.create_batch(
            scope_type="library",
            library_id="comics",
            mode="write",
            profile=profile,
            confirm_write=True,
            expected_count=99,
        )

    # Confirmed write with keep_originals=True preserves original bytes in state backup.
    batch = svc.create_batch(
        scope_type="library",
        library_id="comics",
        mode="write",
        profile=profile,
        keep_originals=True,
        confirm_write=True,
        expected_count=1,
    )
    outcome = svc.run_next_item()
    assert outcome is not None and outcome["status"] == "completed"
    assert cbz.read_bytes() != orig_bytes
    backups = list((state / "archive-state" / "optimize-originals").rglob("Issue 01.cbz"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == orig_bytes
    detail = svc.get_batch(batch["id"])
    assert detail["items"][0]["original_kept"] is True


def test_full_library_pause_resume_after_restart_and_skip_unchanged(tmp_path: Path) -> None:
    clock_box, state, lib_a, _, jobs, settings = _setup_env(tmp_path)
    cbz1 = _create_cbz(lib_a / "Run" / "Issue 01.cbz", seed=1)
    cbz2 = _create_cbz(lib_a / "Run" / "Issue 02.cbz", seed=2)
    _settle(jobs, "comics")
    cbz2_before = _sha256(cbz2)

    _save_settings(
        settings,
        modules={
            "forgetag": False,
            "forgeoptimize": True,
            "forgeaudit": False,
            "forgelists": False,
            "forgesync": False,
        },
    )
    svc = OptimizationBatchService(jobs, settings)
    profile = _small_lossless_profile()

    batch = svc.create_batch(
        scope_type="library",
        library_id="comics",
        mode="write",
        profile=profile,
        confirm_write=True,
        expected_count=2,
    )
    # Run first archive, then pause.
    first = svc.run_next_item()
    assert first is not None and first["status"] == "completed"
    cbz1_after_first = _sha256(cbz1)
    paused = svc.pause_batch(batch["id"])
    assert paused["status"] == "paused"
    assert svc.run_next_item() is None
    assert _sha256(cbz2) == cbz2_before

    # Simulate process restart with fresh JobStore, SettingsStore, and OptimizationBatchService.
    jobs2 = JobStore(state, clock=lambda: clock_box[0])
    settings2 = SettingsStore(jobs2)
    svc2 = OptimizationBatchService(jobs2, settings2)
    svc2.recover_on_startup()
    resumed = svc2.resume_batch(batch["id"])
    assert resumed["status"] == "queued"

    second = svc2.run_next_item()
    assert second is not None
    assert second["relative_path"] == "Run/Issue 02.cbz"
    assert second["status"] == "completed"
    assert svc2.run_next_item() is None
    # First archive was not repeated or rewritten.
    assert _sha256(cbz1) == cbz1_after_first
    assert svc2.get_batch(batch["id"])["status"] == "completed"

    # Re-previewing same library + profile skips both unchanged archives.
    repeat_preview = svc2.preview_selection(
        scope_type="library",
        library_id="comics",
        mode="write",
        profile=profile,
    )
    assert repeat_preview["eligible_count"] == 0
    assert repeat_preview["skipped_count"] == 2
    assert all(s["reason"] == "already_processed" for s in repeat_preview["skipped"])

    # Replacing Issue 01 on disk makes only Issue 01 eligible again once settled.
    clock_box[0] += 10.0
    _create_cbz(cbz1, pages=4, seed=9)
    _settle(jobs2, "comics")
    changed_preview = svc2.preview_selection(
        scope_type="library",
        library_id="comics",
        mode="write",
        profile=profile,
    )
    assert changed_preview["eligible_count"] == 1
    assert changed_preview["eligible"][0]["relative_path"] == "Run/Issue 01.cbz"


def test_queue_isolation_and_defers_active_forgetag_job(tmp_path: Path) -> None:
    _, _, lib_a, _, jobs, settings = _setup_env(tmp_path)
    _create_cbz(lib_a / "Series" / "Issue 01.cbz", seed=1)
    _create_cbz(lib_a / "Series" / "Issue 02.cbz", seed=2)
    _settle(jobs, "comics")

    _save_settings(
        settings,
        modules={
            "forgetag": True,
            "forgeoptimize": True,
            "forgeaudit": False,
            "forgelists": False,
            "forgesync": False,
        },
    )
    svc = OptimizationBatchService(jobs, settings)
    profile = _small_lossless_profile()
    batch = svc.create_batch(
        scope_type="library",
        library_id="comics",
        mode="preview",
        profile=profile,
    )

    # Enqueue a ForgeTag job on Issue 01.cbz after batch creation.
    jobs.enqueue(
        "comics",
        "Series/Issue 01.cbz",
        "forgetag.automatic",
        {},
        mode="preview",
    )

    # ForgeOptimize defers Issue 01.cbz (active ForgeTag job) and runs Issue 02.cbz.
    outcome = svc.run_next_item()
    assert outcome is not None
    assert outcome["relative_path"] == "Series/Issue 02.cbz"
    # Issue 01.cbz stays deferred while ForgeTag job is queued.
    assert svc.run_next_item() is None

    # ForgeTag worker claiming only its kinds never claims ForgeOptimize jobs.
    with jobs.worker() as worker:
        claimed = worker.claim(kinds=("forgetag.automatic", "forgetag.rollback"))
        assert claimed is not None and claimed.kind == "forgetag.automatic"
        assert worker.claim(kinds=OPTIMIZE_JOB_KINDS) is None
    assert svc.get_batch(batch["id"])["queued_items"] == 1


def test_observer_mode_preview_and_enrolled_writes_and_arrival_priority(tmp_path: Path) -> None:
    clock_box, state, lib_a, lib_b, jobs, settings = _setup_env(tmp_path)
    a1 = _create_cbz(lib_a / "Backlog" / "A01.cbz", seed=1)
    a2 = _create_cbz(lib_a / "Backlog" / "A02.cbz", seed=2)
    b1 = _create_cbz(lib_b / "Unenrolled" / "B01.cbz", seed=3)
    _settle(jobs, "comics", "manga")
    a1_orig = _sha256(a1)
    a2_orig = _sha256(a2)
    b1_orig = _sha256(b1)

    profile = _small_lossless_profile()

    # Settings validation rejects observer write without explicit write_authorized=True.
    with pytest.raises(ValueError, match="write_authorized"):
        LibraryObserverSettings(enabled=True, mode="write", write_authorized=False)

    # 1. Observer preview covers existing + incoming archives without writing.
    _save_settings(
        settings,
        modules={
            "forgetag": False,
            "forgeoptimize": True,
            "forgeaudit": False,
            "forgelists": False,
            "forgesync": False,
        },
        optimize={
            "worker_concurrency": 1,
            "default_profile": profile.model_dump(mode="json"),
            "observers": {
                "comics": {
                    "enabled": True,
                    "mode": "preview",
                    "write_authorized": False,
                    "keep_originals": False,
                    "profile": profile.model_dump(mode="json"),
                }
            },
        },
    )
    svc = OptimizationBatchService(jobs, settings)
    rec = svc.reconcile_observers()
    assert rec["enqueued_backfill"] == 2
    assert svc.run_next_item() is not None
    assert svc.run_next_item() is not None
    assert svc.run_next_item() is None
    # Preview never modified any files.
    assert _sha256(a1) == a1_orig
    assert _sha256(a2) == a2_orig
    assert _sha256(b1) == b1_orig

    # New arrival in preview mode is also covered once settled without writing.
    clock_box[0] += 10.0
    a3 = _create_cbz(lib_a / "Incoming" / "A03.cbz", seed=4)
    a3_orig = _sha256(a3)
    _settle(jobs, "comics")
    rec2 = svc.reconcile_observers()
    assert rec2["enqueued_backfill"] == 0
    assert rec2["enqueued_arrivals"] == 1
    assert svc.run_next_item() is not None
    assert _sha256(a3) == a3_orig

    # 2. Explicitly authorize Observer writes for 'comics' only ('manga' stays unenrolled).
    _save_settings(
        settings,
        optimize={
            "worker_concurrency": 1,
            "default_profile": profile.model_dump(mode="json"),
            "observers": {
                "comics": {
                    "enabled": True,
                    "mode": "write",
                    "write_authorized": True,
                    "keep_originals": False,
                    "profile": profile.model_dump(mode="json"),
                }
            },
        },
    )
    rec3 = svc.reconcile_observers()
    assert rec3["enqueued_backfill"] == 3
    # Run one backfill item, then simulate restart and add a new arrival.
    first_write = svc.run_next_item()
    assert first_write is not None and first_write["status"] == "completed"

    clock_box[0] += 10.0
    a4 = _create_cbz(lib_a / "Incoming" / "A04.cbz", seed=5)
    jobs_restarted = JobStore(state, clock=lambda: clock_box[0])
    settings_restarted = SettingsStore(jobs_restarted)
    _settle(jobs_restarted, "comics")
    svc_restarted = OptimizationBatchService(jobs_restarted, settings_restarted)
    svc_restarted.recover_on_startup()
    rec4 = svc_restarted.reconcile_observers()
    # Backfill is NOT restarted; only the new arrival is enqueued at higher priority.
    assert rec4["enqueued_backfill"] == 0
    assert rec4["enqueued_arrivals"] == 1

    # Next item run MUST be the new arrival A04.cbz ahead of remaining backfill!
    next_run = svc_restarted.run_next_item()
    assert next_run is not None
    assert next_run["relative_path"] == "Incoming/A04.cbz"
    assert next_run["status"] == "completed"
    assert _sha256(a4) != ""

    # 3. Turning Observer mode off stops new scheduling and pauses remaining queued work.
    _save_settings(
        settings_restarted,
        optimize={
            "worker_concurrency": 1,
            "default_profile": profile.model_dump(mode="json"),
            "observers": {
                "comics": {
                    "enabled": False,
                    "mode": "preview",
                    "write_authorized": False,
                    "keep_originals": False,
                    "profile": profile.model_dump(mode="json"),
                }
            },
        },
    )
    rec5 = svc_restarted.reconcile_observers()
    assert "comics" in rec5["paused_libraries"]
    assert svc_restarted.run_next_item() is None
    # Unenrolled library 'manga' was never touched.
    assert _sha256(b1) == b1_orig


def test_write_preview_rejects_different_series_with_same_count(tmp_path: Path) -> None:
    _, _, library, _, jobs, settings = _setup_env(tmp_path)
    _create_cbz(library / "Doom" / "Issue 01.cbz", seed=1)
    _create_cbz(library / "Doom Patrol" / "Issue 01.cbz", seed=2)
    _settle(jobs, "comics")
    _save_settings(
        settings, modules={**settings.snapshot()["settings"]["modules"], "forgeoptimize": True}
    )
    service = OptimizationBatchService(jobs, settings)
    selection = {
        "scope_type": "series",
        "library_id": "comics",
        "mode": "write",
        "profile": _small_lossless_profile(),
        "scan_libraries": False,
    }
    preview = service.preview_selection(**selection, series=["Doom"])
    assert preview["eligible_count"] == 1
    assert service.series_folders("comics", "doom") == ["Doom", "Doom Patrol"]
    with pytest.raises(ValueError, match="selection changed"):
        service.create_batch(
            **selection,
            series=["Doom Patrol"],
            confirm_write=True,
            expected_count=1,
            selection_revision=preview["selection_revision"],
        )
    assert service.list_batches() == []
