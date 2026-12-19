"""Tests for self-verifying, recoverable legacy Kapowarr-tagger migration (#70, #80, #93)."""

import hashlib
import json
from pathlib import Path

import pytest

from comicforge.core.jobs import JobStore
from comicforge.core.settings import (
    RetentionSettings,
    RuntimeSettings,
    SettingsConflict,
    SettingsStore,
    SettingsUpdate,
)
from comicforge.migration.__main__ import main as cli_main
from comicforge.migration.importer import (
    ROLLBACK_LIMITATIONS,
    LegacyLibraryMapping,
    LegacyMigrationImporter,
    format_verification_summary,
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_legacy_bundle(tmp_path: Path, *, include_malformed: bool = True):
    lib_root = tmp_path / "comics"
    lib_root.mkdir(parents=True, exist_ok=True)
    src = tmp_path / "legacy"
    src.mkdir(parents=True, exist_ok=True)

    state_file = src / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "files": {"/old/book.cbz": {"done": {"size": 100}, "first_seen": 1}},
                "pending_refresh": [42],
                "pending_folders": ["Series A"],
                "pending_scan": True,
            }
        ),
        encoding="utf-8",
    )
    discord_file = src / "discord-state.json"
    discord_file.write_text(json.dumps({"events": {"evt-1": "hash-1"}}), encoding="utf-8")

    records = [
        {
            "sha256": "a" * 64,
            "comicvine_volume_id": 123,
            "comicvine_issue_id": 9001,
            "kapowarr_issue": {"id": 2, "issue_number": "1"},
            "file": "Series A/book.cbz",
            "kavita_series_id": 10,
            "kavita_chapter_id": 101,
            "series_reading_history": [{"pagesRead": 20, "privateTitle": "Secret Session"}],
            "first_completed_at": 1699000000.0,
            "deleted_at": 1700000000.0,
        }
    ]
    if include_malformed:
        records.append({"malformed": True})

    # True legacy retention.py historical-log.json object shape!
    history_file = src / "historical-log.json"
    history_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "scope": "b" * 64,
                "candidates": {"cand-1": {"first_completed": 100}},
                "records": records,
                "restorations": [
                    {
                        "id": "r1",
                        "sha256": "a" * 64,
                        "restored_at": 1700500000.0,
                        "kavita_chapter_id": 202,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return lib_root, state_file, discord_file, history_file


def test_real_legacy_object_shape_safe_defaults_archival_idempotency_and_conflict(tmp_path):
    lib_root, state_file, discord_file, history_file = _make_legacy_bundle(
        tmp_path, include_malformed=False
    )
    before_hashes = (_sha(state_file), _sha(discord_file), _sha(history_file))
    legacy_env = {
        "SETTLE_SECONDS": "120",
        "POLL_SECONDS": "180",
        "MODE": "write",
        "CONVERT_CBR": "true",
        "REMOVE_CBR_SOURCE": "true",
        "CLEANUP_MODE": "write",
        "KAPOWARR_API_KEY": "super-secret-do-not-leak",
        "UNKNOWN_LEGACY_FLAG": "1",
    }

    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)

    preview = importer.preview(
        state_file, legacy_env, discord_state_file=discord_file, history_file=history_file
    )
    assert preview["unsupported_fields"] == ["UNKNOWN_LEGACY_FLAG"]
    assert preview["history_records_found"] == 1
    assert preview["history_records_valid"] == 1
    assert preview["history_records_malformed"] == 0
    assert preview["reading_sessions_found"] == 1
    assert preview["history_candidates_found"] == 1
    assert preview["history_restorations_found"] == 1
    assert "super-secret-do-not-leak" not in json.dumps(preview)
    assert "Secret Session" not in json.dumps(preview)

    mapping = LegacyLibraryMapping(
        library_id="comics",
        comicforge_root=lib_root,
        kapowarr_root="/kapowarr/comics",
        kavita_root="/kavita/comics",
        kapowarr_url="http://kapowarr.invalid",
        kavita_url="http://kavita.invalid",
        kapowarr_confirmed_identity="kap-1",
        kavita_confirmed_identity="kav-1",
    )
    result = importer.import_legacy(
        state_file,
        legacy_env,
        mapping,
        discord_state_file=discord_file,
        history_file=history_file,
    )

    assert not result.already_imported
    assert result.backup_verified is True
    assert result.backup_path is not None and Path(result.backup_path).is_dir()
    assert result.verification.overall_status == "verified"
    assert result.verification.history["inserted"] == 1
    assert result.verification.history["verified"] == 1
    assert result.verification.restorations["inserted"] == 1
    assert result.verification.restorations["verified"] == 1
    assert result.verification.discord["verified"] == 1
    assert result.unverified_done_held == 1
    assert result.pending_refreshes_held_for_review == 1
    assert result.pending_folders_held_for_review == 1
    assert result.history_records_imported == 1
    assert result.history_candidates_held_for_review == 1
    assert result.discord_state_imported is True
    assert result.rollback_limitations == ROLLBACK_LIMITATIONS
    assert "Secret Session" not in format_verification_summary(result.verification)

    # Lossless archival preserves original extra timestamps & restoration records.
    with jobs._connect() as db:
        arch = db.execute("SELECT raw_json FROM legacy_history_archive").fetchall()
        rest = db.execute("SELECT raw_json FROM legacy_restorations_archive").fetchall()
    assert len(arch) == 1
    assert json.loads(arch[0]["raw_json"])["first_completed_at"] == 1699000000.0
    assert len(rest) == 1
    assert json.loads(rest[0]["raw_json"])["restored_at"] == 1700500000.0

    # Safe defaults MUST be enforced regardless of legacy MODE=write / CLEANUP_MODE=write.
    saved = settings.snapshot()["settings"]
    assert saved["processing_mode"] == "preview"
    assert saved["remove_cbr_source"] is False
    assert saved["retention"]["mode"] == "off"
    assert saved["settle_seconds"] == 120
    assert saved["poll_seconds"] == 180

    # Source files remain 100% untouched.
    assert (_sha(state_file), _sha(discord_file), _sha(history_file)) == before_hashes

    # Exact idempotent retry re-verifies actual persisted state without duplicating rows.
    retry = importer.import_legacy(
        state_file,
        legacy_env,
        mapping,
        discord_state_file=discord_file,
        history_file=history_file,
    )
    assert retry.already_imported is True
    assert retry.verification.overall_status == "verified"
    assert len(importer.deliveries.list_deliveries()) == 2

    # Conflicting reimport of same source bundle with different mapping is rejected!
    other_mapping = LegacyLibraryMapping(
        library_id="comics",
        comicforge_root=lib_root,
        kapowarr_url="http://other-kapowarr.invalid",
    )
    with pytest.raises(SettingsConflict, match="Conflicting legacy reimport"):
        importer.import_legacy(
            state_file,
            legacy_env,
            other_mapping,
            discord_state_file=discord_file,
            history_file=history_file,
        )


def test_discord_write_failure_recovery_and_retention_gating(tmp_path):
    lib_root, state_file, discord_file, history_file = _make_legacy_bundle(
        tmp_path, include_malformed=False
    )
    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)
    mapping = LegacyLibraryMapping(
        library_id="comics",
        comicforge_root=lib_root,
        kavita_url="http://kavita.invalid",
        kavita_confirmed_identity="kav-1",
    )

    # Simulate crash/IO failure writing discord-state.json AFTER SQLite commit.
    with pytest.raises(OSError, match="Simulated Discord dedupe write failure"):
        importer.import_legacy(
            state_file,
            {},
            mapping,
            discord_state_file=discord_file,
            history_file=history_file,
            _fail_discord_write=True,
        )

    # Standalone verification catches the missing Discord entry!
    ver_broken = importer.verify_import(
        state_file, {}, mapping, discord_state_file=discord_file, history_file=history_file
    )
    assert ver_broken.overall_status == "incomplete"
    assert ver_broken.discord["missing"] == 1

    # Retention activation MUST be blocked while migration is incomplete!
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={"retention": RetentionSettings(mode="preview", keep_list_id=9)}
    )
    with pytest.raises(ValueError, match="incomplete"):
        settings.update(SettingsUpdate(revision=snap["revision"], settings=cfg))

    # Identical retry repairs discord-state.json, verifies it, and unblocks retention!
    repaired = importer.import_legacy(
        state_file, {}, mapping, discord_state_file=discord_file, history_file=history_file
    )
    assert repaired.already_imported is True
    assert repaired.discord_state_imported is True
    assert repaired.verification.overall_status == "verified"
    assert repaired.verification.discord["verified"] == 1

    # Now retention preview can be enabled!
    snap2 = settings.snapshot()
    cfg2 = RuntimeSettings.model_validate(snap2["settings"]).model_copy(
        update={"retention": RetentionSettings(mode="preview", keep_list_id=9)}
    )
    updated = settings.update(SettingsUpdate(revision=snap2["revision"], settings=cfg2))
    assert updated["settings"]["retention"]["mode"] == "preview"


def test_duplicates_conflicts_malformed_kavita_ids_and_resolution(tmp_path):
    lib_root, state_file, discord_file, history_file = _make_legacy_bundle(
        tmp_path, include_malformed=False
    )
    scope = "b" * 64
    # Pre-seed an existing conflicting row for rec_id of sha='c'*64 and exact match for 'd'*64.
    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)

    conflict_rec_id = hashlib.sha256(f"{scope}:123:9002:{'c' * 64}".encode()).hexdigest()
    exact_rec_id = hashlib.sha256(f"{scope}:123:9003:{'d' * 64}".encode()).hexdigest()
    with jobs._connect() as db:
        db.execute(
            """INSERT INTO retention_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                conflict_rec_id,
                scope,
                123,
                9002,
                "2",
                "c" * 64,
                "comics",
                "Series A/issue2.cbz",
                10,
                102,
                json.dumps([{"pagesRead": 99}], sort_keys=True),
                1700000000.0,
                None,
                None,
            ),
        )
        db.execute(
            """INSERT INTO retention_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                exact_rec_id,
                scope,
                123,
                9003,
                "3",
                "d" * 64,
                "comics",
                "Series A/issue3.cbz",
                10,
                103,
                json.dumps([{"pagesRead": 15}], sort_keys=True),
                1700000000.0,
                None,
                None,
            ),
        )

    base_new = {
        "sha256": "a" * 64,
        "comicvine_volume_id": 123,
        "comicvine_issue_id": 9001,
        "issue_number": "1",
        "file": "Series A/issue1.cbz",
        "kavita_series_id": 10,
        "kavita_chapter_id": 101,
        "series_reading_history": [{"pagesRead": 20}],
    }
    history_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "scope": scope,
                "candidates": {},
                "records": [
                    base_new,
                    dict(base_new),  # exact duplicate in source
                    {
                        "sha256": "c" * 64,
                        "comicvine_volume_id": 123,
                        "comicvine_issue_id": 9002,
                        "issue_number": "2",
                        "file": "Series A/issue2.cbz",
                        "kavita_series_id": 10,
                        "kavita_chapter_id": 102,
                        "series_reading_history": [{"pagesRead": 10}],  # conflicts with DB!
                    },
                    {
                        "sha256": "d" * 64,
                        "comicvine_volume_id": 123,
                        "comicvine_issue_id": 9003,
                        "issue_number": "3",
                        "file": "Series A/issue3.cbz",
                        "kavita_series_id": 10,
                        "kavita_chapter_id": 103,
                        "series_reading_history": [{"pagesRead": 15}],  # exact existing in DB!
                    },
                    {
                        "sha256": "e" * 64,
                        "comicvine_volume_id": 123,
                        "comicvine_issue_id": 9004,
                        "issue_number": "4",
                        "kavita_series_id": "not-an-int",  # malformed Kavita ID — must not crash!
                        "kavita_chapter_id": True,
                        "series_reading_history": [],
                    },
                ],
                "restorations": [],
            }
        ),
        encoding="utf-8",
    )

    mapping = LegacyLibraryMapping(library_id="comics", comicforge_root=lib_root)
    result = importer.import_legacy(
        state_file, {}, mapping, discord_state_file=discord_file, history_file=history_file
    )

    # Conflicting row is NEVER counted as inserted or verified; original DB row untouched!
    assert result.history_records_imported == 1
    assert result.verification.overall_status == "incomplete"
    assert result.verification.history["inserted"] == 1
    assert result.verification.history["exact_existing"] == 1
    assert result.verification.history["duplicate_in_source"] == 1
    assert result.verification.history["conflicting"] == 1
    assert result.verification.history["malformed"] == 1
    with jobs._connect() as db:
        kept = db.execute(
            "SELECT sessions_json FROM retention_history WHERE id=?", (conflict_rec_id,)
        ).fetchone()
    assert json.loads(kept["sessions_json"]) == [{"pagesRead": 99}]

    # Retention is blocked until explicit reviewed resolution is recorded.
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={"retention": RetentionSettings(mode="preview", keep_list_id=9)}
    )
    with pytest.raises(ValueError, match="incomplete"):
        settings.update(SettingsUpdate(revision=snap["revision"], settings=cfg))

    importer.record_reviewed_resolution(result.import_id, "Reviewed conflict and malformed entry")
    updated = settings.update(SettingsUpdate(revision=snap["revision"], settings=cfg))
    assert updated["settings"]["retention"]["mode"] == "preview"


def test_atomic_rollback_and_cli_exit_codes(tmp_path, capsys):
    lib_root, state_file, discord_file, history_file = _make_legacy_bundle(
        tmp_path, include_malformed=True
    )
    env_file = tmp_path / "legacy.env"
    env_file.write_text(
        "SETTLE_SECONDS=90\nMODE=write\nKAPOWARR_API_KEY=secret\n", encoding="utf-8"
    )

    # 1. Mid-transaction failure rolls back settings, deliveries, and history atomically!
    state_dir = tmp_path / "state"
    jobs = JobStore(state_dir)
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)
    mapping = LegacyLibraryMapping(library_id="comics", comicforge_root=lib_root)

    with pytest.raises(RuntimeError, match="Simulated"):
        importer.import_legacy(
            state_file,
            {"SETTLE_SECONDS": "90"},
            mapping,
            discord_state_file=discord_file,
            history_file=history_file,
            _fail_before_commit=True,
        )
    assert settings.snapshot()["revision"] == 0
    assert importer.deliveries.list_deliveries() == []
    assert importer.retention.export_reading_history() == []

    # 2. Operator CLI preview (redacted, read-only) returns 0.
    rc_prev = cli_main(
        [
            "preview",
            "--state-file",
            str(state_file),
            "--env-file",
            str(env_file),
            "--discord-state",
            str(discord_file),
            "--history-file",
            str(history_file),
        ]
    )
    assert rc_prev == 0
    out_prev = capsys.readouterr().out
    assert "secret" not in out_prev
    assert json.loads(out_prev)["history_records_malformed"] == 1

    # 3. CLI apply on bundle with malformed record returns nonzero exit code (2)!
    rc_apply = cli_main(
        [
            "apply",
            "--state-dir",
            str(state_dir),
            "--state-file",
            str(state_file),
            "--library-id",
            "comics",
            "--library-root",
            str(lib_root),
            "--env-file",
            str(env_file),
            "--discord-state",
            str(discord_file),
            "--history-file",
            str(history_file),
            "--confirm",
        ]
    )
    assert rc_apply == 2
    captured = capsys.readouterr()
    out_apply = json.loads(captured.out)
    assert out_apply["verification"]["overall_status"] == "incomplete"
    assert "Migration verification: INCOMPLETE" in captured.err
    assert SettingsStore(JobStore(state_dir)).snapshot()["settings"]["settle_seconds"] == 90

    # 4. CLI verify on clean bundle in fresh state dir returns 0!
    clean_root, clean_state, clean_disc, clean_hist = _make_legacy_bundle(
        tmp_path / "clean", include_malformed=False
    )
    clean_dir = tmp_path / "clean_state"
    rc_clean = cli_main(
        [
            "apply",
            "--state-dir",
            str(clean_dir),
            "--state-file",
            str(clean_state),
            "--library-id",
            "comics",
            "--library-root",
            str(clean_root),
            "--discord-state",
            str(clean_disc),
            "--history-file",
            str(clean_hist),
            "--confirm",
        ]
    )
    assert rc_clean == 0
    capsys.readouterr()
    rc_ver = cli_main(
        [
            "verify",
            "--state-dir",
            str(clean_dir),
            "--state-file",
            str(clean_state),
            "--library-id",
            "comics",
            "--library-root",
            str(clean_root),
            "--discord-state",
            str(clean_disc),
            "--history-file",
            str(clean_hist),
        ]
    )
    assert rc_ver == 0
    assert json.loads(capsys.readouterr().out)["overall_status"] == "verified"


def test_actual_kapowarr_tagger_nested_schema_dict_restorations_outbox_and_scans(tmp_path):
    """Representative fixture matching actual kapowarr-tagger/retention.py historical-log.json."""
    lib_root = tmp_path / "comics"
    lib_root.mkdir()
    src = tmp_path / "legacy"
    src.mkdir()

    state_file = src / "state.json"
    state_file.write_text(
        json.dumps(
            {"files": {}, "pending_refresh": [], "pending_folders": [], "pending_scan": False}
        ),
        encoding="utf-8",
    )
    discord_file = src / "discord-state.json"
    discord_file.write_text(json.dumps({"events": {"evt-real": "sig-1"}}), encoding="utf-8")

    # Exact top-level and nested record shape produced by kapowarr-tagger/retention.py!
    history_file = src / "historical-log.json"
    history_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "scope": "f" * 64,
                "candidates": {
                    "123:9002": {
                        "since": 1700000000.0,
                        "marker": {"chapter_id": 102, "file": "/comics/Series A/issue2.cbz"},
                        "notice_token": "tok-1",
                        "notice_stages": ["preview:countdown_started"],
                    }
                },
                "records": [
                    {
                        "id": "rec-uuid-1",
                        "identity": "123:9001",
                        "sha256": "a" * 64,
                        "exported_at": 1700100000.0,
                        "completed_observed_at": 1697500000.0,
                        "series": {"id": 10, "libraryId": 2, "name": "Series A"},
                        "chapter": {
                            "id": 101,
                            "pages": 24,
                            "pagesRead": 24,
                            "files": [{"filePath": "/kavita/comics/Series A/issue1.cbz"}],
                        },
                        "file": {"id": 55, "filepath": "/comics/Series A/issue1.cbz"},
                        "comicvine_volume_id": 123,
                        "comicvine_issue_id": 9001,
                        "kapowarr_volume": {
                            "id": 1,
                            "title": "Series A",
                            "year": 2024,
                            "comicvine_id": 123,
                        },
                        "kapowarr_issue": {
                            "id": 20,
                            "issue_number": "1",
                            "title": "Issue One",
                            "date": "2024-01-01",
                            "comicvine_id": 9001,
                        },
                        "series_reading_history": [{"sessionId": 1, "pagesRead": 24}],
                        "outcome": "deleted",
                        "events": [],
                        "deleted_at": 1700100005.0,
                    }
                ],
                "restorations": {"123:9001:101:12345": {"time": 1700500000.0, "chapter_id": 101}},
                "notification_outbox": {
                    "deleted:rec-uuid-1": {
                        "file": "issue1.cbz",
                        "status": "deleted",
                        "mode": "write",
                    }
                },
                "pending_scan_libraries": [2],
            }
        ),
        encoding="utf-8",
    )

    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)

    # 1. Preview accepts dict restorations, nested records, outbox & pending_scan_libraries!
    prev = importer.preview(
        state_file, {}, discord_state_file=discord_file, history_file=history_file
    )
    assert prev["history_records_found"] == 1
    assert prev["history_records_valid"] == 1
    assert prev["history_records_malformed"] == 0
    assert prev["history_restorations_found"] == 1
    assert prev["history_restorations_valid"] == 1
    assert prev["history_candidates_found"] == 1
    assert prev["history_notification_outbox_found"] == 1
    assert prev["history_pending_scan_libraries_found"] == 1

    # 2. Apply & verify normalize nested series/chapter/file cleanly and archive losslessly!
    mapping = LegacyLibraryMapping(
        library_id="comics",
        comicforge_root=lib_root,
        kapowarr_root="/comics",
        kavita_root="/kavita/comics",
        kapowarr_url="http://kapowarr.invalid",
        kavita_url="http://kavita.invalid",
        kapowarr_confirmed_identity="kap-1",
        kavita_confirmed_identity="kav-1",
    )
    res = importer.import_legacy(
        state_file, {}, mapping, discord_state_file=discord_file, history_file=history_file
    )
    assert res.verification.overall_status == "verified"
    assert res.history_records_imported == 1
    assert res.verification.restorations["inserted"] == 1
    assert res.verification.restorations["verified"] == 1
    assert res.verification.held_for_review["notification_outbox"] == 1
    assert res.verification.held_for_review["pending_scan_libraries"] == 1
    assert any("notification outbox" in item for item in res.review_items)
    assert any("pending Kavita library scans" in item for item in res.review_items)

    # Verify normalized retention_history row did NOT stringify file dict and got real Kavita IDs!
    exported = importer.retention.export_reading_history()
    assert len(exported) == 1
    assert exported[0]["kavita_series_id"] == 10
    assert exported[0]["kavita_chapter_id"] == 101
    assert exported[0]["relative_path"] == "/comics/Series A/issue1.cbz"
    assert exported[0]["deleted_at"] == 1700100005.0

    # Verify lossless archival of dict restoration (both key and value preserved) and nested record!
    with jobs._connect() as db:
        rest_row = db.execute("SELECT raw_json FROM legacy_restorations_archive").fetchone()
        hist_row = db.execute("SELECT raw_json FROM legacy_history_archive").fetchone()
    assert json.loads(rest_row["raw_json"]) == {
        "key": "123:9001:101:12345",
        "value": {"chapter_id": 101, "time": 1700500000.0},
    }
    assert json.loads(hist_row["raw_json"])["completed_observed_at"] == 1697500000.0

    # 3. Standalone verify & idempotent repeat import both succeed cleanly!
    ver = importer.verify_import(
        state_file, {}, mapping, discord_state_file=discord_file, history_file=history_file
    )
    assert ver.overall_status == "verified"
    retry = importer.import_legacy(
        state_file, {}, mapping, discord_state_file=discord_file, history_file=history_file
    )
    assert retry.already_imported is True
    assert retry.verification.overall_status == "verified"
