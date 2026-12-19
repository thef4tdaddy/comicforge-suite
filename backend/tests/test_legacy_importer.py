import hashlib
import json

import pytest

from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsConflict, SettingsStore
from comicforge.migration.__main__ import main as cli_main
from comicforge.migration.importer import (
    ROLLBACK_LIMITATIONS,
    LegacyLibraryMapping,
    LegacyMigrationImporter,
)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_legacy_bundle(tmp_path):
    lib_root = tmp_path / "comics"
    lib_root.mkdir()
    src = tmp_path / "legacy"
    src.mkdir()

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

    # True legacy retention.py historical-log.json object shape!
    history_file = src / "historical-log.json"
    history_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "scope": "b" * 64,
                "candidates": {"cand-1": {"first_completed": 100}},
                "records": [
                    {
                        "sha256": "a" * 64,
                        "comicvine_volume_id": 123,
                        "comicvine_issue_id": 9001,
                        "kapowarr_issue": {"id": 2, "issue_number": "1"},
                        "file": "Series A/book.cbz",
                        "kavita_series_id": 10,
                        "kavita_chapter_id": 101,
                        "series_reading_history": [{"pagesRead": 20}],
                        "deleted_at": 1700000000.0,
                    },
                    {"malformed": True},
                ],
                "restorations": [{"id": "r1"}],
            }
        ),
        encoding="utf-8",
    )
    return lib_root, state_file, discord_file, history_file


def test_real_legacy_object_shape_safe_defaults_idempotency_and_conflict(tmp_path):
    lib_root, state_file, discord_file, history_file = _make_legacy_bundle(tmp_path)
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
    assert preview["history_records_found"] == 2
    assert preview["history_candidates_found"] == 1
    assert preview["history_restorations_found"] == 1
    assert "super-secret-do-not-leak" not in json.dumps(preview)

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
    assert result.unverified_done_held == 1
    assert result.pending_refreshes_held_for_review == 1
    assert result.pending_folders_held_for_review == 1
    assert result.history_records_imported == 1
    assert result.history_candidates_held_for_review == 1
    assert result.discord_state_imported is True
    assert result.rollback_limitations == ROLLBACK_LIMITATIONS
    assert "history_entry_1_malformed_held_for_review" in result.review_items

    # Safe defaults MUST be enforced regardless of legacy MODE=write / CLEANUP_MODE=write.
    saved = settings.snapshot()["settings"]
    assert saved["processing_mode"] == "preview"
    assert saved["remove_cbr_source"] is False
    assert saved["retention"]["mode"] == "off"
    assert saved["settle_seconds"] == 120
    assert saved["poll_seconds"] == 180

    # Source files remain 100% untouched.
    assert (_sha(state_file), _sha(discord_file), _sha(history_file)) == before_hashes

    # Exact idempotent retry returns already_imported=True without duplicating rows.
    retry = importer.import_legacy(
        state_file,
        legacy_env,
        mapping,
        discord_state_file=discord_file,
        history_file=history_file,
    )
    assert retry.already_imported is True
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


def test_atomic_rollback_on_mid_transaction_failure_and_operator_cli(tmp_path, capsys):
    lib_root, state_file, discord_file, history_file = _make_legacy_bundle(tmp_path)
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

    # 2. Operator CLI preview (redacted, read-only) & apply --confirm work cleanly.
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
    assert json.loads(out_prev)["history_records_found"] == 2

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
    assert rc_apply == 0
    out_apply = json.loads(capsys.readouterr().out)
    assert out_apply["already_imported"] is False
    assert out_apply["history_records_imported"] == 1
    assert SettingsStore(JobStore(state_dir)).snapshot()["settings"]["settle_seconds"] == 90
