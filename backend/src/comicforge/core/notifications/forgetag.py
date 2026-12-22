"""ForgeTag-compatible event formatting and state-transition adapter."""

import hashlib
import logging
import re
from pathlib import Path

from comicforge.core.notifications.discord import DiscordNotifier, Severity, embed

LOG = logging.getLogger(__name__)


def processing_embed(
    report: dict[str, object] | None, error: str | None, lines: list[str]
) -> dict[str, object]:
    if error:
        return embed(
            "❌ Processing paused",
            error,
            "error",
            [("Next step", "Open ComicForge Diagnostics for runtime details.", False)],
            module="ForgeTag",
        )

    assert report is not None
    files = report["files"]
    assert isinstance(files, list)
    changed = [row for row in files if row["status"] in ("written", "converted")]
    warning = any("attention" in line for line in lines)
    recovered = any("recovered" in line for line in lines)
    title = (
        "⚠️ Library needs attention"
        if warning
        else ("✅ Processing recovered" if recovered else "📚 Library updated")
    )
    fields: list[tuple[str, object, bool]] = []
    if changed:
        fields.extend(
            [
                ("Metadata updated", sum(row["status"] == "written" for row in changed), True),
                ("CBR → CBZ", sum(row["status"] == "converted" for row in changed), True),
            ]
        )
        books = "\n".join(
            "• " + Path(row["file"]).stem.replace("`", "").replace("\n", " ")[:110]
            for row in changed[:4]
        )
        if len(changed) > 4:
            books += f"\n… and {len(changed) - 4} more"
        fields.append(("Books processed", books, False))
    scan = report.get("scan_request", "not_requested")
    scan_label = {
        "accepted": "Scan queued • import completion not confirmed",
        "pending_retry": "Scan needs retry",
        "not_requested": "No scan requested",
    }.get(scan, scan)
    fields.append(("Library scan", scan_label, False))
    details = "\n".join(
        line
        for line in lines
        if not line.startswith(("ComicForge:", "written:", "converted:", "…", "Library scan"))
    )
    preview = report.get("mode") == "preview"
    if preview:
        title = "🧪 Preview • " + title
        details = "No comic files changed.\n" + details
    card = embed(
        title,
        details,
        "preview" if preview else ("warning" if warning else "success"),
        fields,
        module="ForgeTag",
    )
    cover = report.get("series_cover_url")
    if not preview and len(changed) == 1 and isinstance(cover, str):
        card["thumbnail"] = {"url": cover}
    return card


def retention_embed(event: dict[str, object], remaining: int | None = None) -> dict[str, object]:
    status = str(event["status"])
    preview = event.get("mode") == "preview"
    book = Path(str(event["file"])).name.replace("`", "").replace("\n", " ")[:300]
    if status in ("countdown_started", "three_days"):
        due = int(event["due"])
        title = (
            "⏳ Cleanup countdown started"
            if status == "countdown_started"
            else "⚠️ Cleanup reminder"
        )
        kind: Severity = "info" if status == "countdown_started" else "warning"
        fields: list[tuple[str, object, bool]] = [
            ("Time remaining", f"{remaining} days", True),
            (
                "Eligible on" if preview else "Scheduled deletion",
                f"<t:{due}:f>\n<t:{due}:R>",
                True,
            ),
            ("Keep this book", "Add it to your **Keep** reading list to cancel cleanup.", False),
        ]
        if preview:
            title = "🧪 Preview • " + title
            fields.append(("Preview only", "Deletion is disabled.", False))
        return embed(title, book, "preview" if preview else kind, fields)
    if status.startswith("deleted"):
        return embed(
            "🗑️ Book deleted",
            book,
            "deleted",
            [("History", "Saved to historical-log.json before deletion.", False)],
        )
    return embed(
        "✅ Reading progress restored",
        book,
        "success",
        [
            ("Completion", "Marked read after an exact reimport match.", False),
            ("Original sessions", "Preserved in the JSON history log.", False),
        ],
    )


class ForgeTagNotificationAdapter:
    """Keep the existing report/recovery notices on the shared Discord transport."""

    def __init__(
        self,
        directory: str | Path,
        webhook_url: str | None = None,
        *,
        notifier: DiscordNotifier | None = None,
    ) -> None:
        self.notifier = notifier or DiscordNotifier(directory, webhook_url)

    @property
    def state(self) -> dict[str, object]:
        return self.notifier.state

    def update(self, report: dict[str, object] | None = None, error: str | None = None) -> None:
        try:
            with self.notifier._state_transaction():
                self._update(report, error)
        except Exception as exc:
            if hasattr(exc, "close"):
                exc.close()
            LOG.warning(
                "Discord notification failed (%s); processing continues", type(exc).__name__
            )

    def _update(self, report: dict[str, object] | None, error: str | None) -> None:
        state = dict(self.notifier.state)
        lines: list[str] = []
        if error:
            # Only recognized safe diagnostics are sent verbatim. Raw exception
            # strings can contain credentials, URLs or private file paths.
            if re.fullmatch(r"HTTP [1-5][0-9]{2}", error):
                diagnostic = error
                error_key = error
            else:
                diagnostic = "Processing failed; consult local service logs."
                error_key = "sha256:" + hashlib.sha256(error.encode()).hexdigest()
            if state.get("error") in (error, error_key):
                return
            lines = ["ComicForge: processing failed", diagnostic, "Automatic retry is scheduled."]
            state["error"] = error_key
            error = diagnostic
        else:
            if state.pop("error", None):
                lines.append("ComicForge: processing recovered")
            assert report is not None
            rows = report["files"]
            assert isinstance(rows, list)
            changed = [row for row in rows if row["status"] in ("written", "converted")]
            attention = sorted(
                hashlib.sha256((row["file"] + row["status"]).encode()).hexdigest()
                for row in rows
                if row["status"] in ("review", "unmapped")
            )
            previous_attention = state.get("attention", [])
            new_attention = len(set(attention) - set(previous_attention))
            state["attention"] = attention
            if changed:
                lines.append(f"ComicForge: changes completed ({report['mode']})")
                for row in changed[:8]:
                    lines.append(row["status"] + ": " + Path(row["file"]).name[:140])
                if len(changed) > 8:
                    lines.append("… and " + str(len(changed) - 8) + " more files")
            if new_attention:
                lines.append(
                    f"{new_attention} new items need attention; open Diagnostics for review."
                )
            connection = report.get("kavita_connection", {}).get("status", "unknown")
            scan = report.get("scan_request", "not_requested")
            problem = (
                connection
                if connection != "connected"
                else ("scan_retry" if scan == "pending_retry" else "")
            )
            if problem and problem != state.get("kavita_problem"):
                lines.append("Library needs attention: " + problem)
            elif not problem and state.get("kavita_problem"):
                lines.append("Library connection/scan retry recovered.")
            state["kavita_problem"] = problem
            if scan == "accepted":
                lines.append("Library scan request accepted; import completion is not confirmed.")
            elif changed:
                lines.append("Library scan: " + scan)
        if lines and not self.notifier.send(
            "\n".join(lines), card=processing_embed(report, error, lines)
        ):
            return
        self.notifier._save_state(state)
