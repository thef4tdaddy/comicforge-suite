"""Optional client for Kavita library scans and reading data."""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MAX_RESPONSE_BYTES = 32 * 1024**2


class KavitaError(RuntimeError):
    """Credential-safe Kavita API error."""

    def __init__(
        self, message: str, *, http_status: int | None = None, retryable: bool = False
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retryable = retryable


class KavitaLibraryResolutionError(KavitaError):
    """Raised when a Kavita library cannot be unambiguously resolved for a root path."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message, retryable=False)
        self.reason = reason


def _normalize_posix_root(path: str | Path) -> str:
    text = str(path).strip().replace("\\", "/")
    if not text or not text.startswith("/") or ".." in Path(text).parts:
        raise ValueError("Kavita comics root must be absolute")
    normalized = text.rstrip("/")
    return normalized or "/"


def _normalize_issue_number(value: Any) -> tuple[float | None, str | None]:
    if isinstance(value, bool) or value is None:
        return None, None
    if isinstance(value, (int, float)):
        num = float(value)
        if num != num:  # NaN
            return None, None
        return num, str(int(num)) if num.is_integer() else str(num)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, None
        stripped = text.lstrip("#").strip()
        try:
            num = float(stripped)
            if num == num:
                return num, str(int(num)) if num.is_integer() else str(num)
        except ValueError:
            pass
        return None, stripped.casefold()
    return None, None


def _chapter_matches_issue(chapter: dict[str, Any], expected_issue: str) -> bool:
    exp_num, exp_text = _normalize_issue_number(expected_issue)
    if exp_text is None:
        return False
    for key in ("number", "range"):
        ch_num, ch_text = _normalize_issue_number(chapter.get(key))
        if exp_num is not None and ch_num is not None and ch_num == exp_num:
            return True
        if ch_text is not None and ch_text == exp_text:
            return True
    min_num, _ = _normalize_issue_number(chapter.get("minNumber"))
    max_num, _ = _normalize_issue_number(chapter.get("maxNumber"))
    if exp_num is not None and min_num is not None:
        if max_num is not None and min_num <= exp_num <= max_num:
            return True
        if max_num is None and min_num == exp_num:
            return True
    return False


@dataclass(frozen=True)
class ScanRequest:
    """A Kavita scan was accepted; acceptance does not indicate completion."""

    http_status: int
    state: str = "queued"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _secret(name: str) -> str:
    filename = os.environ.get(f"{name}_FILE", "").strip()
    value = (
        Path(filename).read_text(encoding="utf-8").strip()
        if filename
        else os.environ.get(name, "").strip()
    )
    if not value:
        raise ValueError(f"Missing {name}")
    return value


def _safe_identity_value(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        text = str(value) if value > 0 else ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text or len(text) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in text):
        return None
    return text


class KavitaClient:
    """Kavita API operations; reading-progress writes require explicit authorization."""

    def __init__(self, url: str, api_key: str, *, timeout: float = 60) -> None:
        try:
            parsed = urllib.parse.urlsplit(url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or any(character.isspace() for character in url)
            ):
                raise ValueError
            parsed.port
        except ValueError:
            raise ValueError("Invalid Kavita URL") from None
        if not api_key.strip() or any(
            ord(character) < 32 or ord(character) == 127 for character in api_key
        ):
            raise ValueError("Missing KAVITA_API_KEY")
        self.url = url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout

    @classmethod
    def from_environment(cls) -> KavitaClient:
        return cls(os.environ.get("KAVITA_URL", "").strip(), _secret("KAVITA_API_KEY"))

    def _send(
        self,
        route: str,
        body: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        authenticate_header: bool = True,
    ) -> tuple[bytes, Any, int]:
        headers = {"Content-Type": "application/json"}
        if authenticate_header:
            headers["x-api-key"] = self.api_key
        request = urllib.request.Request(
            f"{self.url}/api/{route}",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers=headers,
            method=method or ("POST" if body is not None else "GET"),
        )
        try:
            with urllib.request.build_opener(_NoRedirect()).open(
                request, timeout=self.timeout
            ) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise KavitaError("Kavita response exceeds size limit")
                return raw, response.headers, response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            raise KavitaError(
                f"Kavita API HTTP {status}",
                http_status=status,
                retryable=status in (408, 429) or status >= 500,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise KavitaError("Kavita API unavailable", retryable=True) from None

    def _request(
        self,
        route: str,
        body: dict[str, Any] | None = None,
        *,
        method: str | None = None,
    ) -> tuple[Any, Any]:
        raw, headers, _ = self._send(route, body, method=method)
        if not raw:
            return None, headers
        try:
            return json.loads(raw), headers
        except (ValueError, UnicodeError):
            raise KavitaError("Kavita API returned invalid JSON") from None

    def libraries(self) -> Any:
        data, _ = self._request("Library/libraries")
        return data

    def check_connection(self) -> dict[str, str | int]:
        data = self.libraries()
        if not isinstance(data, list) or any(
            not isinstance(item, dict) or "id" not in item for item in data
        ):
            return {"status": "invalid_response"}
        return {"status": "connected", "accessible_libraries": len(data)}

    def detect_identity(self) -> dict[str, Any]:
        """Query read-only user/server endpoints to detect identity; never fabricate."""
        for route in ("Users/myself", "Account"):
            try:
                data, _ = self._request(route)
            except KavitaError:
                continue
            if not isinstance(data, dict):
                continue
            username = _safe_identity_value(
                data.get("username") if data.get("username") is not None else data.get("userName")
            )
            user_id = _safe_identity_value(
                data.get("id") if data.get("id") is not None else data.get("userId")
            )
            if username and user_id:
                combined = f"{username} (id:{user_id})"
                detected = combined if len(combined) <= 256 else username
                return {
                    "detected_identity": detected,
                    "source": route,
                    "username": username,
                    "user_id": user_id,
                }
            if username:
                return {
                    "detected_identity": username,
                    "source": route,
                    "username": username,
                    "user_id": None,
                }
            if user_id:
                return {
                    "detected_identity": f"user:{user_id}",
                    "source": route,
                    "username": None,
                    "user_id": user_id,
                }

        try:
            server_info, _ = self._request("Server/server-info")
        except KavitaError:
            server_info = None
        if isinstance(server_info, dict):
            install_id = _safe_identity_value(
                server_info.get("installId")
                if server_info.get("installId") is not None
                else server_info.get("serverId")
            )
            if install_id:
                combined = f"server:{install_id}"
                detected = combined if len(combined) <= 256 else install_id
                return {
                    "detected_identity": detected,
                    "source": "Server/server-info",
                    "username": None,
                    "user_id": None,
                }

        return {
            "detected_identity": None,
            "source": None,
            "username": None,
            "user_id": None,
        }

    def request_folder_scan(
        self,
        folder: str | Path,
        comics_root: str | Path,
        kavita_comics_root: str | Path,
    ) -> ScanRequest:
        root = Path(comics_root).resolve()
        source = Path(folder).resolve()
        try:
            relative = source.relative_to(root)
        except ValueError:
            raise ValueError("Folder must be inside the comics root") from None
        if not relative.parts:
            raise ValueError("Refusing library-root folder request")

        target_root = Path(kavita_comics_root)
        if not target_root.is_absolute() or ".." in target_root.parts:
            raise ValueError("Kavita comics root must be absolute")
        target = target_root.joinpath(*relative.parts)
        body = {
            "apiKey": self.api_key,
            "folderPath": str(target),
            "abortOnNoSeriesMatch": False,
        }
        _, _, status = self._send("Library/scan-folder", body, authenticate_header=False)
        if status not in (200, 202, 204):
            raise KavitaError(
                f"Kavita scan request was not accepted (HTTP {status})",
                http_status=status,
                retryable=status in (408, 429) or status >= 500,
            )
        return ScanRequest(http_status=status)

    def resolve_library_id(self, kavita_comics_root: str | Path) -> int:
        """Resolve a single unambiguous Kavita library ID matching kavita_comics_root."""
        target = _normalize_posix_root(kavita_comics_root)
        data = self.libraries()
        if not isinstance(data, list):
            raise KavitaError("Invalid Kavita libraries response")
        matches: list[int] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            lib_id = item.get("id")
            if type(lib_id) is not int or lib_id <= 0:
                continue
            folders = item.get("folders")
            if not isinstance(folders, list):
                continue
            for folder in folders:
                if not isinstance(folder, str):
                    continue
                try:
                    normalized = _normalize_posix_root(folder)
                except ValueError:
                    continue
                if normalized == target:
                    matches.append(lib_id)
                    break
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise KavitaLibraryResolutionError(
                "kavita_library_ambiguous",
                "Multiple Kavita libraries match the configured comics root",
            )
        raise KavitaLibraryResolutionError(
            "kavita_library_not_found",
            "No Kavita library matches the configured comics root",
        )

    def request_library_scan(self, library_id: int, *, force: bool = False) -> ScanRequest:
        """Request a scan of one unambiguously resolved Kavita library."""
        if type(library_id) is not int or library_id <= 0:
            raise ValueError("Kavita library ID must be a positive integer")
        force_param = "true" if force else "false"
        _, _, status = self._send(
            f"Library/scan?libraryId={library_id}&force={force_param}",
            method="POST",
            authenticate_header=True,
        )
        if status not in (200, 202, 204):
            raise KavitaError(
                f"Kavita library scan request was not accepted (HTTP {status})",
                http_status=status,
                retryable=status in (408, 429) or status >= 500,
            )
        return ScanRequest(http_status=status)

    def has_series_issue(
        self,
        expected_series: str,
        expected_issue: str | None = None,
        *,
        library_id: int | None = None,
    ) -> bool:
        """Check read-only Kavita series/volumes API for the expected tagged series and issue."""
        target_series = expected_series.strip().casefold()
        if not target_series:
            raise ValueError("Expected series name is required")
        matched_ids: list[int] = []
        for series in self.paged("Series/all-v2", {"statements": []}):
            if not isinstance(series, dict):
                continue
            if library_id is not None:
                series_lib = series.get("libraryId")
                if series_lib is not None and series_lib != library_id:
                    continue
            name = series.get("name")
            if isinstance(name, str) and name.strip().casefold() == target_series:
                series_id = series.get("id")
                if type(series_id) is int and series_id > 0:
                    matched_ids.append(series_id)
        if not matched_ids:
            return False
        if expected_issue is None or not str(expected_issue).strip():
            return True
        for series_id in matched_ids:
            volumes, _ = self._request(f"Series/volumes?seriesId={series_id}")
            if not isinstance(volumes, list):
                raise KavitaError("Invalid volumes")
            for volume in volumes:
                if not isinstance(volume, dict):
                    continue
                chapters = volume.get("chapters")
                if not isinstance(chapters, list):
                    continue
                for chapter in chapters:
                    if isinstance(chapter, dict) and _chapter_matches_issue(
                        chapter, str(expected_issue)
                    ):
                        return True
        return False

    def paged(
        self, route: str, body: dict[str, Any] | None = None, *, max_pages: int = 10000
    ) -> list[Any]:
        results: list[Any] = []
        seen: set[str] = set()
        for page in range(1, max_pages + 1):
            separator = "&" if "?" in route else "?"
            batch, headers = self._request(
                f"{route}{separator}pageNumber={page}&pageSize=100", body
            )
            if not isinstance(batch, list):
                raise KavitaError("Invalid paginated response")
            if not batch:
                return results
            signature = hashlib.sha256(
                json.dumps(batch, sort_keys=True).encode("utf-8")
            ).hexdigest()
            if signature in seen:
                raise KavitaError("Repeated pagination; operation blocked")
            seen.add(signature)
            results.extend(batch)
            pagination = headers.get("Pagination")
            if pagination:
                try:
                    total_pages = int(json.loads(pagination)["totalPages"])
                except (KeyError, TypeError, ValueError, UnicodeError):
                    raise KavitaError("Invalid pagination metadata") from None
                if not 1 <= total_pages <= 10000 or page > total_pages:
                    raise KavitaError("Invalid pagination metadata")
                if page == total_pages:
                    return results
        raise KavitaError("Pagination limit reached; operation blocked")

    def reading_lists(self) -> list[dict[str, Any]]:
        result = []
        for item in self.paged("ReadingList/lists?includePromoted=false", {}, max_pages=5):
            if (
                not isinstance(item, dict)
                or type(item.get("id")) is not int
                or item["id"] <= 0
                or not isinstance(item.get("title"), str)
            ):
                raise KavitaError("Invalid reading list")
            result.append({"id": item["id"], "title": item["title"][:200]})
        return result

    def verify_keep_list(self, list_id: int) -> dict[str, Any]:
        info, chapter_ids = self._keep_list(list_id)
        title = info.get("title")
        if not isinstance(title, str) or not title.strip():
            raise KavitaError("Invalid Keep list title")
        return {"id": list_id, "title": title[:200], "protected_chapters": len(chapter_ids)}

    def keep(self, list_id: int) -> set[int]:
        return self._keep_list(list_id)[1]

    def _keep_list(self, list_id: int) -> tuple[dict[str, Any], set[int]]:
        if isinstance(list_id, bool):
            raise ValueError("Keep list ID must be a positive integer")
        validated_id = int(list_id)
        if validated_id < 1:
            raise ValueError("Keep list ID must be a positive integer")
        query = urllib.parse.urlencode({"readingListId": validated_id})
        info, _ = self._request(f"ReadingList?{query}")
        if not isinstance(info, dict) or info.get("id") != validated_id:
            raise KavitaError("Keep list unavailable")
        items, _ = self._request(f"ReadingList/items?{query}")
        if not isinstance(items, list):
            raise KavitaError("Invalid Keep list")
        try:
            return info, {int(item["chapterId"]) for item in items}
        except (KeyError, TypeError, ValueError):
            raise KavitaError("Invalid Keep list") from None

    def reading_list_items(self, list_id: int) -> dict[str, Any]:
        """Fetch one Kavita reading list and its ordered items read-only."""
        if isinstance(list_id, bool) or type(list_id) is not int or list_id <= 0:
            raise ValueError("Kavita reading list ID must be a positive integer")
        validated_id = int(list_id)
        query = urllib.parse.urlencode({"readingListId": validated_id})
        info, _ = self._request(f"ReadingList?{query}")
        if not isinstance(info, dict) or info.get("id") != validated_id:
            raise KavitaError("Reading list unavailable")
        items, _ = self._request(f"ReadingList/items?{query}")
        if not isinstance(items, list):
            raise KavitaError("Invalid reading list items")
        title = info.get("title")
        return {
            "id": validated_id,
            "title": str(title).strip()
            if isinstance(title, str) and title.strip()
            else f"Reading list {validated_id}",
            "items": [item for item in items if isinstance(item, dict)],
        }

    def chapter(self, chapter_id: int) -> dict[str, Any]:
        chapter, _ = self._request(f"Series/chapter?chapterId={chapter_id}")
        if not isinstance(chapter, dict) or chapter.get("id") != chapter_id:
            raise KavitaError("Invalid chapter")
        return chapter

    def inventory(self) -> list[dict[str, Any]]:
        books = []
        for series in self.paged("Series/all-v2", {"statements": []}):
            try:
                series_id = int(series["id"])
            except (KeyError, TypeError, ValueError):
                raise KavitaError("Invalid series inventory") from None
            volumes, _ = self._request(f"Series/volumes?seriesId={series_id}")
            if not isinstance(volumes, list):
                raise KavitaError("Invalid volumes")
            for volume in volumes:
                if not isinstance(volume, dict):
                    raise KavitaError("Invalid volume")
                chapters = volume.get("chapters")
                if not isinstance(chapters, list):
                    raise KavitaError("Invalid volume chapters")
                for stub in chapters:
                    try:
                        chapter = self.chapter(int(stub["id"]))
                    except (KeyError, TypeError, ValueError):
                        raise KavitaError("Invalid chapter inventory") from None
                    books.append({"series": series, "chapter": chapter})
        return books

    def history(self, series_id: int) -> list[Any]:
        return self.paged(f"Stats/reading-history/series/{series_id}?tzId=Etc%2FUTC")

    def mark_chapter_read(
        self, series_id: int, chapter_id: int, *, authorized: bool = False
    ) -> None:
        if authorized is not True:
            raise PermissionError("Reading-progress writes require explicit authorization")
        self._request(
            "Reader/mark-chapter-read",
            {
                "seriesId": series_id,
                "chapterId": chapter_id,
                "generateReadingSession": False,
            },
        )

    def restore(self, series_id: int, chapter_id: int, *, authorized: bool = False) -> None:
        self.mark_chapter_read(series_id, chapter_id, authorized=authorized)


def check_kavita() -> dict[str, str | int]:
    """Perform a read-only authentication and library-shape check."""
    try:
        return KavitaClient.from_environment().check_connection()
    except KavitaError as exc:
        if exc.http_status == 401:
            status = "authentication_failed"
        elif exc.http_status == 403:
            status = "access_denied"
        elif exc.http_status is not None:
            return {"status": "http_error", "http_status": exc.http_status}
        else:
            status = "connection_failed"
        return {"status": status}
    except (KeyError, ValueError):
        return {"status": "configuration_error"}
    except OSError:
        return {"status": "connection_failed"}


def request_scan(folder: str | Path) -> ScanRequest:
    """Request a mapped folder scan; a queued response is not a completion signal."""
    client = KavitaClient.from_environment()
    return client.request_folder_scan(
        folder,
        os.environ.get("COMICS_ROOT", "/comics"),
        os.environ.get("KAVITA_COMICS_ROOT", ""),
    )
