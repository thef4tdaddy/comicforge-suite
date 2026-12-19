import io
import json
import urllib.error
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from comicforge.integrations.kapowarr import (
    KapowarrAPIError,
    KapowarrClient,
    create_import_webhook,
    create_import_webhook_from_environment,
    read_secret,
)


class SequenceOpener:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, BaseException):
            raise response
        return io.BytesIO(json.dumps({"result": response}).encode())


def test_credentials_use_file_precedence_and_unconfigured_is_disabled(tmp_path):
    key_file = tmp_path / "api-key"
    key_file.write_text(" file-key\n")
    webhook_file = tmp_path / "webhook-token"
    webhook_file.write_text("w" * 32)
    environment = {
        "KAPOWARR_API_KEY": "environment-key",
        "KAPOWARR_API_KEY_FILE": str(key_file),
    }

    assert read_secret("KAPOWARR_API_KEY", environ=environment) == "file-key"
    assert KapowarrClient.from_environment({}) is None
    assert KapowarrClient.from_environment(environment) is not None
    environment["WEBHOOK_TOKEN"] = "e" * 32
    environment["WEBHOOK_TOKEN_FILE"] = str(webhook_file)
    webhook = create_import_webhook_from_environment(Mock(), environment)
    assert webhook is not None
    key_file.unlink()
    with pytest.raises(FileNotFoundError):
        read_secret("KAPOWARR_API_KEY", environ=environment)
    webhook_file.unlink()
    with pytest.raises(FileNotFoundError):
        create_import_webhook_from_environment(Mock(), environment)
    environment.pop("WEBHOOK_TOKEN_FILE")
    assert create_import_webhook_from_environment(Mock(), environment) is not None


def test_endpoint_contracts_and_normalized_mappings():
    volume = {
        "id": 7,
        "title": "Series",
        "year": 2024,
        "comicvine_id": 1234,
        "issues": [
            {
                "id": 8,
                "issue_number": "1",
                "files": [{"id": 9, "filepath": "/library/one.cbz"}],
            }
        ],
    }
    opener = SequenceOpener(
        [{"id": 7, "title": "Series"}],
        volume,
        {"id": 8, "issue_number": "1", "files": [{"filepath": "/library/one.cbz"}]},
        {"id": 9, "filepath": "/library/one.cbz"},
        {"task": "queued"},
    )
    client = KapowarrClient("http://kapowarr:5656/", "secret-value", opener=opener)

    assert client.list_volumes() == [{"id": 7}]
    assert client.get_volume(7) == {
        "id": 7,
        "title": "Series",
        "year": 2024,
        "comicvine_id": 1234,
        "issues": [
            {
                "id": 8,
                "issue_number": "1",
                "files": [{"id": 9, "filepath": "/library/one.cbz"}],
            }
        ],
    }
    assert client.get_issue(8) == {
        "issue_number": "1",
        "files": [{"filepath": "/library/one.cbz"}],
        "id": 8,
    }
    assert client.get_file(9) == {"filepath": "/library/one.cbz", "id": 9}
    assert client.refresh_and_scan(7) == {"task": "queued"}

    requests = [request for request, _ in opener.requests]
    assert [request.full_url.partition("?")[0] for request in requests] == [
        "http://kapowarr:5656/api/volumes",
        "http://kapowarr:5656/api/volumes/7",
        "http://kapowarr:5656/api/issues/8",
        "http://kapowarr:5656/api/files/9",
        "http://kapowarr:5656/api/system/tasks",
    ]
    assert all("api_key=secret-value" in request.full_url for request in requests)
    assert json.loads(requests[-1].data) == {
        "cmd": "refresh_and_scan",
        "volume_id": 7,
    }


def test_refresh_errors_propagate_so_callers_can_retry():
    opener = SequenceOpener(
        urllib.error.URLError("secret-value"),
        {"task": "queued"},
    )
    client = KapowarrClient("http://kapowarr:5656", "secret-value", opener=opener)

    with pytest.raises(KapowarrAPIError) as error:
        client.refresh_and_scan(7)
    assert "secret-value" not in str(error.value)
    assert client.refresh_and_scan(7) == {"task": "queued"}
    assert len(opener.requests) == 2


def test_api_errors_do_not_expose_server_content_or_credentials():
    opener = SequenceOpener(
        urllib.error.HTTPError(
            "http://kapowarr/api/volumes?api_key=secret-value",
            401,
            "secret-value",
            {},
            io.BytesIO(b"secret-value"),
        )
    )
    client = KapowarrClient("http://kapowarr:5656", "secret-value", opener=opener)

    with pytest.raises(KapowarrAPIError) as error:
        client.list_volumes()
    assert "HTTP 401" in str(error.value)
    assert "secret-value" not in str(error.value)
    assert "api_key" not in str(error.value)


def test_client_rejects_redirects_by_default(monkeypatch):
    import comicforge.integrations.kapowarr.client as client_module

    captured = []
    opener = Mock()
    monkeypatch.setattr(
        client_module.urllib.request,
        "build_opener",
        lambda handler: captured.append(handler) or opener,
    )

    KapowarrClient("http://kapowarr:5656", "key")

    assert len(captured) == 1
    assert captured[0].redirect_request(None, None, None, None, None, None) is None


def test_webhook_is_optional_authenticated_and_filters_events():
    wake = Mock()
    assert create_import_webhook(None, wake) is None
    assert create_import_webhook_from_environment(wake, {}) is None
    app = create_import_webhook("a" * 32, wake)
    assert app is not None

    with TestClient(app) as client:
        rejected = client.post("/hooks/wrong", json={"event": "download_completed"})
        ignored = client.post("/hooks/" + "a" * 32, json={"event": "import_failed"})
        accepted = client.post("/hooks/" + "a" * 32, json={"event": "download_completed"})

    assert rejected.status_code == 403
    assert ignored.status_code == accepted.status_code == 202
    wake.assert_called_once_with()


def test_webhook_validates_size_json_and_token_without_logging_payload():
    wake = Mock()
    app = create_import_webhook("b" * 32, wake)
    assert app is not None
    with pytest.raises(ValueError, match="at least 24"):
        create_import_webhook("short", wake)

    with TestClient(app) as client:
        oversized = client.post(
            "/hooks/" + "b" * 32,
            content=b"x" * 16_385,
            headers={"content-type": "application/json"},
        )
        malformed = client.post(
            "/hooks/" + "b" * 32,
            content=b"not-json",
            headers={"content-type": "application/json"},
        )
        empty = client.post(
            "/hooks/" + "b" * 32,
            content=b"",
            headers={"content-type": "application/json"},
        )

    assert oversized.status_code == malformed.status_code == empty.status_code == 400
    wake.assert_not_called()
    assert "b" * 32 not in str(oversized.content + malformed.content)


def test_webhook_redacts_path_and_does_not_disclose_callback_errors():
    import asyncio

    app = create_import_webhook("c" * 32, Mock(side_effect=RuntimeError("private payload")))
    assert app is not None
    body = json.dumps({"event": "download_completed"}).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/hooks/" + "c" * 32,
        "raw_path": ("/hooks/" + "c" * 32).encode(),
        "query_string": b"private-query",
        "headers": [(b"content-length", str(len(body)).encode())],
    }
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    responses = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        responses.append(message)

    asyncio.run(app(scope, receive, send))

    assert scope["path"] == "/hooks/[redacted]"
    assert scope["raw_path"] == b"/hooks/[redacted]"
    assert scope["query_string"] == b""
    assert responses[0]["status"] == 503
    assert responses[1]["body"] == b""


@pytest.mark.parametrize(
    ("method", "identifier", "response"),
    [
        ("get_volume", 7, {"id": 8, "issues": []}),
        ("get_issue", 7, {"id": 8, "issue_number": "1"}),
        ("get_file", 7, {"id": 8, "filepath": "/library/book.cbz"}),
        ("get_file", 7, {"filepath": "/library/book.cbz"}),
        ("get_volume", 1, {"id": True, "issues": []}),
    ],
)
def test_requested_identity_must_match_response(method, identifier, response):
    client = KapowarrClient("http://kapowarr:5656", "key", opener=SequenceOpener(response))
    with pytest.raises(KapowarrAPIError, match="invalid volume/issue mapping"):
        getattr(client, method)(identifier)


def test_invalid_and_duplicate_ids_are_rejected():
    opener = SequenceOpener([{"id": 7}, {"id": "7"}])
    client = KapowarrClient("http://kapowarr:5656", "key", opener=opener)
    with pytest.raises(ValueError, match="identifier"):
        client.get_volume(True)
    assert not opener.requests
    with pytest.raises(KapowarrAPIError, match="invalid volume/issue mapping"):
        client.list_volumes()


@pytest.mark.parametrize(
    "response",
    [
        {"id": 7},
        {"id": 7, "issues": [{"id": 8, "issue_number": "1"}]},
    ],
)
def test_volume_snapshot_requires_issue_and_file_lists(response):
    client = KapowarrClient("http://kapowarr:5656", "key", opener=SequenceOpener(response))

    with pytest.raises(KapowarrAPIError, match="invalid volume/issue mapping"):
        client.get_volume(7)
