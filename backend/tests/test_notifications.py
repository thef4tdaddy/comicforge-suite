import json
from unittest.mock import MagicMock, patch

import pytest

from comicforge.core.notifications import (
    DiscordNotifier,
    NotificationEvent,
    NotificationSink,
)
from comicforge.core.notifications.discord import COLORS, NoRedirect
from comicforge.core.notifications.forgetag import (
    ForgeTagNotificationAdapter,
    processing_embed,
    retention_embed,
)
from comicforge.integrations import comicvine


def report(rows=(), scan="not_requested"):
    return {
        "mode": "write",
        "files": list(rows),
        "scan_request": scan,
        "kavita_connection": {"status": "connected"},
    }


def test_error_deduplication_survives_restart_and_notifies_recovery(tmp_path):
    with patch.object(DiscordNotifier, "send", return_value=True) as send:
        notifier = ForgeTagNotificationAdapter(tmp_path)
        notifier.update(error="HTTP 401")
        ForgeTagNotificationAdapter(tmp_path).update(error="HTTP 401")
        assert send.call_count == 1

        notifier.update(report=report())
        assert "recovered" in send.call_args.args[0]
        notifier.update(report=report())
        assert send.call_count == 2


def test_existing_legacy_state_is_read_without_conversion(tmp_path):
    legacy_state = {
        "error": "HTTP 401",
        "attention": ["stable-item-hash"],
        "kavita_problem": "scan_retry",
    }
    state_file = tmp_path / "discord-state.json"
    state_file.write_text(json.dumps(legacy_state))

    with patch.object(DiscordNotifier, "send") as send:
        notifier = ForgeTagNotificationAdapter(tmp_path)
        notifier.update(error="HTTP 401")

    send.assert_not_called()
    assert notifier.state == legacy_state
    assert json.loads(state_file.read_text()) == legacy_state


def test_changes_attention_and_scan_card_are_deduplicated(tmp_path):
    with patch.object(DiscordNotifier, "send", return_value=True) as send:
        notifier = ForgeTagNotificationAdapter(tmp_path)
        rows = [
            {"file": "/private/comics/book.cbz", "status": "written"},
            {"file": "/private/comics/review.cbz", "status": "review"},
        ]
        notifier.update(report=report(rows, "accepted"))
        message = send.call_args.args[0]
        assert "book.cbz" in message
        assert "/private" not in message
        assert "1 new items" in message
        assert "not confirmed" in message

        notifier.update(report=report(rows[1:]))
        assert send.call_count == 1


def test_delivery_failure_isolated_and_retried_without_logging_webhook(tmp_path, caplog):
    with patch.object(
        DiscordNotifier, "send", side_effect=[ValueError("secret-webhook-url"), True]
    ) as send:
        notifier = ForgeTagNotificationAdapter(tmp_path)
        notifier.update(error="HTTP 401")
        assert "secret-webhook-url" not in caplog.text
        assert "error" not in notifier.state
        notifier.update(error="HTTP 401")
        assert notifier.state["error"] == "HTTP 401"
        assert send.call_count == 2


def test_transport_suppresses_mentions_and_bounds_embed(tmp_path):
    with patch("comicforge.core.notifications.discord.urllib.request.build_opener") as build_opener:
        response = MagicMock()
        response.__enter__.return_value.status = 204
        build_opener.return_value.open.return_value = response
        notifier = DiscordNotifier(
            tmp_path, webhook_url="https://discord.com/api/webhooks/private-token"
        )
        assert notifier.send("@everyone" + "x" * 3000)

        request = build_opener.return_value.open.call_args.args[0]
        payload = json.loads(request.data)
        assert payload["allowed_mentions"] == {"parse": []}
        assert "content" not in payload
        assert len(payload["embeds"][0]["description"]) <= 2500
        assert payload["embeds"][0]["footer"]["text"] == "ComicForge"


def test_generic_events_are_available_to_modules_and_deduplicated(tmp_path):
    with patch.object(DiscordNotifier, "send", return_value=True) as send:
        sink: NotificationSink = DiscordNotifier(tmp_path)
        for module in ("Core", "Tag", "Optimize", "Audit"):
            event = NotificationEvent(
                module=module,
                title=f"{module} update",
                description="Completed",
                severity="success",
                dedupe_key=f"{module}:job-1",
            )
            assert sink.notify(event)
            assert not sink.notify(event)
        assert send.call_count == 4
        assert "Audit" in json.dumps(send.call_args.kwargs["card"]["footer"])


def test_generic_event_delivery_failure_is_best_effort_and_retried(tmp_path):
    notifier = DiscordNotifier(tmp_path)
    event = NotificationEvent("Core", "Job failed", severity="error", dedupe_key="job-1")
    with patch.object(DiscordNotifier, "send", side_effect=ValueError("secret-url")) as send:
        assert not notifier.notify(event)
        assert notifier.state == {}
        send.side_effect = None
        send.return_value = True
        assert notifier.notify(event)


def test_webhook_credentials_and_redirects_are_rejected(tmp_path):
    notifier = DiscordNotifier(tmp_path, webhook_url="******example.com/hook")
    with pytest.raises(ValueError, match="Invalid Discord webhook URL"):
        notifier.send("test")
    handler = NoRedirect()
    assert (
        handler.redirect_request(None, None, None, None, None, None, "https://example.com") is None
    )


def test_countdown_cards_keep_preview_warning_and_hide_full_paths():
    event = {
        "file": "/private/comics/Green Lantern.cbz",
        "status": "three_days",
        "mode": "write",
        "due": 1800000000,
    }
    card = retention_embed(event, 3)
    assert card["color"] == COLORS["warning"]
    assert "<t:1800000000:f>" in json.dumps(card)
    assert "Keep" in json.dumps(card)
    assert "/private" not in json.dumps(card)

    event["mode"] = "preview"
    card = retention_embed(event, 3)
    assert "Preview" in card["title"]
    assert "Deletion is disabled" in json.dumps(card)


def test_processing_card_is_bounded_and_preserves_scan_caveat():
    rows = [{"file": "/private/" + "x" * 2000 + ".cbz", "status": "converted"}] * 100
    card = processing_embed(report(rows, "accepted"), None, [])
    assert "/private/" not in json.dumps(card)
    assert "not confirmed" in json.dumps(card)
    assert len(json.dumps(card)) < 6000


def test_error_processing_card_is_red():
    assert processing_embed(None, "HTTP 401", [])["color"] == COLORS["error"]


def test_multiple_instances_merge_dedupe_state(tmp_path):
    first = DiscordNotifier(tmp_path)
    second = DiscordNotifier(tmp_path)
    a = NotificationEvent("Core", "A", dedupe_key="core:a")
    b = NotificationEvent("Tag", "B", dedupe_key="tag:b")
    with patch.object(DiscordNotifier, "send", return_value=True) as send:
        assert first.notify(a)
        assert second.notify(b)
        assert not first.notify(b)
        assert not second.notify(a)
        assert send.call_count == 2
    assert set(DiscordNotifier(tmp_path).state["events"]) == {"core:a", "tag:b"}


def test_contention_and_retry_preserve_state(tmp_path):
    first = DiscordNotifier(tmp_path)
    second = DiscordNotifier(tmp_path)
    event = NotificationEvent("Core", "Done", dedupe_key="a")
    with patch.object(DiscordNotifier, "send", return_value=True) as send:
        with first._state_transaction():
            assert not second.notify(event)
            send.assert_not_called()
        assert second.notify(event)
        assert not first.notify(event)


def test_legacy_and_generic_events_share_transaction(tmp_path):
    adapter = ForgeTagNotificationAdapter(tmp_path)
    generic = DiscordNotifier(tmp_path)
    with patch.object(DiscordNotifier, "send", return_value=True):
        assert generic.notify(NotificationEvent("Core", "A", dedupe_key="a"))
        adapter.update(error="HTTP 401")
        assert generic.notify(NotificationEvent("Tag", "B", dedupe_key="b"))
    state = DiscordNotifier(tmp_path).state
    assert state["error"] == "HTTP 401"
    assert set(state["events"]) == {"a", "b"}


def test_corrupt_state_and_raw_error_remain_private(tmp_path):
    state_file = tmp_path / "discord-state.json"
    state_file.write_text("{")
    with patch.object(DiscordNotifier, "send", return_value=True) as send:
        assert not DiscordNotifier(tmp_path).notify(NotificationEvent("Core", "A"))
        send.assert_not_called()
        assert state_file.read_text() == "{"
    state_file.unlink()
    with patch.object(DiscordNotifier, "send", return_value=True) as send:
        adapter = ForgeTagNotificationAdapter(tmp_path)
        adapter.update(error="private-token /private/path")
        adapter.update(error="private-token /private/path")
        assert send.call_count == 1
        assert "private-token" not in str(send.call_args)
        assert "private-token" not in state_file.read_text()


def test_cover_lookup_is_bounded_and_rejects_untrusted_urls():
    response = MagicMock()
    cover = "https://comicvine.gamespot.com/a/uploads/scale_small/example.jpg"
    response.__enter__.return_value.read.return_value = json.dumps(
        {
            "status_code": 1,
            "results": {
                "id": 123,
                "image": {"small_url": "https://other.example/cover.jpg", "thumb_url": cover},
            },
        }
    ).encode()
    with patch("comicforge.integrations.comicvine.urllib.request.build_opener") as opener:
        opener.return_value.open.return_value = response
        assert comicvine._fetch_volume_cover("test-only-key", 123) == cover
        assert comicvine._fetch_volume_cover("test-only-key", 124) is None
        response.__enter__.return_value.read.return_value = b"x" * (64 * 1024 + 1)
        assert comicvine._fetch_volume_cover("test-only-key", 123) is None
        opener.return_value.open.side_effect = TimeoutError
        assert comicvine._fetch_volume_cover("test-only-key", 123) is None


def test_single_written_book_includes_optional_cover():
    rows = [{"file": "series/issue.cbz", "status": "written"}]
    data = report(rows)
    cover = "https://comicvine.gamespot.com/a/uploads/scale_small/example.jpg"
    data["series_cover_url"] = cover
    assert processing_embed(data, None, [])["thumbnail"] == {"url": cover}
    data["mode"] = "preview"
    assert "thumbnail" not in processing_embed(data, None, [])


def test_cover_cache_reuses_urls_and_throttles_distinct_ids(monkeypatch):
    cache = comicvine._CoverCache()
    now = [100.0]
    monkeypatch.setattr(comicvine.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(comicvine, "_CACHE_SIZE", 1)
    url = "https://comicvine.gamespot.com/a/uploads/scale_small/example.jpg"
    with patch.object(comicvine, "_fetch_volume_cover", return_value=url) as fetch:
        assert cache.get("test-only-key", 123) == url
        assert cache.get("test-only-key", 123) == url
        assert cache.get("test-only-key", 124) is None
        fetch.assert_called_once_with("test-only-key", 123)
        now[0] += comicvine._REQUEST_INTERVAL
        assert cache.get("test-only-key", 124) == url
        assert list(cache.entries) == [124]
        now[0] += comicvine._CACHE_TTL
        assert cache.get("test-only-key", 124) == url
        assert fetch.call_count == 3


def test_cover_lookup_honors_rate_limit_retry_after(monkeypatch):
    cache = comicvine._CoverCache()
    now = [100.0]
    monkeypatch.setattr(comicvine.time, "monotonic", lambda: now[0])
    with patch.object(comicvine.urllib.request, "build_opener") as opener:
        opener.return_value.open.side_effect = comicvine.HTTPError(
            "https://comicvine.gamespot.com/api/", 429, "rate limit", {"Retry-After": "1800"}, None
        )
        assert cache.get("test-only-key", 123) is None
        now[0] += 1799
        assert cache.get("test-only-key", 124) is None
        assert opener.call_count == 1
        now[0] += 1
        opener.return_value.open.side_effect = TimeoutError
        assert cache.get("test-only-key", 124) is None
        assert opener.call_count == 2
