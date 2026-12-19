"""Optional Discord notifications with durable, best-effort delivery."""

import hashlib
import json
import logging
import os
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit

LOG = logging.getLogger(__name__)

Severity = Literal["info", "success", "warning", "error", "preview", "deleted"]
COLORS: dict[Severity, int] = {
    "info": 0x5865F2,
    "success": 0x2ECC71,
    "warning": 0xF1C40F,
    "error": 0xE74C3C,
    "preview": 0x9B59B6,
    "deleted": 0x95A5A6,
}


@dataclass(frozen=True)
class NotificationEvent:
    module: str
    title: str
    description: str = ""
    severity: Severity = "info"
    dedupe_key: str | None = None
    fields: tuple[tuple[str, str, bool], ...] = ()


class NotificationSink(Protocol):
    def notify(self, event: NotificationEvent) -> bool: ...


def embed(
    title: str,
    description: str = "",
    kind: Severity = "info",
    fields: tuple[tuple[str, object, bool], ...] | list[tuple[str, object, bool]] = (),
    *,
    module: str | None = None,
) -> dict[str, object]:
    card: dict[str, object] = {
        "title": title[:200],
        "description": description[:2500],
        "color": COLORS[kind],
        "fields": [
            {"name": str(name)[:100], "value": str(value)[:600] or "—", "inline": inline}
            for name, value, inline in list(fields)[:4]
        ],
        "footer": {"text": f"ComicForge • {module}"[:2048] if module else "ComicForge"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return card


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


class DiscordNotifier:
    """Best-effort Discord transport retaining the legacy state-file format."""

    def __init__(self, directory: str | Path, webhook_url: str | None = None) -> None:
        self.path = Path(directory) / "discord-state.json"
        self._webhook_url = webhook_url
        try:
            self.state = json.loads(self.path.read_text()) if self.path.exists() else {}
            if not isinstance(self.state, dict):
                raise ValueError("Invalid notification state")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            self.state = {}
            LOG.warning(
                "Discord notification state unavailable (%s); deduplication may reset",
                type(exc).__name__,
            )

    def _configured_webhook(self) -> str | None:
        if self._webhook_url is not None:
            return self._webhook_url.strip() or None
        filename = os.environ.get("DISCORD_WEBHOOK_URL_FILE", "").strip()
        if filename:
            return Path(filename).read_text().strip() or None
        return os.environ.get("DISCORD_WEBHOOK_URL", "").strip() or None

    def send(self, content: str, *, card: dict[str, object] | None = None) -> bool:
        url = self._configured_webhook()
        if not url:
            return False
        parsed_url = urlsplit(url)
        if parsed_url.scheme != "https" or not parsed_url.hostname or parsed_url.username:
            raise ValueError("Invalid Discord webhook URL")
        if parsed_url.password:
            raise ValueError("Invalid Discord webhook URL")
        payload = {
            "embeds": [card or embed("📚 ComicForge", content)],
            "allowed_mentions": {"parse": []},
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "comicforge"},
            method="POST",
        )
        with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
            if response.status not in (200, 204):
                raise ValueError("Unexpected Discord status")
        return True

    def _save(self, state: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        with temp.open("w") as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(self.path)

    def save_state(self, state: dict[str, object]) -> None:
        self._save(state)
        self.state = state

    def notify(self, event: NotificationEvent) -> bool:
        """Deliver and deduplicate a module-neutral event without blocking its caller."""
        try:
            return self._notify(event)
        except Exception as exc:
            if hasattr(exc, "close"):
                exc.close()
            LOG.warning(
                "Discord notification failed (%s); processing continues", type(exc).__name__
            )
            return False

    def _notify(self, event: NotificationEvent) -> bool:
        card = embed(
            event.title,
            event.description,
            event.severity,
            list(event.fields),
            module=event.module,
        )
        state = dict(self.state)
        if event.dedupe_key:
            dedupe = dict(state.get("events", {}))
            fingerprint = hashlib.sha256(
                json.dumps(asdict(event), sort_keys=True).encode()
            ).hexdigest()
            if dedupe.get(event.dedupe_key) == fingerprint:
                return False
        if not self.send(event.description, card=card):
            return False
        if event.dedupe_key:
            dedupe[event.dedupe_key] = fingerprint
            while len(dedupe) > 1000:
                del dedupe[next(iter(dedupe))]
            state["events"] = dedupe
            self.save_state(state)
        return True
