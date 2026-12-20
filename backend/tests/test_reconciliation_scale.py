"""Regression tests for #107: Kapowarr snapshot scaling, shared file IDs, and lifecycle logs."""

from __future__ import annotations

import logging
import os
import time
import zipfile
from pathlib import Path

from comicforge.core.jobs import JobStore
from comicforge.core.lifecycle import RuntimeLifecycle
from comicforge.core.settings import Library, RuntimeSettings, SettingsStore, SettingsUpdate
from comicforge.integrations.kapowarr import KapowarrAPIError
from comicforge.modules.audit.retention import RetentionService
from comicforge.modules.tag import KapowarrReconciler


class ScaleKapowarr:
    """In-memory Kapowarr client supporting large libraries, transient errors, and hooks."""

    def __init__(
        self,
        volumes: list[dict],
        *,
        transient_failures: dict[int, int] | None = None,
        permanent_failure_volume: int | None = None,
        on_get_volume=None,
    ) -> None:
        self.volumes = {vol["id"]: vol for vol in volumes}
        self.transient_failures = dict(transient_failures or {})
        self.permanent_failure_volume = permanent_failure_volume
        self.on_get_volume = on_get_volume
        self.list_calls = 0
        self.volume_calls: list[int] = []

    def list_volumes(self):
        self.list_calls += 1
        return [{"id": vid} for vid in self.volumes]

    def get_volume(self, volume_id: int):
        self.volume_calls.append(volume_id)
        if self.on_get_volume is not None:
            self.on_get_volume(volume_id)
        if volume_id == self.permanent_failure_volume:
            raise KapowarrAPIError(f"Kapowarr GET /api/volumes/{volume_id}: HTTP 502")
        remaining = self.transient_failures.get(volume_id, 0)
        if remaining > 0:
            self.transient_failures[volume_id] = remaining - 1
            raise KapowarrAPIError(f"Kapowarr GET /api/volumes/{volume_id}: temporary timeout")
        return self.volumes[volume_id]


class ScaleKavita:
    """Minimal Kavita mock for retention mapping scale tests."""

    def __init__(self, entries: list[dict]) -> None:
        self.entries = entries

    def inventory(self):
        return list(self.entries)


def _make_cbz(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
    old = time.time() - 600
    os.utime(path, (old, old))
    return path


def _configure(
    settings: SettingsStore,
    root: Path,
    *,
    kapowarr_api_key: str = "super-secret-kap-key-12345",
    kavita_enabled: bool = False,
) -> None:
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"])
    lib_kwargs: dict[str, object] = {"id": "comics", "root": str(root)}
    if kavita_enabled:
        lib_kwargs["kavita_root"] = "/kavita/comics"
    cfg = cfg.model_copy(
        update={
            "libraries": [Library(**lib_kwargs)],
            "settle_seconds": 0,
            "modules": cfg.modules.model_copy(update={"forgetag": True}),
            "kapowarr": cfg.kapowarr.model_copy(
                update={
                    "url": "http://kapowarr.invalid",
                    "enabled": True,
                    "confirmed_identity": "kap-1",
                }
            ),
            "kavita": cfg.kavita.model_copy(
                update={
                    "url": "http://kavita.invalid" if kavita_enabled else "",
                    "enabled": kavita_enabled,
                    "confirmed_identity": "kav-1" if kavita_enabled else None,
                }
            ),
        }
    )
    secrets = {"kapowarr_api_key": kapowarr_api_key}
    if kavita_enabled:
        secrets["kavita_api_key"] = "super-secret-kav-key-67890"
    settings.update(
        SettingsUpdate.model_validate(
            {
                "revision": snap["revision"],
                "settings": cfg.model_dump(),
                "secrets": secrets,
            }
        )
    )


def _build_volumes(
    root: Path,
    volume_count: int,
    *,
    issues_per_volume: int = 1,
    real_files_limit: int = 10,
) -> list[dict]:
    volumes: list[dict] = []
    issue_seq = 1
    file_seq = 1
    created = 0
    for vid in range(1, volume_count + 1):
        issues = []
        for idx in range(1, issues_per_volume + 1):
            rel = Path(f"Series {vid}") / f"issue_{idx}.cbz"
            full = root / rel
            if created < real_files_limit:
                _make_cbz(full)
                created += 1
            issues.append(
                {
                    "id": issue_seq,
                    "issue_number": str(idx),
                    "comicvine_id": 100_000 + issue_seq,
                    "files": [{"id": file_seq, "filepath": str(full)}],
                }
            )
            issue_seq += 1
            file_seq += 1
        volumes.append(
            {
                "id": vid,
                "title": f"Series {vid}",
                "year": 2024,
                "comicvine_id": 50_000 + vid,
                "issues": issues,
            }
        )
    return volumes


def test_cerebro_scale_347_volumes_reconciles_in_batches_with_heartbeats_and_logs(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(logging.getLogger("comicforge"), "propagate", True)
    root = tmp_path / "library"
    root.mkdir()
    volumes = _build_volumes(root, 347, issues_per_volume=1, real_files_limit=5)
    now = [time.time() + 10]

    def advance_clock_per_volume(_vid: int) -> None:
        # Simulate ~1s per volume so a 347-volume fetch exceeds stale_seconds=180s
        # unless heartbeats are updated during batched fetching!
        now[0] += 1.0

    client = ScaleKapowarr(volumes, on_get_volume=advance_clock_per_volume)
    jobs = JobStore(tmp_path / "state", clock=lambda: now[0])
    settings = SettingsStore(jobs)
    _configure(settings, root, kapowarr_api_key="top-secret-kap-token")

    lifecycle = RuntimeLifecycle(
        jobs,
        settings,
        client_factory=lambda u, k: client,
        clock=lambda: now[0],
        stale_seconds=180.0,
    )

    caplog.set_level(logging.INFO, logger="comicforge.lifecycle")
    # First cycle settles the 5 real files; second cycle queues preview jobs.
    first = lifecycle.run_cycle()
    assert first.status == "completed"
    assert first.volumes_processed == 347
    assert first.batches_processed == 7  # ceil(347 / 50)
    assert first.report is not None
    assert len(first.report.volume_ids) == 347
    assert first.report.batches_processed == 7

    # Heartbeat stayed fresh throughout the 347s simulated fetch.
    status = lifecycle.status()
    assert status["healthy"] is True
    assert status["stale"] is False
    assert status["cycle_progress"]["volumes_processed"] == 347
    assert status["cycle_progress"]["batches_processed"] == 7
    code, ready = lifecycle.readiness()
    assert code == 200 and ready["ready"] is True

    # Logs include start, progress, and completion without leaking credentials.
    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Lifecycle cycle started" in log_text
    assert "Reconciliation snapshot progress: 50/347 volumes (1 batches)" in log_text
    assert "Reconciliation snapshot progress: 347/347 volumes (7 batches)" in log_text
    assert "Lifecycle cycle completed: volumes=347 batches=7" in log_text
    assert "top-secret-kap-token" not in log_text

    # Second cycle queues preview jobs for the 5 real settled files.
    second = lifecycle.run_cycle()
    assert second.status == "completed"
    assert second.jobs_run == 5


def test_1200_volumes_and_12000_files_reconcile_in_bounded_batches(tmp_path: Path) -> None:
    root = tmp_path / "library"
    root.mkdir()
    volumes = _build_volumes(root, 1_200, issues_per_volume=10, real_files_limit=6)
    client = ScaleKapowarr(volumes)
    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    _configure(settings, root)

    reconciler = KapowarrReconciler(jobs, settings, client, batch_size=50, sleep=lambda _: None)
    progress: list[tuple[int, int]] = []
    first = reconciler.reconcile(on_progress=lambda done, total: progress.append((done, total)))
    assert first.status == "completed"
    assert len(first.volume_ids) == 1_200
    assert first.batches_processed == 24  # 1200 / 50
    assert first.outcomes_truncated is True
    assert len(first.outcomes) == 500
    assert sum(first.outcome_counts.values()) == 12_000
    assert progress[0] == (0, 1_200)
    assert progress[-1] == (1_200, 1_200)
    assert len(progress) == 25  # initial (0, 1200) + 24 batches

    # Second pass queues the 6 real CBZ files.
    second = reconciler.reconcile()
    assert second.status == "completed"
    queued = [o for o in second.outcomes if o.status == "queued"]
    assert len(queued) == 6
    assert len(jobs.list_jobs()) == 6

    # Explicit caller-provided caps are still enforced when specified.
    capped_volumes = KapowarrReconciler(jobs, settings, client, max_volumes=100)
    cap_vol_report = capped_volumes.reconcile()
    assert cap_vol_report.status == "failed"
    assert cap_vol_report.outcomes[0].reason == "kapowarr_snapshot_limit_exceeded"

    capped_files = KapowarrReconciler(jobs, settings, client, max_files=10_000)
    cap_file_report = capped_files.reconcile()
    assert cap_file_report.status == "failed"
    assert cap_file_report.outcomes[0].reason == "kapowarr_snapshot_limit_exceeded"


def test_transient_retry_recovers_and_mid_snapshot_failure_or_cancel_fails_closed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    volumes = _build_volumes(root, 120, issues_per_volume=1, real_files_limit=3)
    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    _configure(settings, root)

    # 1. Transient KapowarrAPIError recovers via bounded retries.
    sleeps: list[float] = []
    flaky = ScaleKapowarr(volumes, transient_failures={75: 2})
    reconciler = KapowarrReconciler(
        jobs,
        settings,
        flaky,
        batch_size=50,
        fetch_retries=2,
        retry_backoff_seconds=0.1,
        sleep=sleeps.append,
    )
    ok = reconciler.reconcile()
    assert ok.status == "completed"
    assert len(ok.volume_ids) == 120
    assert sleeps == [0.1, 0.2]

    # 2. Permanent mid-snapshot KapowarrAPIError fails closed with zero jobs queued.
    failing = ScaleKapowarr(volumes, permanent_failure_volume=60)
    failing_rec = KapowarrReconciler(
        jobs,
        settings,
        failing,
        batch_size=50,
        fetch_retries=1,
        retry_backoff_seconds=0.05,
        sleep=lambda _: None,
    )
    failed = failing_rec.reconcile()
    assert failed.status == "failed"
    assert failed.outcomes[0].reason == "kapowarr_volume_fetch_failed"
    assert jobs.list_jobs() == []

    # 3. Cancellation via stopping() mid-snapshot aborts cleanly with zero jobs queued.
    seen = [0]

    def stop_after_batch() -> bool:
        return seen[0] >= 55

    cancel_client = ScaleKapowarr(
        volumes, on_get_volume=lambda _v: seen.__setitem__(0, seen[0] + 1)
    )
    cancel_rec = KapowarrReconciler(jobs, settings, cancel_client, batch_size=50)
    cancelled = cancel_rec.reconcile(stopping=stop_after_batch)
    assert cancelled.status == "failed"
    assert cancelled.outcomes[0].reason == "kapowarr_snapshot_cancelled"
    assert jobs.list_jobs() == []
    assert seen[0] < 120


def test_shared_file_ids_and_duplicate_issue_ids_isolated_without_blocking_clean_volumes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    tpb = _make_cbz(root / "Collected" / "tpb_vol1.cbz")
    clean_a = _make_cbz(root / "Clean A" / "issue1.cbz")
    clean_b = _make_cbz(root / "Clean B" / "issue1.cbz")
    dup_issue_a = _make_cbz(root / "DupIssue" / "part_a.cbz")
    dup_issue_b = _make_cbz(root / "DupIssue" / "part_b.cbz")

    volumes = [
        # Collected edition: 3 issues share the exact same Kapowarr file_id=500.
        {
            "id": 1,
            "title": "Collected",
            "year": 2024,
            "comicvine_id": 1001,
            "issues": [
                {"id": 10, "issue_number": "1", "files": [{"id": 500, "filepath": str(tpb)}]},
                {"id": 11, "issue_number": "2", "files": [{"id": 500, "filepath": str(tpb)}]},
                {"id": 12, "issue_number": "3", "files": [{"id": 500, "filepath": str(tpb)}]},
            ],
        },
        # Unrelated clean volume A.
        {
            "id": 2,
            "title": "Clean A",
            "year": 2024,
            "comicvine_id": 1002,
            "issues": [
                {"id": 20, "issue_number": "1", "files": [{"id": 501, "filepath": str(clean_a)}]}
            ],
        },
        # Duplicate issue_id=30 across two entries.
        {
            "id": 3,
            "title": "DupIssue",
            "year": 2024,
            "comicvine_id": 1003,
            "issues": [
                {
                    "id": 30,
                    "issue_number": "1",
                    "files": [{"id": 502, "filepath": str(dup_issue_a)}],
                },
                {
                    "id": 30,
                    "issue_number": "2",
                    "files": [{"id": 503, "filepath": str(dup_issue_b)}],
                },
            ],
        },
        # Unrelated clean volume B.
        {
            "id": 4,
            "title": "Clean B",
            "year": 2024,
            "comicvine_id": 1004,
            "issues": [
                {"id": 40, "issue_number": "1", "files": [{"id": 504, "filepath": str(clean_b)}]}
            ],
        },
        # Conflicting cross-volume shared file_id=555 across volumes 5 and 6.
        {
            "id": 5,
            "title": "Conflict A",
            "year": 2024,
            "comicvine_id": 1005,
            "issues": [
                {"id": 50, "issue_number": "1", "files": [{"id": 555, "filepath": str(tpb)}]}
            ],
        },
        {
            "id": 6,
            "title": "Conflict B",
            "year": 2024,
            "comicvine_id": 1006,
            "issues": [
                {"id": 60, "issue_number": "1", "files": [{"id": 555, "filepath": str(tpb)}]}
            ],
        },
    ]

    client = ScaleKapowarr(volumes)
    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    _configure(settings, root)
    jobs.scan_library("comics", settle=0, inspect=False)
    reconciler = KapowarrReconciler(jobs, settings, client)

    # First pass settles clean files; second pass queues clean files while holding ambiguous ones.
    reconciler.reconcile()
    report = reconciler.reconcile()

    assert report.status == "completed"
    shared_outcomes = [o for o in report.outcomes if o.volume_id == 1]
    assert len(shared_outcomes) == 3
    assert all(o.status == "review" for o in shared_outcomes)
    assert all(o.reason == "collected_edition_shared_file" for o in shared_outcomes)

    conflict_outcomes = [o for o in report.outcomes if o.volume_id in (5, 6)]
    assert len(conflict_outcomes) == 2
    assert all(o.status == "review" for o in conflict_outcomes)
    assert all(o.reason == "ambiguous_shared_file_id" for o in conflict_outcomes)

    dup_issue_outcomes = [o for o in report.outcomes if o.volume_id == 3]
    assert len(dup_issue_outcomes) == 2
    assert all(o.status == "review" for o in dup_issue_outcomes)
    assert all(o.reason == "ambiguous_kapowarr_mapping" for o in dup_issue_outcomes)

    clean_outcomes = [o for o in report.outcomes if o.volume_id in (2, 4)]
    assert [o.status for o in clean_outcomes] == ["queued", "queued"]
    queued_paths = {job.relative_path for job in jobs.list_jobs()}
    assert queued_paths == {"Clean A/issue1.cbz", "Clean B/issue1.cbz"}
    with jobs._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM forgetag_snapshot_stage").fetchone()[0] == 0


def test_retention_resolve_mappings_scales_past_100_volumes_and_10000_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    # 1,050 volumes x 10 issues = 10,500 files (> old 100 volume & 10,000 file caps).
    volumes = _build_volumes(root, 1_050, issues_per_volume=10, real_files_limit=5)
    kavita_entries = [
        {
            "series": {"id": 500 + idx},
            "chapter": {
                "id": 900 + idx,
                "pages": 20,
                "pagesRead": 20,
                "files": [{"filePath": f"/kavita/comics/Series 1/issue_{idx}.cbz"}],
            },
        }
        for idx in range(1, 6)
    ]

    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    _configure(settings, root, kavita_enabled=True)

    kap = ScaleKapowarr(volumes, transient_failures={200: 1})
    kav = ScaleKavita(kavita_entries)
    retention = RetentionService(
        jobs,
        settings,
        kapowarr_factory=lambda u, k: kap,
        kavita_factory=lambda u, k: kav,
        batch_size=50,
        fetch_retries=2,
        retry_backoff_seconds=0.01,
        sleep=lambda _: None,
    )

    progress: list[tuple[int, int]] = []
    res = retention.resolve_mappings(on_progress=lambda done, total: progress.append((done, total)))
    assert res.status == "completed"
    assert len(res.mappings) == 5
    assert progress[0] == (0, 1_050)
    assert progress[-1] == (1_050, 1_050)
    assert len(progress) == 22  # initial (0, 1050) + 21 batches of 50

    # Cancellation during retention snapshot fails closed cleanly.
    cancelled = retention.resolve_mappings(stopping=lambda: True)
    assert cancelled.status == "failed"
    assert cancelled.error == "kapowarr_snapshot_cancelled"
    assert cancelled.mappings == ()


def test_bounded_outcomes_and_sqlite_staging_preserve_durable_reviews_and_cross_batch_isolation(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    now = [time.time() + 10]
    jobs = JobStore(state, clock=lambda: now[0])
    settings = SettingsStore(jobs)
    _configure(settings, root)

    # 80 normal issues + 1 same-volume TPB (2 issues sharing file_id 9001)
    # + 1 cross-volume conflict (vol 1 and vol 82 sharing file_id 9002 across batches).
    volumes: list[dict] = []
    for vid in range(1, 81):
        cbz = _make_cbz(root / f"Series {vid:03d}" / "Issue 001.cbz")
        volumes.append(
            {
                "id": vid,
                "title": f"Series {vid:03d}",
                "year": 2024,
                "comicvine_id": 10_000 + vid,
                "issues": [
                    {
                        "id": 1000 + vid,
                        "issue_number": "1",
                        "files": [{"id": 2000 + vid, "filepath": str(cbz)}],
                    }
                ],
            }
        )
    tpb_path = _make_cbz(root / "Collected" / "TPB Vol 1.cbz")
    volumes.append(
        {
            "id": 81,
            "title": "Collected",
            "year": 2024,
            "comicvine_id": 10_081,
            "issues": [
                {
                    "id": 8101,
                    "issue_number": "1",
                    "files": [{"id": 9001, "filepath": str(tpb_path)}],
                },
                {
                    "id": 8102,
                    "issue_number": "2",
                    "files": [{"id": 9001, "filepath": str(tpb_path)}],
                },
            ],
        }
    )
    conflict_path = _make_cbz(root / "Conflict" / "Shared.cbz")
    volumes[0]["issues"].append(
        {"id": 8201, "issue_number": "99", "files": [{"id": 9002, "filepath": str(conflict_path)}]}
    )
    volumes.append(
        {
            "id": 82,
            "title": "Other Volume",
            "year": 2024,
            "comicvine_id": 10_082,
            "issues": [
                {
                    "id": 8202,
                    "issue_number": "1",
                    "files": [{"id": 9002, "filepath": str(conflict_path)}],
                }
            ],
        }
    )

    jobs.scan_library("comics", settle=0, inspect=False)
    reconciler = KapowarrReconciler(
        jobs,
        settings,
        ScaleKapowarr(volumes),
        batch_size=15,
        max_report_outcomes=25,
        sleep=lambda _d: None,
    )
    report = reconciler.reconcile()

    assert report.status == "completed"
    # Diagnostic outcomes sample is strictly capped while aggregate counts remain exact.
    assert report.outcomes_truncated is True
    assert len(report.outcomes) == 25
    assert report.outcome_counts["queued"] == 80
    assert report.outcome_counts["review"] == 4  # 2 TPB + 2 cross-volume conflict

    # Every durable review record is preserved in SQLite even though report.outcomes was capped.
    with jobs._connect() as db:
        stage_rows = db.execute("SELECT COUNT(*) FROM forgetag_snapshot_stage").fetchone()[0]
        stage_ids = db.execute("SELECT COUNT(*) FROM forgetag_stage_ids").fetchone()[0]
        stage_paths = db.execute("SELECT COUNT(*) FROM forgetag_stage_paths").fetchone()[0]
        review_rows = db.execute(
            "SELECT result FROM forgetag_reconciliation WHERE status='review'"
        ).fetchall()
    assert stage_rows == 0
    assert stage_ids == 0
    assert stage_paths == 0
    reasons = sorted(r["result"] for r in review_rows)
    assert sum("collected_edition_shared_file" in r for r in reasons) == 2
    assert sum("ambiguous_shared_file_id" in r for r in reasons) == 2


def test_retention_resolve_mappings_stages_in_sqlite_and_caps_review_samples(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    now = [time.time() + 10]
    jobs = JobStore(state, clock=lambda: now[0])
    settings = SettingsStore(jobs)
    _configure(settings, root, kavita_enabled=True)

    volumes = [
        {
            "id": vid,
            "title": f"Unmapped {vid}",
            "year": 2024,
            "comicvine_id": 50_000 + vid,
            "issues": [
                {
                    "id": 60_000 + vid,
                    "comicvine_id": 70_000 + vid,
                    "issue_number": "1",
                    "files": [{"id": 80_000 + vid, "filepath": str(root / f"vol{vid}" / "01.cbz")}],
                }
            ],
        }
        for vid in range(1, 51)
    ]

    retention = RetentionService(
        jobs,
        settings,
        kapowarr_factory=lambda _u, _k: ScaleKapowarr(volumes),
        kavita_factory=lambda _u, _k: ScaleKavita([]),
        batch_size=10,
        max_review_samples=12,
        sleep=lambda _d: None,
    )
    res = retention.resolve_mappings()

    assert res.status == "completed"
    assert len(res.review) == 12
    assert res.review_total == 50
    with jobs._connect() as db:
        staged = db.execute("SELECT COUNT(*) FROM retention_snapshot_stage").fetchone()[0]
    assert staged == 0
