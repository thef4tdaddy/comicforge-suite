import hmac
import json
from collections.abc import Callable, Mapping
from typing import Any

from comicforge.integrations.kapowarr.client import read_secret

_MAX_BODY_SIZE = 16_384
_REDACTED_PATH = "/hooks/[redacted]"


class ImportWebhook:
    """ASGI adapter for Kapowarr's authenticated download-completed callback."""

    def __init__(self, token: str, on_download_completed: Callable[[], None]) -> None:
        if len(token) < 24:
            raise ValueError("Webhook token must contain at least 24 characters")
        self._token = token
        self._on_download_completed = on_download_completed

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
            return
        if scope["type"] != "http":
            return
        request_path = scope.get("path", "")
        scope["path"] = _REDACTED_PATH
        scope["raw_path"] = _REDACTED_PATH.encode()
        scope["query_string"] = b""

        status = 202
        if scope["method"] != "POST":
            status = 405
        elif not hmac.compare_digest(
            request_path.encode("utf-8"), ("/hooks/" + self._token).encode("utf-8")
        ):
            status = 403
        else:
            status, payload = await self._read_payload(scope, receive)
            if status == 202 and payload.get("event") == "download_completed":
                try:
                    self._on_download_completed()
                except Exception:
                    status = 503
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-length", b"0")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    async def _read_payload(self, scope: dict[str, Any], receive: Any) -> tuple[int, dict]:
        headers = dict(scope.get("headers", []))
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            return 400, {}
        if not 0 < length <= _MAX_BODY_SIZE:
            return 400, {}

        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return 400, {}
            body.extend(message.get("body", b""))
            if len(body) > _MAX_BODY_SIZE:
                return 400, {}
            more_body = message.get("more_body", False)
        if len(body) != length:
            return 400, {}
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            return 400, {}
        if not isinstance(payload, dict):
            return 400, {}
        return 202, payload


def create_import_webhook(
    token: str | None, on_download_completed: Callable[[], None]
) -> ImportWebhook | None:
    """Create the webhook only when a token is configured."""
    if not token:
        return None
    return ImportWebhook(token, on_download_completed)


def create_import_webhook_from_environment(
    on_download_completed: Callable[[], None],
    environ: Mapping[str, str] | None = None,
) -> ImportWebhook | None:
    token = read_secret("WEBHOOK_TOKEN", required=False, environ=environ)
    return create_import_webhook(token, on_download_completed)
