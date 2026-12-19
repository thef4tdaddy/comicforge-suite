import hashlib
import json

import pytest

from comicforge.migration.legacy import preview_legacy


def test_preflight_is_non_destructive_and_redacted(tmp_path):
    path = tmp_path / "state.json"
    state = {
        "files": {"/private/book.cbz": {"observed": [1, 2], "done": [1, 2]}},
        "pending_folders": ["/private"],
        "pending_refresh": [123],
        "pending_scan": True,
    }
    original = json.dumps(state).encode()
    path.write_bytes(original)
    report = preview_legacy(
        path,
        {
            "MODE": "write",
            "CLEANUP_MODE": "delete",
            "KAPOWARR_API_KEY": "secret-value",
            "KAVITA_URL": "https://private",
            "COMICS_ROOT": "/private",
            "SETTLE_SECONDS": "120",
            "POLL_SECONDS": "invalid",
            "DISCORD_WEBHOOK_URL_FILE": "/private/secret",
        },
    )
    assert path.read_bytes() == original
    assert report["state_sha256"] == hashlib.sha256(original).hexdigest()
    assert report["legacy_done_records_not_trusted"] == 1
    assert report["pending_folder_requests"] == report["pending_refresh_requests"] == 1
    assert report["legacy_pending_scan_needs_expansion"]
    assert report["proposed_numeric_settings"] == {"settle_seconds": 120}
    assert report["invalid_numeric_settings"] == ["POLL_SECONDS"]
    assert not report["ready_for_import"]
    assert "secret-value" not in str(report) and "/private" not in str(report)


@pytest.mark.parametrize("state", ["bad", {"files": []}, {"pending_refresh": [False]}])
def test_invalid_states_fail_closed(tmp_path, state):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError):
        preview_legacy(path, {})


def test_symlink_not_read(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{}")
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(OSError):
        preview_legacy(link, {})
