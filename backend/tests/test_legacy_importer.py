import hashlib
import json

import pytest

from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore
from comicforge.migration.importer import (
    ROLLBACK_LIMITATIONS,
    LegacyLibraryMapping,
    LegacyMigrationImporter,
)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_legacy_import_preserves_sources_forces_safe_defaults_and_is_idempotent(tmp_path):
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
    history_file = src / "historical-log.json"
    history_file.write_text(
        json.dumps(
            [
                {
                    "comicvine_volume_id": 123,
                    "issue_number": "1",
                    "file_sha256": "a" * 64,
                    "relative_path": "Series A/book.cbz",
                    "kavita_series_id": 10,
                    "kavita_chapter_id": 101,
                    "sessions": [{"pagesRead": 20}],
                },
                {"bad_entry": True},
            ]
        ),
        encoding="utf-8",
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
    assert preview["history_records_found"] == 2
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

    # Pending deliveries are held in 'review', never blindly queued as eligible.
    deliveries = importer.deliveries.list_deliveries()
    assert len(deliveries) == 2
    assert all(d.state == "review" for d in deliveries)

    # Source files remain 100% untouched.
    assert (_sha(state_file), _sha(discord_file), _sha(history_file)) == before_hashes

    # Idempotent retry does not duplicate records.
    retry = importer.import_legacy(
        state_file,
        legacy_env,
        mapping,
        discord_state_file=discord_file,
        history_file=history_file,
    )
    assert retry.already_imported is True
    assert len(importer.deliveries.list_deliveries()) == 2


def test_legacy_import_rejects_corrupted_state_without_mutating_settings(tmp_path):
    lib_root = tmp_path / "comics"
    lib_root.mkdir()
    bad_state = tmp_path / "bad.json"
    bad_state.write_text("{not valid json", encoding="utf-8")

    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    importer = LegacyMigrationImporter(jobs, settings)
    with pytest.raises(ValueError, match="Invalid legacy state JSON"):
        importer.import_legacy(
            bad_state,
            {},
            LegacyLibraryMapping(library_id="comics", comicforge_root=lib_root),
        )
    assert settings.snapshot()["revision"] == 0
