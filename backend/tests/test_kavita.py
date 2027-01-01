import io
import json
import os
import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from comicforge.integrations.kavita import (
    KavitaClient,
    KavitaError,
    KavitaLibraryResolutionError,
    ScanRequest,
    check_kavita,
)


class Response(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200, headers: dict | None = None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {}


def configured_environment(**overrides: str) -> dict[str, str]:
    return {
        "KAVITA_URL": "http://kavita:5000",
        "KAVITA_API_KEY": "private-key",
        **overrides,
    }


def test_connection_check_uses_authenticated_read_only_get() -> None:
    with (
        patch.dict(os.environ, configured_environment(), clear=True),
        patch("urllib.request.build_opener") as build,
    ):
        build.return_value.open.return_value = Response(b'[{"id":1}]')

        assert check_kavita() == {"status": "connected", "accessible_libraries": 1}

    request = build.return_value.open.call_args.args[0]
    assert request.get_method() == "GET"
    assert request.full_url == "http://kavita:5000/api/Library/libraries"
    assert request.get_header("X-api-key") == "private-key"
    assert request.data is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            urllib.error.HTTPError("secret-url", 401, "private-key", {}, None),
            "authentication_failed",
        ),
        (urllib.error.HTTPError("secret-url", 403, "private-key", {}, None), "access_denied"),
        (urllib.error.HTTPError("secret-url", 500, "private-key", {}, None), "http_error"),
    ],
)
def test_connection_errors_are_redacted(error: Exception, expected: str) -> None:
    with (
        patch.dict(os.environ, configured_environment(), clear=True),
        patch("urllib.request.build_opener") as build,
    ):
        build.return_value.open.side_effect = error

        result = check_kavita()

    assert result["status"] == expected
    assert "private-key" not in str(result)
    if expected == "http_error":
        assert result["http_status"] == 500


def test_connection_check_rejects_wrong_response_shape() -> None:
    with (
        patch.dict(os.environ, configured_environment(), clear=True),
        patch("urllib.request.build_opener") as build,
    ):
        build.return_value.open.return_value = Response(b"{}")

        assert check_kavita() == {"status": "invalid_response"}


def test_missing_connection_configuration_is_reported() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert check_kavita() == {"status": "configuration_error"}


def test_folder_scan_maps_path_and_reports_queued_state() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "comics"
        folder = root / "Series"
        root.mkdir()
        client = KavitaClient("http://kavita:5000", "private-key")

        with patch("urllib.request.build_opener") as build:
            build.return_value.open.return_value = Response(b"", status=200)

            result = client.request_folder_scan(folder, root, "/library")

        request = build.return_value.open.call_args.args[0]
        assert result == ScanRequest(http_status=200, state="queued")
        assert request.full_url == "http://kavita:5000/api/Library/scan-folder"
        assert request.get_method() == "POST"
        assert request.get_header("X-api-key") is None
        assert json.loads(request.data) == {
            "apiKey": "private-key",
            "folderPath": "/library/Series",
            "abortOnNoSeriesMatch": False,
        }


def test_folder_scan_rejects_root_traversal_and_relative_kavita_root() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "comics"
        root.mkdir()
        client = KavitaClient("http://kavita:5000", "private-key")
        with pytest.raises(ValueError, match="library-root"):
            client.request_folder_scan(root, root, "/library")
        with pytest.raises(ValueError, match="inside"):
            client.request_folder_scan(Path(directory) / "outside", root, "/library")
        with pytest.raises(ValueError, match="absolute"):
            client.request_folder_scan(root / "Series", root, "library")


def test_scan_failure_exposes_retry_contract_without_secret() -> None:
    client = KavitaClient("http://kavita:5000", "private-key")
    with patch("urllib.request.build_opener") as build:
        build.return_value.open.side_effect = urllib.error.HTTPError(
            "secret-url", 503, "private-key", {}, None
        )
        with pytest.raises(KavitaError) as error:
            client.request_folder_scan("/comics/Series", "/comics", "/library")

    assert error.value.retryable
    assert error.value.http_status == 503
    assert "private-key" not in str(error.value)


def test_history_is_paged_and_rejects_repeated_pages() -> None:
    client = KavitaClient("http://kavita:5000", "private-key")
    with patch.object(
        client,
        "_request",
        side_effect=[
            ([{"sessionId": 1}], {"Pagination": '{"totalPages": 2}'}),
            ([{"sessionId": 2}], {"Pagination": '{"totalPages": 2}'}),
        ],
    ) as request:
        assert client.history(4) == [{"sessionId": 1}, {"sessionId": 2}]

    assert request.call_args_list[0].args[0] == (
        "Stats/reading-history/series/4?tzId=Etc%2FUTC&pageNumber=1&pageSize=100"
    )
    assert request.call_args_list[1].args[0].endswith("pageNumber=2&pageSize=100")

    with patch.object(client, "_request", return_value=([{"sessionId": 1}], {})):
        with pytest.raises(KavitaError, match="Repeated pagination"):
            client.history(4)


def test_keep_chapter_and_inventory_preserve_normalized_contracts() -> None:
    client = KavitaClient("http://kavita:5000", "private-key")
    with (
        patch.object(
            client,
            "_request",
            side_effect=[
                ({"id": 8}, {}),
                ([{"chapterId": "3"}], {}),
                ([{"chapters": [{"id": 3}]}], {}),
                ({"id": 3, "pages": 12, "pagesRead": 12}, {}),
            ],
        ),
        patch.object(client, "paged", return_value=[{"id": 2, "name": "Series"}]),
    ):
        assert client.keep(8) == {3}
        assert client.inventory() == [
            {
                "series": {"id": 2, "name": "Series"},
                "chapter": {"id": 3, "pages": 12, "pagesRead": 12},
            }
        ]


def test_reading_progress_write_requires_explicit_authorization() -> None:
    client = KavitaClient("http://kavita:5000", "private-key")
    with patch.object(client, "_request") as request:
        with pytest.raises(PermissionError, match="explicit authorization"):
            client.mark_chapter_read(2, 3)
        request.assert_not_called()

        client.mark_chapter_read(2, 3, authorized=True)

    request.assert_called_once_with(
        "Reader/mark-chapter-read",
        {"seriesId": 2, "chapterId": 3, "generateReadingSession": False},
    )


def test_api_key_file_takes_precedence() -> None:
    with tempfile.TemporaryDirectory() as directory:
        key_file = Path(directory) / "kavita-key"
        key_file.write_text(" file-key\n", encoding="utf-8")
        with patch.dict(
            os.environ,
            configured_environment(KAVITA_API_KEY_FILE=str(key_file)),
            clear=True,
        ):
            client = KavitaClient.from_environment()

    assert client.api_key == "file-key"


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@example.test",
        "https://example.test?api_key=secret",
        "https://example.test#private",
        "https://example.test:99999",
        "https://",
        "ftp://example.test",
        "https://example.test/\nprivate",
    ],
)
def test_unsafe_base_url_rejected_without_echoing_value(url):
    with pytest.raises(ValueError, match="^Invalid Kavita URL$"):
        KavitaClient(url, "private-key")


def test_bad_credentials_and_pagination_fail_closed():
    with pytest.raises(ValueError, match="KAVITA_API_KEY"):
        KavitaClient("https://example.test", "key\nX-Extra: secret")
    client = KavitaClient("https://example.test", "key")
    with patch.object(
        client, "_request", return_value=([{"sessionId": 1}], {"Pagination": '{"totalPages":0}'})
    ):
        with pytest.raises(KavitaError, match="Invalid pagination"):
            client.history(3)


def test_kavita_remote_root_traversal_is_rejected():
    client = KavitaClient("https://example.test", "key")
    with pytest.raises(ValueError, match="absolute"):
        client.request_folder_scan("/comics/Series", "/comics", "/library/../outside")


def test_resolve_library_id_handles_unique_missing_and_ambiguous_matches() -> None:
    client = KavitaClient("http://kavita:5000", "private-key")
    with patch.object(
        client,
        "libraries",
        return_value=[
            {"id": 1, "name": "Comics", "folders": ["/kavita/comics/"]},
            {"id": 2, "name": "Manga", "folders": ["/kavita/manga"]},
        ],
    ):
        assert client.resolve_library_id("/kavita/comics") == 1

    with patch.object(
        client,
        "libraries",
        return_value=[{"id": 2, "name": "Manga", "folders": ["/kavita/manga"]}],
    ):
        with pytest.raises(KavitaLibraryResolutionError) as missing:
            client.resolve_library_id("/kavita/comics")
        assert missing.value.reason == "kavita_library_not_found"

    with patch.object(
        client,
        "libraries",
        return_value=[
            {"id": 1, "name": "Comics A", "folders": ["/kavita/comics"]},
            {"id": 3, "name": "Comics B", "folders": ["/kavita/comics/"]},
        ],
    ):
        with pytest.raises(KavitaLibraryResolutionError) as ambiguous:
            client.resolve_library_id("/kavita/comics")
        assert ambiguous.value.reason == "kavita_library_ambiguous"


def test_request_library_scan_uses_authenticated_post_and_reports_queued() -> None:
    client = KavitaClient("http://kavita:5000", "private-key")
    with patch("urllib.request.build_opener") as build:
        build.return_value.open.return_value = Response(b"", status=200)
        result = client.request_library_scan(7)

    request = build.return_value.open.call_args.args[0]
    assert result == ScanRequest(http_status=200, state="queued")
    assert request.get_method() == "POST"
    assert request.full_url == "http://kavita:5000/api/Library/scan?libraryId=7&force=false"
    assert request.get_header("X-api-key") == "private-key"

    with pytest.raises(ValueError, match="positive integer"):
        client.request_library_scan(0)


def test_has_series_issue_verifies_tagged_series_and_normalized_issue() -> None:
    client = KavitaClient("http://kavita:5000", "private-key")
    with (
        patch.object(
            client,
            "paged",
            return_value=[
                {"id": 528, "name": "Wolverine: Revenge: Red Band", "libraryId": 1},
                {
                    "id": 601,
                    "name": "Wolverine: Revenge: Red Band [CV-159343]",
                    "libraryId": 1,
                },
            ],
        ),
        patch.object(
            client,
            "_request",
            return_value=(
                [
                    {
                        "id": 10,
                        "chapters": [
                            {"id": 101, "number": "5", "minNumber": 5.0, "maxNumber": 5.0}
                        ],
                    }
                ],
                {},
            ),
        ),
    ):
        assert client.has_series_issue(
            "Wolverine: Revenge: Red Band [CV-159343]", "005", library_id=1
        )
        assert not client.has_series_issue(
            "Wolverine: Revenge: Red Band [CV-159343]", "005", library_id=2
        )
        assert not client.has_series_issue(
            "Wolverine: Revenge: Red Band [CV-159343]", "6", library_id=1
        )


def test_reading_lists_and_keep_verification_use_read_only_calls():
    pagination = {"Pagination": json.dumps({"totalPages": 1})}
    with patch.object(
        KavitaClient,
        "_request",
        side_effect=[
            ([{"id": 8, "title": "Keep", "ignored": "value"}], pagination),
            ({"id": 8, "title": "Keep"}, {}),
            ([{"chapterId": 3}, {"chapterId": 3}], {}),
        ],
    ) as request:
        client = KavitaClient("http://kavita:5000", "test-key")
        assert client.reading_lists() == [{"id": 8, "title": "Keep"}]
        assert client.verify_keep_list(8) == {"id": 8, "title": "Keep", "protected_chapters": 1}
        assert request.call_args_list[0].args == (
            "ReadingList/lists?includePromoted=false&pageNumber=1&pageSize=100",
            {},
        )
        assert request.call_args_list[2].args == ("ReadingList/items?readingListId=8",)
