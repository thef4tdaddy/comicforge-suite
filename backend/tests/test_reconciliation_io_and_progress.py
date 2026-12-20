"""Regression tests for #117: archive I/O, verified no-op cache, and phase heartbeats."""

from __future__ import annotations

import os
import time
import zipfile
from pathlib import Path

from comicforge.core import archive
from comicforge.core.jobs import JobStore
from comicforge.core.lifecycle import RuntimeLifecycle
from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate
from comicforge.modules.tag import KapowarrReconciler
from comicforge.modules.tag import planner as tag_planner


def _make_tagged_cbz(
    path: Path,
    *,
    series: str,
    volume: str,
    number: str,
    payload: bytes = b"page-one-image-bytes",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<ComicInfo>"
        f"<Series>{series}</Series>"
        f"<Volume>{volume}</Volume>"
        f"<Number>{number}</Number>"
        "</ComicInfo>"
    )
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", payload)
        book.writestr("ComicInfo.xml", xml.encode("utf-8"))
    old = time.time() - 600
    os.utime(path, (old, old))
    return path


class _MockKapowarr:
    def __init__(self, volumes: list[dict]) -> None:
        self.volumes = {v["id"]: v for v in volumes}

    def list_volumes(self):
        return [{"id": vid} for vid in self.volumes]

    def get_volume(self, volume_id: int):
        return self.volumes[volume_id]


def _configure(settings: SettingsStore, root: Path, *, settle_seconds: int = 0) -> None:
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"])
    cfg = cfg.model_copy(
        update={
            "libraries": [Library(id="comics", root=str(root))],
            "settle_seconds": settle_seconds,
            "modules": cfg.modules.model_copy(update={"forgetag": True}),
            "kapowarr": cfg.kapowarr.model_copy(
                update={
                    "url": "http://kapowarr.invalid",
                    "enabled": True,
                    "confirmed_identity": "kap-1",
                }
            ),
        }
    )
    settings.update(
        SettingsUpdate.model_validate(
            {
                "revision": snap["revision"],
                "settings": cfg.model_dump(),
                "secrets": {"kapowarr_api_key": "test-secret-key"},
            }
        )
    )


def test_planner_inspects_each_archive_only_once(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "library"
    cbz = _make_tagged_cbz(
        root / "Batman" / "001.cbz",
        series="Batman [CV-100]",
        volume="2024",
        number="1",
    )
    calls: list[Path] = []
    real_inspect = archive.inspect_archive

    def spy_inspect(path, lib_root, **kwargs):
        calls.append(Path(path))
        return real_inspect(path, lib_root, **kwargs)

    monkeypatch.setattr(archive, "inspect_archive", spy_inspect)

    plans = tag_planner.plan(
        [
            {
                "title": "Batman",
                "year": 2024,
                "comicvine_id": 100,
                "issues": [{"issue_number": "1", "files": [{"filepath": str(cbz)}]}],
            }
        ],
        root,
        now=time.time() + 10,
    )
    assert len(plans) == 1
    assert plans[0].status == "unchanged"
    assert len(calls) == 1


def test_350_volume_multi_cycle_verified_noop_cache_and_invalidation(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    _configure(settings, root, settle_seconds=0)

    volumes: list[dict] = []
    paths: dict[int, Path] = {}
    for vid in range(1, 351):
        title = f"Series {vid:03d}"
        cv_id = 10_000 + vid
        cbz = _make_tagged_cbz(
            root / title / "001.cbz",
            series=f"{title} [CV-{cv_id}]",
            volume="2024",
            number="1",
        )
        paths[vid] = cbz
        volumes.append(
            {
                "id": vid,
                "title": title,
                "year": 2024,
                "comicvine_id": cv_id,
                "issues": [
                    {
                        "id": 20_000 + vid,
                        "issue_number": "1",
                        "files": [{"id": 30_000 + vid, "filepath": str(cbz)}],
                    }
                ],
            }
        )

    # Settle inventory once so all 350 files are ready.
    jobs.scan_library("comics", settle=0, inspect=False)

    inspect_calls: list[Path] = []
    bytes_read = [0]
    real_inspect = archive.inspect_archive

    def spy_inspect(path, lib_root, **kwargs):
        p = Path(path)
        inspect_calls.append(p)
        bytes_read[0] += p.stat().st_size
        return real_inspect(path, lib_root, **kwargs)

    monkeypatch.setattr(archive, "inspect_archive", spy_inspect)

    client = _MockKapowarr(volumes)
    reconciler = KapowarrReconciler(jobs, settings, client, batch_size=50, sleep=lambda _: None)

    # Cycle 1 (initial verification): inspects all 350 archives once each.
    r1 = reconciler.reconcile()
    assert r1.status == "completed"
    assert r1.outcome_counts["no_op"] == 350
    assert r1.verified_cache_hits == 0
    assert len(inspect_calls) == 350
    first_cycle_bytes = bytes_read[0]
    assert first_cycle_bytes > 0

    # Cycle 2 (unchanged files): ZERO archive opens / bytes read!
    inspect_calls.clear()
    bytes_read[0] = 0
    r2 = reconciler.reconcile()
    assert r2.status == "completed"
    assert r2.outcome_counts["no_op"] == 350
    assert r2.verified_cache_hits == 350
    assert len(inspect_calls) == 0
    assert bytes_read[0] == 0

    # Cycle 3: modify 1 file's bytes/mtime + change 1 volume's Kapowarr title -> only those 2!
    _make_tagged_cbz(
        paths[5],
        series="Series 005 [CV-10005]",
        volume="2024",
        number="1",
        payload=b"updated-page-content-bytes",
    )
    # Settle modified file.
    jobs.scan_library("comics", settle=0, inspect=False)
    volumes[9]["title"] = "Series 010 Renamed"
    client.volumes[10] = volumes[9]

    inspect_calls.clear()
    bytes_read[0] = 0
    r3 = reconciler.reconcile()
    assert r3.status == "completed"
    assert r3.verified_cache_hits == 348
    assert r3.outcome_counts["no_op"] == 349
    assert r3.outcome_counts["queued"] == 1
    assert len(inspect_calls) == 2

    # Legacy/pre-fix no_op row without verified_policy must NEVER be trusted without inspection.
    with jobs._connect() as db:
        db.execute(
            """UPDATE forgetag_reconciliation
            SET result='{"action":"unchanged"}'
            WHERE relative_path='Series 001/001.cbz'"""
        )
    inspect_calls.clear()
    r4 = reconciler.reconcile()
    assert r4.status == "completed"
    assert len(inspect_calls) == 2  # Series 001 (legacy row) + Series 010 (still proposed)

    # Policy/config change (settle_seconds) invalidates cache across all files.
    _configure(settings, root, settle_seconds=1)
    now[0] += 10
    jobs.scan_library("comics", settle=1, inspect=False)
    inspect_calls.clear()
    r5 = reconciler.reconcile()
    assert r5.status == "completed"
    assert r5.verified_cache_hits == 0
    assert len(inspect_calls) == 350


def test_slow_planner_emits_phase_progress_and_heartbeats_preventing_false_stall(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    wall_now = [time.time() + 10]
    mono_now = [100.0]
    jobs = JobStore(tmp_path / "state", clock=lambda: wall_now[0])
    settings = SettingsStore(jobs)
    _configure(settings, root, settle_seconds=0)

    volumes: list[dict] = []
    for vid in range(1, 26):
        title = f"Slow {vid:02d}"
        cbz = _make_tagged_cbz(
            root / title / "001.cbz",
            series=f"{title} [CV-{500 + vid}]",
            volume="2024",
            number="1",
        )
        volumes.append(
            {
                "id": vid,
                "title": title,
                "year": 2024,
                "comicvine_id": 500 + vid,
                "issues": [
                    {
                        "id": 1000 + vid,
                        "issue_number": "1",
                        "files": [{"id": 2000 + vid, "filepath": str(cbz)}],
                    }
                ],
            }
        )

    jobs.scan_library("comics", settle=0, inspect=False)

    real_inspect = archive.inspect_archive
    readiness_checks: list[tuple[int, dict]] = []
    lifecycle_ref: list[RuntimeLifecycle] = []

    def slow_inspect(path, lib_root, **kwargs):
        # Each archive takes 10s (25 * 10s = 250s > 180s stale timeout!).
        wall_now[0] += 10.0
        mono_now[0] += 10.0
        result = real_inspect(path, lib_root, **kwargs)
        if lifecycle_ref:
            readiness_checks.append(lifecycle_ref[0].readiness())
        return result

    monkeypatch.setattr(archive, "inspect_archive", slow_inspect)

    lifecycle = RuntimeLifecycle(
        jobs,
        settings,
        client_factory=lambda _u, _k: _MockKapowarr(volumes),
        clock=lambda: wall_now[0],
        monotonic=lambda: mono_now[0],
        stale_seconds=180.0,
    )
    lifecycle_ref.append(lifecycle)

    seen_phases: list[str] = []
    real_set_progress = lifecycle._set_progress

    def spy_set_progress(**kwargs):
        if kwargs.get("phase"):
            seen_phases.append(kwargs["phase"])
        return real_set_progress(**kwargs)

    monkeypatch.setattr(lifecycle, "_set_progress", spy_set_progress)

    res = lifecycle.run_cycle()
    assert res.status == "completed"
    # All distinct phases were reported.
    for expected_phase in (
        "snapshot_fetch",
        "inventory_scan",
        "mapping_index",
        "archive_planning",
        "job_processing",
    ):
        assert expected_phase in seen_phases
    # Even though total cycle took 250s (> 180s stale_seconds), readiness stayed healthy (200)!
    assert readiness_checks
    assert all(code == 200 and payload["ready"] is True for code, payload in readiness_checks)


def test_cooperative_cancellation_stops_archive_planning_promptly(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    now = [time.time() + 10]
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    _configure(settings, root, settle_seconds=0)

    volumes = []
    for vid in range(1, 21):
        cbz = _make_tagged_cbz(
            root / f"Vol {vid:02d}" / "001.cbz",
            series=f"Vol {vid:02d} [CV-{800 + vid}]",
            volume="2024",
            number="1",
        )
        volumes.append(
            {
                "id": vid,
                "title": f"Vol {vid:02d}",
                "year": 2024,
                "comicvine_id": 800 + vid,
                "issues": [
                    {
                        "id": 1000 + vid,
                        "issue_number": "1",
                        "files": [{"id": 2000 + vid, "filepath": str(cbz)}],
                    }
                ],
            }
        )

    jobs.scan_library("comics", settle=0, inspect=False)

    inspected = [0]
    stop_flag = [False]
    real_inspect = archive.inspect_archive

    def cancelling_inspect(path, lib_root, **kwargs):
        inspected[0] += 1
        if inspected[0] == 3:
            stop_flag[0] = True
        return real_inspect(path, lib_root, **kwargs)

    monkeypatch.setattr(archive, "inspect_archive", cancelling_inspect)

    reconciler = KapowarrReconciler(
        jobs, settings, _MockKapowarr(volumes), batch_size=50, sleep=lambda _: None
    )
    report = reconciler.reconcile(stopping=lambda: stop_flag[0])

    assert report.status == "failed"
    assert report.outcomes[0].reason == "reconciliation_cancelled"
    assert inspected[0] == 3


def test_in_batch_archive_activity_exposed_in_ops_dashboard_without_paths_or_heartbeat_drift(
    tmp_path: Path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from comicforge.api.app import create_app
    from comicforge.core.settings import admin_token

    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    wall_now = [time.time() + 10]
    mono_now = [100.0]

    # 100 volumes across 2 batches of 50 (reproducing the Cerebro 0 -> 50 -> 100 batch flow).
    volumes: list[dict] = []
    for vid in range(1, 101):
        title = f"SecretSeries {vid:03d}"
        cbz = _make_tagged_cbz(
            root / title / f"SecretFile_{vid:03d}.cbz",
            series=f"{title} [CV-{9000 + vid}]",
            volume="2024",
            number="1",
        )
        volumes.append(
            {
                "id": vid,
                "title": title,
                "year": 2024,
                "comicvine_id": 9000 + vid,
                "issues": [
                    {
                        "id": 10_000 + vid,
                        "issue_number": "1",
                        "files": [{"id": 20_000 + vid, "filepath": str(cbz)}],
                    }
                ],
            }
        )

    app = create_app(
        state_directory=state,
        client_factory=lambda _u, _k: _MockKapowarr(volumes),
        clock=lambda: wall_now[0],
    )
    api = TestClient(app)
    lifecycle = app.state.get_lifecycle()
    lifecycle._monotonic = lambda: mono_now[0]
    _configure(lifecycle.settings, root, settle_seconds=0)
    lifecycle.jobs.scan_library("comics", settle=0, inspect=False)
    headers = {"Authorization": f"Bearer {admin_token(state)}"}

    # 1. Heartbeat-only updates must NEVER advance archive activity.
    before_hb = api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"]["cycle_progress"]
    assert before_hb["archives_inspected"] == 0
    assert before_hb["last_archive_activity_at"] is None
    wall_now[0] += 15.0
    mono_now[0] += 15.0
    lifecycle.heartbeat()
    after_hb = api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"]["cycle_progress"]
    assert after_hb["archives_inspected"] == 0
    assert after_hb["last_archive_activity_at"] is None

    # 2. Observe dashboard API mid-batch 1 (volumes_processed == 0) and mid-batch 2 (== 50),
    #    including mid-archive on_bytes_read activity without inventing a fake count.
    batch1_snapshots: list[dict] = []
    batch2_snapshots: list[dict] = []
    mid_archive_snapshots: list[dict] = []
    inspect_count = [0]
    real_inspect = archive.inspect_archive

    def observing_inspect(path, lib_root, **kwargs):
        inspect_count[0] += 1
        on_bytes = kwargs.get("on_bytes_read")
        # Simulate a slow single archive emitting mid-inspection byte progress on file #55.
        if inspect_count[0] == 55 and on_bytes is not None:
            wall_now[0] += 2.0
            mono_now[0] += 2.0
            on_bytes(4 * 1024 * 1024)
            snap_mid = api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"][
                "cycle_progress"
            ]
            mid_archive_snapshots.append(snap_mid)
            # Sub-second chunk must be throttled (timestamp unchanged).
            wall_now[0] += 0.2
            mono_now[0] += 0.2
            on_bytes(8 * 1024 * 1024)
            snap_throttled = api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"][
                "cycle_progress"
            ]
            mid_archive_snapshots.append(snap_throttled)

        wall_now[0] += 1.0
        mono_now[0] += 1.0
        result = real_inspect(path, lib_root, **kwargs)
        return result

    monkeypatch.setattr(archive, "inspect_archive", observing_inspect)

    # Also sample dashboard right after archive completion via on_archive_activity wrapper.
    real_invoke = lifecycle._invoke_reconcile

    def wrapped_invoke(
        reconciler, *, stopping, on_progress, on_phase_progress=None, on_archive_activity=None
    ):
        def spy_activity(completed: bool) -> None:
            if on_archive_activity is not None:
                on_archive_activity(completed)
            if completed:
                if inspect_count[0] in (5, 25):
                    batch1_snapshots.append(
                        api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"][
                            "cycle_progress"
                        ]
                    )
                elif inspect_count[0] in (55, 75):
                    batch2_snapshots.append(
                        api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"][
                            "cycle_progress"
                        ]
                    )

        return real_invoke(
            reconciler,
            stopping=stopping,
            on_progress=on_progress,
            on_phase_progress=on_phase_progress,
            on_archive_activity=spy_activity,
        )

    monkeypatch.setattr(lifecycle, "_invoke_reconcile", wrapped_invoke)

    res = lifecycle.run_cycle()
    assert res.status == "completed"

    # Mid-batch 1: completed volumes stay at 0 while real archive inspections advance.
    assert len(batch1_snapshots) == 2
    assert batch1_snapshots[0]["volumes_processed"] == 0
    assert batch1_snapshots[0]["batches_processed"] == 0
    assert batch1_snapshots[0]["archives_inspected"] == 5
    assert batch1_snapshots[1]["volumes_processed"] == 0
    assert batch1_snapshots[1]["archives_inspected"] == 25
    assert (
        batch1_snapshots[1]["last_archive_activity_at"]
        > batch1_snapshots[0]["last_archive_activity_at"]
    )

    # Mid-archive signal on file #55: timestamp advances without inventing a count;
    # sub-second chunk is throttled.
    assert len(mid_archive_snapshots) == 2
    assert mid_archive_snapshots[0]["volumes_processed"] == 50
    assert mid_archive_snapshots[0]["archives_inspected"] == 54
    assert mid_archive_snapshots[0]["last_archive_activity_at"] is not None
    assert (
        mid_archive_snapshots[1]["last_archive_activity_at"]
        == mid_archive_snapshots[0]["last_archive_activity_at"]
    )

    # Mid-batch 2: completed volumes stay at 50 while archives_inspected advances (55 -> 75).
    assert len(batch2_snapshots) == 2
    assert batch2_snapshots[0]["volumes_processed"] == 50
    assert batch2_snapshots[0]["batches_processed"] == 1
    assert batch2_snapshots[0]["archives_inspected"] == 55
    assert batch2_snapshots[1]["volumes_processed"] == 50
    assert batch2_snapshots[1]["archives_inspected"] == 75
    assert (
        batch2_snapshots[1]["last_archive_activity_at"]
        > batch2_snapshots[0]["last_archive_activity_at"]
    )

    # Final completed dashboard state: volumes advance to 100, exact keys only, no paths leaked.
    final_progress = api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"][
        "cycle_progress"
    ]
    assert final_progress["volumes_processed"] == 100
    assert final_progress["volumes_total"] == 100
    assert final_progress["batches_processed"] == 2
    assert final_progress["archives_inspected"] == 100
    assert final_progress["last_archive_activity_at"] is not None
    expected_keys = {
        "phase",
        "volumes_processed",
        "volumes_total",
        "batches_processed",
        "archives_inspected",
        "last_archive_activity_at",
    }
    for snap in [*batch1_snapshots, *batch2_snapshots, *mid_archive_snapshots, final_progress]:
        assert set(snap.keys()) == expected_keys
        serialized = str(snap)
        assert "SecretSeries" not in serialized
        assert "SecretFile" not in serialized
        assert ".cbz" not in serialized


def test_job_processing_limit_does_not_overwrite_archive_volume_totals(tmp_path):
    """After scanning 347 volumes (7 batches) and entering job_processing with limit 100,
    both job_processing and the completed Dashboard summary retain 347 / 347 volumes · 7 batches."""
    from fastapi.testclient import TestClient

    from comicforge.api.app import create_app
    from comicforge.core.settings import admin_token
    from comicforge.modules.tag.reconciliation import ReconciliationReport

    root = tmp_path / "comics"
    root.mkdir()
    state = tmp_path / "state"
    app = create_app(state_directory=state)
    api = TestClient(app)
    ops = app.state.get_ops()
    headers = {"Authorization": f"Bearer {admin_token(state)}"}
    _configure(ops.settings, root)

    lifecycle = ops.lifecycle
    lifecycle._max_jobs_per_cycle = 100
    job_processing_snapshots: list[dict] = []

    class _FakeJob:
        status = "completed"
        result = {"action": "unchanged"}

    class _FakeReconciler:
        def __init__(self) -> None:
            self._remaining_jobs = 3

        def reconcile(
            self,
            *,
            stopping=None,
            on_progress=None,
            on_phase_progress=None,
            on_archive_activity=None,
        ):
            for batch_idx in range(1, 8):
                processed = min(347, batch_idx * 50)
                if on_progress is not None:
                    on_progress(processed, 347)
                if on_phase_progress is not None:
                    on_phase_progress("archive_planning", processed, 347, batch_idx)
            return ReconciliationReport(
                status="completed",
                outcomes=(),
                volume_ids=tuple(range(1, 348)),
                batches_processed=7,
            )

        def run_one(self):
            if self._remaining_jobs <= 0:
                return None
            self._remaining_jobs -= 1
            job_processing_snapshots.append(
                dict(
                    api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"][
                        "cycle_progress"
                    ]
                )
            )
            return _FakeJob()

    lifecycle._client_factory = lambda url, key: object()
    lifecycle._reconciler_factory = lambda jobs, settings, client: _FakeReconciler()

    res = lifecycle.run_cycle()
    assert res.status == "completed"
    assert res.jobs_run == 3

    # During job_processing, archive-volume totals stay 347 / 347 · 7 batches (not 0 / 100).
    assert len(job_processing_snapshots) == 3
    for snap in job_processing_snapshots:
        assert snap["phase"] == "job_processing"
        assert snap["volumes_processed"] == 347
        assert snap["volumes_total"] == 347
        assert snap["batches_processed"] == 7

    # Completed Dashboard summary preserves 347 / 347 volumes · 7 batches.
    final_progress = api.get("/api/ops/dashboard", headers=headers).json()["lifecycle"][
        "cycle_progress"
    ]
    assert final_progress["phase"] == "completed"
    assert final_progress["volumes_processed"] == 347
    assert final_progress["volumes_total"] == 347
    assert final_progress["batches_processed"] == 7
