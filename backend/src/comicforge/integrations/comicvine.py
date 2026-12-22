"""Read-only Comic Vine cover lookup for a confirmed volume ID."""

import json
import urllib.request
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit

from comicforge.core.notifications.discord import NoRedirect

_MAX_RESPONSE_BYTES = 64 * 1024
_IMAGE_HOSTS = frozenset(
    {
        "comicvine.gamespot.com",
        "comicvine1.cbsistatic.com",
        "comicvine2.cbsistatic.com",
    }
)


def volume_cover_url(api_key: str, volume_id: int) -> str | None:
    """Return a public cover URL, or None when artwork is unavailable."""
    if not api_key or type(volume_id) is not int or volume_id <= 0:
        return None
    query = urlencode({"api_key": api_key, "format": "json", "field_list": "id,image"})
    request = urllib.request.Request(
        f"https://comicvine.gamespot.com/api/volume/4050-{volume_id}/?{query}",
        headers={"Accept": "application/json", "User-Agent": "ComicForge"},
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=2) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            return None
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("status_code") != 1:
            return None
        result = payload.get("results")
        if not isinstance(result, dict) or result.get("id") != volume_id:
            return None
        image = result.get("image")
        if not isinstance(image, dict):
            return None
        for key in ("small_url", "thumb_url", "medium_url"):
            value = image.get(key)
            if not isinstance(value, str) or len(value) > 512:
                continue
            parsed = urlsplit(value)
            if (
                parsed.scheme == "https"
                and parsed.netloc in _IMAGE_HOSTS
                and parsed.path.startswith("/a/uploads/")
                and not parsed.query
                and not parsed.fragment
            ):
                return value
    except HTTPError as exc:
        exc.close()
    except (OSError, ValueError, HTTPException):
        return None
    return None
