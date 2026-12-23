"""Read-only Comic Vine cover lookup for a confirmed volume ID."""

import json
import time
import urllib.request
from collections import OrderedDict
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from threading import Lock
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


_CACHE_SIZE = 256
_CACHE_TTL = 24 * 60 * 60
_REQUEST_INTERVAL = 30
_RATE_LIMIT_COOLDOWN = 15 * 60


class _RateLimited(Exception):
    def __init__(self, delay: float) -> None:
        self.delay = delay


def _retry_delay(header: str | None) -> float:
    if not header:
        return _RATE_LIMIT_COOLDOWN
    try:
        if header.isascii() and header.isdecimal():
            return max(_RATE_LIMIT_COOLDOWN, float(header))
        date = parsedate_to_datetime(header)
        return max(_RATE_LIMIT_COOLDOWN, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return _RATE_LIMIT_COOLDOWN


class _CoverCache:
    """Bound URL memory and share a request budget across notification cycles."""

    def __init__(self) -> None:
        self.entries: OrderedDict[int, tuple[float, str]] = OrderedDict()
        self.next_request = 0.0
        self.lock = Lock()

    def get(self, api_key: str, volume_id: int) -> str | None:
        if not api_key or type(volume_id) is not int or volume_id <= 0:
            return None
        if not self.lock.acquire(blocking=False):
            return None
        try:
            now = time.monotonic()
            item = self.entries.get(volume_id)
            if item is not None:
                expires_at, url = item
                if now < expires_at:
                    self.entries.move_to_end(volume_id)
                    return url
                del self.entries[volume_id]
            if now < self.next_request:
                return None
            self.next_request = now + _REQUEST_INTERVAL
            try:
                cover = _fetch_volume_cover(api_key, volume_id)
            except _RateLimited as exc:
                self.next_request = time.monotonic() + exc.delay
                return None
            if cover:
                self.entries[volume_id] = (time.monotonic() + _CACHE_TTL, cover)
                if len(self.entries) > _CACHE_SIZE:
                    self.entries.popitem(last=False)
            return cover
        finally:
            self.lock.release()


_cover_cache = _CoverCache()


def volume_cover_url(api_key: str, volume_id: int) -> str | None:
    """Return cached public artwork or make at most one rate-gated lookup."""
    return _cover_cache.get(api_key, volume_id)


def _fetch_volume_cover(api_key: str, volume_id: int) -> str | None:
    """Return a public cover URL, or None when artwork is unavailable."""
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
        if isinstance(payload, dict) and payload.get("status_code") == 107:
            raise _RateLimited(_RATE_LIMIT_COOLDOWN)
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
        with exc:
            if exc.code == 429:
                raise _RateLimited(_retry_delay(exc.headers.get("Retry-After"))) from None
    except (OSError, ValueError, HTTPException):
        return None
    return None
