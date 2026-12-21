import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_DEFAULT_URL = "http://kapowarr:5656"
_MAX_RESPONSE_BYTES = 32 * 1024**2
_ALLOWED_ROUTES = re.compile(r"volumes(?:/[0-9]+)?|system/(?:tasks|about)|(?:issues|files)/[0-9]+")


class KapowarrAPIError(RuntimeError):
    """Contains only allowlisted diagnostic information, never server text."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def read_secret(
    name: str, *, required: bool = True, environ: Mapping[str, str] | None = None
) -> str:
    environment = os.environ if environ is None else environ
    filename = environment.get(name + "_FILE", "").strip()
    value = Path(filename).read_text().strip() if filename else environment.get(name, "").strip()
    if required and not value:
        raise ValueError("Missing " + name)
    return value


def _invalid_mapping(endpoint: str) -> KapowarrAPIError:
    return KapowarrAPIError(f"Kapowarr GET /api/{endpoint}: invalid volume/issue mapping")


def _positive_id(value: Any) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        number = int(value)
        if number > 0:
            return number
    raise ValueError("Invalid Kapowarr identifier")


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


def _response_id(result: Any, endpoint: str, expected: int | None = None) -> int:
    try:
        identifier = _positive_id(result["id"])
    except (KeyError, TypeError, ValueError):
        raise _invalid_mapping(endpoint) from None
    if expected is not None and identifier != expected:
        raise _invalid_mapping(endpoint)
    return identifier


def _normalize_file(file: Any, endpoint: str) -> dict[str, Any]:
    if (
        not isinstance(file, dict)
        or not isinstance(file.get("filepath"), str)
        or not file["filepath"]
    ):
        raise _invalid_mapping(endpoint)
    result = {"filepath": file["filepath"]}
    if "id" in file:
        result["id"] = _response_id(file, endpoint)
    return result


def _normalize_issue(issue: Any, endpoint: str) -> dict[str, Any]:
    if not isinstance(issue, dict) or not isinstance(issue.get("files"), list):
        raise _invalid_mapping(endpoint)
    if issue.get("issue_number") is None:
        raise _invalid_mapping(endpoint)
    result: dict[str, Any] = {
        "issue_number": issue["issue_number"],
        "files": [_normalize_file(file, endpoint) for file in issue["files"]],
    }
    if "id" in issue:
        result["id"] = _response_id(issue, endpoint)
    if issue.get("comicvine_id") is not None:
        try:
            result["comicvine_id"] = _positive_id(issue["comicvine_id"])
        except ValueError:
            raise _invalid_mapping(endpoint) from None
    if isinstance(issue.get("monitored"), bool):
        result["monitored"] = issue["monitored"]
    return result


class KapowarrClient:
    """Optional mapping and refresh client for Kapowarr's API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        opener: Any | None = None,
        timeout: float = 60,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("KAPOWARR_URL must be an HTTP(S) URL without credentials or query")
        try:
            parsed.port
        except ValueError:
            raise ValueError("KAPOWARR_URL has an invalid port") from None
        if not api_key.strip():
            raise ValueError("Missing KAPOWARR_API_KEY")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key.strip()
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._timeout = timeout

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "KapowarrClient | None":
        environment = os.environ if environ is None else environ
        api_key = read_secret("KAPOWARR_API_KEY", required=False, environ=environment)
        if not api_key:
            return None
        return cls(
            environment.get("KAPOWARR_URL", _DEFAULT_URL).strip(),
            api_key,
        )

    def _request(self, route: str, payload: Any = None, method: str | None = None) -> Any:
        if not _ALLOWED_ROUTES.fullmatch(route):
            raise ValueError("Unsupported Kapowarr API route")
        url = f"{self._base_url}/api/{route}?" + urllib.parse.urlencode({"api_key": self._api_key})
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        method = method or ("POST" if payload is not None else "GET")
        context = f"Kapowarr {method} /api/{route}"
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise KapowarrAPIError(f"{context}: response exceeds size limit")
                body = json.loads(raw)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            hint = {
                401: "check KAPOWARR_API_KEY",
                403: "access denied; check API permissions",
                404: "endpoint not found; check KAPOWARR_URL and server version",
                429: "rate limited; retry scheduled",
            }.get(code)
            if hint is None:
                hint = (
                    "redirect refused; check KAPOWARR_URL"
                    if 300 <= code < 400
                    else "server error; check Kapowarr logs"
                    if code >= 500
                    else "request rejected"
                )
            raise KapowarrAPIError(f"{context}: HTTP {code}; {hint}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise KapowarrAPIError(
                f"{context}: connection failed or timed out; check server/network"
            ) from None
        except (ValueError, UnicodeError):
            raise KapowarrAPIError(f"{context}: invalid JSON response") from None
        if not isinstance(body, dict) or "result" not in body or body.get("error"):
            raise KapowarrAPIError(f"{context}: invalid response or API error; check Kapowarr logs")
        return body["result"]

    def list_volumes(self) -> list[dict[str, Any]]:
        result = self._request("volumes")
        if not isinstance(result, list) or any(
            not isinstance(volume, dict) or "id" not in volume for volume in result
        ):
            raise _invalid_mapping("volumes")
        ids = [_response_id(volume, "volumes") for volume in result]
        if len(set(ids)) != len(ids):
            raise _invalid_mapping("volumes")
        return [{"id": identifier} for identifier in ids]

    def detect_identity(self) -> dict[str, Any]:
        """Query read-only system/about metadata; never fabricate an instance ID."""
        result = self._request("system/about")
        if not isinstance(result, dict):
            return {"detected_identity": None, "version": None, "database_version": None}
        detected_identity: str | None = None
        for key in ("instance_id", "server_id", "instance_uuid", "uuid", "machine_id", "id"):
            candidate = _safe_identity_value(result.get(key))
            if candidate is not None:
                detected_identity = candidate
                break
        return {
            "detected_identity": detected_identity,
            "version": _safe_identity_value(result.get("version")),
            "database_version": _safe_identity_value(result.get("database_version")),
        }

    def get_volume(self, volume_id: int) -> dict[str, Any]:
        volume_id = _positive_id(volume_id)
        endpoint = f"volumes/{volume_id}"
        result = self._request(endpoint)
        if (
            not isinstance(result, dict)
            or "id" not in result
            or not isinstance(result.get("issues"), list)
        ):
            raise _invalid_mapping(endpoint)
        return {
            "id": _response_id(result, endpoint, volume_id),
            "title": result.get("title"),
            "year": result.get("year"),
            "comicvine_id": result.get("comicvine_id"),
            "issues": [_normalize_issue(issue, endpoint) for issue in result["issues"]],
        }

    def get_issue(self, issue_id: int) -> dict[str, Any]:
        issue_id = _positive_id(issue_id)
        endpoint = f"issues/{issue_id}"
        result = self._request(endpoint)
        _response_id(result, endpoint, issue_id)
        return _normalize_issue(result, endpoint)

    def get_file(self, file_id: int) -> dict[str, Any]:
        file_id = _positive_id(file_id)
        endpoint = f"files/{file_id}"
        result = self._request(endpoint)
        _response_id(result, endpoint, file_id)
        return _normalize_file(result, endpoint)

    def refresh_and_scan(self, volume_id: int) -> Any:
        """Request a Kapowarr refresh; failures propagate for the caller to retry."""
        return self._request(
            "system/tasks",
            {"cmd": "refresh_and_scan", "volume_id": _positive_id(volume_id)},
            method="POST",
        )

    def unmonitor_issue(self, issue_id: int, *, authorized: bool = False) -> Any:
        """Unmonitor a single issue via Kapowarr API; requires explicit authorization."""
        if authorized is not True:
            raise PermissionError("Unmonitoring an issue requires explicit authorization")
        return self._request(
            f"issues/{_positive_id(issue_id)}",
            {"monitored": False},
            method="PUT",
        )

    def delete_file(self, file_id: int, *, authorized: bool = False) -> Any:
        """Delete a single file via Kapowarr API; requires explicit authorization."""
        if authorized is not True:
            raise PermissionError("Deleting a file requires explicit authorization")
        return self._request(f"files/{_positive_id(file_id)}", method="DELETE")
