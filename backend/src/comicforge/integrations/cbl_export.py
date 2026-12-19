"""Read-only library queries and portable CBL / JSON export for ForgeSync (#13)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from comicforge.core.jobs import JobStore
from comicforge.core.settings import SettingsStore
from comicforge.integrations.kapowarr import KapowarrClient
from comicforge.integrations.kavita import KavitaClient

_CV_SUFFIX_RE = re.compile(r"\s*\[CV-(\d+)\]\s*$")
_MAX_EXPORT_ITEMS = 5000

MatchStatus = Literal["confirmed", "missing", "ambiguous"]


def strip_cv_suffix(title: str) -> tuple[str, int | None]:
    """Return display series title and any explicit [CV-ID] suffix without guessing."""
    match = _CV_SUFFIX_RE.search(title)
    if not match:
        return title.strip(), None
    return title[: match.start()].strip(), int(match.group(1))


@dataclass(frozen=True)
class ConfirmedSelectionItem:
    """User- or MCP-supplied ordered entry with confirmed metadata identities."""

    series: str
    number: str
    volume: str | None = None
    year: int | None = None
    comicvine_volume_id: int | None = None
    comicvine_issue_id: int | None = None
    kapowarr_volume_id: int | None = None
    kapowarr_issue_id: int | None = None


@dataclass(frozen=True)
class ExportEntry:
    position: int
    status: MatchStatus
    series: str
    number: str
    volume: str | None = None
    year: int | None = None
    comicvine_volume_id: int | None = None
    comicvine_issue_id: int | None = None
    kapowarr_volume_id: int | None = None
    kapowarr_issue_id: int | None = None
    kavita_series_id: int | None = None
    kavita_chapter_id: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ExportResult:
    name: str
    source: Literal["kavita_reading_list", "custom_selection"]
    entries: tuple[ExportEntry, ...]
    cbl_xml: str
    json_payload: dict[str, Any]

    @property
    def confirmed_count(self) -> int:
        return sum(1 for e in self.entries if e.status == "confirmed")

    @property
    def missing_entries(self) -> tuple[ExportEntry, ...]:
        return tuple(e for e in self.entries if e.status == "missing")

    @property
    def ambiguous_entries(self) -> tuple[ExportEntry, ...]:
        return tuple(e for e in self.entries if e.status == "ambiguous")


def render_cbl_xml(name: str, entries: Sequence[ExportEntry]) -> str:
    """Render portable ComicBookLover (.cbl) XML preserving exact order and duplicates."""
    root = ET.Element("ReadingList")
    root.set("xmlns:xsd", "http://www.w3.org/2001/XMLSchema")
    root.set("xmlns:xsi", "http://www.w3.org/2001/XMLSchema-instance")
    ET.SubElement(root, "Name").text = name
    books = ET.SubElement(root, "Books")
    for entry in entries:
        if entry.status != "confirmed":
            continue
        book = ET.SubElement(books, "Book")
        book.set("Series", entry.series)
        book.set("Number", entry.number)
        if entry.volume is not None:
            book.set("Volume", entry.volume)
        if entry.year is not None:
            book.set("Year", str(entry.year))
        if entry.comicvine_volume_id is not None or entry.comicvine_issue_id is not None:
            db = ET.SubElement(book, "Database")
            db.set("Name", "cv")
            if entry.comicvine_volume_id is not None:
                db.set("Series", str(entry.comicvine_volume_id))
            if entry.comicvine_issue_id is not None:
                db.set("Issue", str(entry.comicvine_issue_id))
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


class LibraryQueryExportService:
    """Bounded, read-only query and CBL/JSON export contract for ForgeSync and MCP."""

    def __init__(self, jobs: JobStore, settings: SettingsStore) -> None:
        self.jobs = jobs
        self.settings = settings

    def query_local_inventory(
        self,
        *,
        library_id: str | None = None,
        status: str | None = None,
        search: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Paginated, read-only query over Core's local library inventory."""
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Invalid pagination bounds")
        clauses = []
        params: list[Any] = []
        if library_id:
            clauses.append("library_id=?")
            params.append(library_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if search and search.strip():
            clauses.append("LOWER(relative_path) LIKE ?")
            params.append(f"%{search.strip().casefold()}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.jobs._connect() as db:
            total = db.execute(f"SELECT COUNT(*) FROM inventory {where}", params).fetchone()[0]
            rows = db.execute(
                f"""SELECT library_id, relative_path, status, digest, reason
                FROM inventory {where}
                ORDER BY library_id, relative_path LIMIT ? OFFSET ?""",
                [*params, limit, offset],
            ).fetchall()
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": [
                {
                    "library_id": r["library_id"],
                    "relative_path": r["relative_path"],
                    "status": r["status"],
                    "digest": r["digest"],
                    "reason": r["reason"],
                }
                for r in rows
            ],
        }

    def query_kapowarr_catalog(
        self,
        client: KapowarrClient,
        *,
        search: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Bounded, read-only query of confirmed Kapowarr volumes/issues/files."""
        if offset < 0 or not 1 <= limit <= 500:
            raise ValueError("Invalid pagination bounds")
        needle = search.strip().casefold() if search else ""
        records = self._index_kapowarr(client)
        if needle:
            records = [
                r
                for r in records
                if needle in str(r.get("title") or "").casefold()
                or needle in str(r.get("issue_number") or "").casefold()
            ]
        return {
            "total": len(records),
            "offset": offset,
            "limit": limit,
            "items": records[offset : offset + limit],
        }

    def export_kavita_reading_list(
        self,
        list_id: int,
        *,
        kavita_client: KavitaClient,
        kapowarr_client: KapowarrClient | None = None,
    ) -> ExportResult:
        """Retrieve a Kavita reading list and enrich it with confirmed Kapowarr/CV identities."""
        info, items = kavita_client.reading_list_items(list_id)
        if len(items) > _MAX_EXPORT_ITEMS:
            raise ValueError("Reading list exceeds export size limit")
        name = str(info.get("title") or f"Reading List {list_id}")

        kap_records = self._index_kapowarr(kapowarr_client) if kapowarr_client is not None else []
        by_path, by_cv_issue, by_title_issue = self._build_lookup(kap_records)
        libraries = self.settings.snapshot()["settings"]["libraries"]

        entries: list[ExportEntry] = []
        for idx, raw in enumerate(items, start=1):
            raw_series = str(raw.get("seriesName") or "").strip()
            clean_series, embedded_cv = strip_cv_suffix(raw_series)
            issue_num = str(raw.get("chapterNumber") or raw.get("volumeNumber") or "").strip()
            series_id = int(raw["seriesId"]) if isinstance(raw.get("seriesId"), int) else None
            chapter_id = int(raw["chapterId"]) if isinstance(raw.get("chapterId"), int) else None
            raw_file = str(raw.get("filePath") or "").strip()

            matches = self._resolve_matches(
                raw_file=raw_file,
                embedded_cv=embedded_cv,
                clean_series=clean_series,
                issue_num=issue_num,
                libraries=libraries,
                by_path=by_path,
                by_cv_issue=by_cv_issue,
                by_title_issue=by_title_issue,
            )

            if len(matches) == 1:
                m = matches[0]
                entries.append(
                    ExportEntry(
                        position=idx,
                        status="confirmed",
                        series=str(m["title"]),
                        number=str(m["issue_number"]),
                        volume=str(m["year"]) if m.get("year") is not None else None,
                        year=m.get("year") if isinstance(m.get("year"), int) else None,
                        comicvine_volume_id=m.get("comicvine_id"),
                        kapowarr_volume_id=m.get("volume_id"),
                        kapowarr_issue_id=m.get("issue_id"),
                        kavita_series_id=series_id,
                        kavita_chapter_id=chapter_id,
                    )
                )
            elif len(matches) > 1:
                entries.append(
                    ExportEntry(
                        position=idx,
                        status="ambiguous",
                        series=clean_series or raw_series,
                        number=issue_num,
                        comicvine_volume_id=embedded_cv,
                        kavita_series_id=series_id,
                        kavita_chapter_id=chapter_id,
                        reason=f"ambiguous_kapowarr_match ({len(matches)} candidates)",
                    )
                )
            elif kapowarr_client is None and clean_series and issue_num:
                # Without Kapowarr enrichment, export only explicitly present Kavita/CV fields.
                entries.append(
                    ExportEntry(
                        position=idx,
                        status="confirmed" if embedded_cv is not None else "missing",
                        series=clean_series,
                        number=issue_num,
                        comicvine_volume_id=embedded_cv,
                        kavita_series_id=series_id,
                        kavita_chapter_id=chapter_id,
                        reason=None
                        if embedded_cv is not None
                        else "kapowarr_unavailable_unconfirmed",
                    )
                )
            else:
                entries.append(
                    ExportEntry(
                        position=idx,
                        status="missing",
                        series=clean_series or raw_series,
                        number=issue_num,
                        comicvine_volume_id=embedded_cv,
                        kavita_series_id=series_id,
                        kavita_chapter_id=chapter_id,
                        reason="no_confirmed_kapowarr_match",
                    )
                )

        return self._build_result(name, "kavita_reading_list", entries)

    def export_custom_selection(
        self,
        name: str,
        items: Sequence[ConfirmedSelectionItem],
    ) -> ExportResult:
        """Build portable CBL and JSON from an explicit ordered list of confirmed identities."""
        if not name.strip():
            raise ValueError("Export list name is required")
        if len(items) > _MAX_EXPORT_ITEMS:
            raise ValueError("Selection exceeds export size limit")
        entries: list[ExportEntry] = []
        for idx, item in enumerate(items, start=1):
            clean_series, embedded_cv = strip_cv_suffix(item.series)
            cv_vol = item.comicvine_volume_id or embedded_cv
            if not clean_series or not item.number.strip():
                entries.append(
                    ExportEntry(
                        position=idx,
                        status="missing",
                        series=clean_series,
                        number=item.number.strip(),
                        reason="incomplete_selection_identity",
                    )
                )
                continue
            entries.append(
                ExportEntry(
                    position=idx,
                    status="confirmed",
                    series=clean_series,
                    number=item.number.strip(),
                    volume=item.volume or (str(item.year) if item.year is not None else None),
                    year=item.year,
                    comicvine_volume_id=cv_vol,
                    comicvine_issue_id=item.comicvine_issue_id,
                    kapowarr_volume_id=item.kapowarr_volume_id,
                    kapowarr_issue_id=item.kapowarr_issue_id,
                )
            )
        return self._build_result(name.strip(), "custom_selection", entries)

    @staticmethod
    def _build_result(
        name: str,
        source: Literal["kavita_reading_list", "custom_selection"],
        entries: list[ExportEntry],
    ) -> ExportResult:
        cbl = render_cbl_xml(name, entries)
        entry_dicts = [
            {
                "position": e.position,
                "status": e.status,
                "series": e.series,
                "number": e.number,
                "volume": e.volume,
                "year": e.year,
                "comicvine_volume_id": e.comicvine_volume_id,
                "comicvine_issue_id": e.comicvine_issue_id,
                "kapowarr_volume_id": e.kapowarr_volume_id,
                "kapowarr_issue_id": e.kapowarr_issue_id,
                "kavita_series_id": e.kavita_series_id,
                "kavita_chapter_id": e.kavita_chapter_id,
                "reason": e.reason,
            }
            for e in entries
        ]
        payload = {
            "schema_version": 1,
            "name": name,
            "source": source,
            "counts": {
                "total": len(entries),
                "confirmed": sum(1 for e in entries if e.status == "confirmed"),
                "missing": sum(1 for e in entries if e.status == "missing"),
                "ambiguous": sum(1 for e in entries if e.status == "ambiguous"),
            },
            "entries": entry_dicts,
        }
        return ExportResult(
            name=name,
            source=source,
            entries=tuple(entries),
            cbl_xml=cbl,
            json_payload=payload,
        )

    @staticmethod
    def _index_kapowarr(client: KapowarrClient) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for stub in client.list_volumes():
            vol = client.get_volume(int(stub["id"]))
            for issue in vol.get("issues", []):
                files = issue.get("files", [])
                filepaths = [
                    str(f["filepath"]) for f in files if isinstance(f, dict) and f.get("filepath")
                ]
                records.append(
                    {
                        "volume_id": vol["id"],
                        "issue_id": issue.get("id"),
                        "title": vol.get("title"),
                        "year": vol.get("year"),
                        "comicvine_id": vol.get("comicvine_id"),
                        "issue_number": str(issue.get("issue_number", "")),
                        "filepaths": filepaths,
                    }
                )
        return records

    @staticmethod
    def _build_lookup(records: list[dict[str, Any]]):
        by_path: dict[str, list[dict[str, Any]]] = {}
        by_cv_issue: dict[tuple[int, str], list[dict[str, Any]]] = {}
        by_title_issue: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for rec in records:
            issue_key = str(rec["issue_number"]).strip().casefold()
            for fp in rec["filepaths"]:
                by_path.setdefault(fp, []).append(rec)
            cv_id = rec.get("comicvine_id")
            if isinstance(cv_id, int):
                by_cv_issue.setdefault((cv_id, issue_key), []).append(rec)
            title = str(rec.get("title") or "").strip().casefold()
            if title:
                by_title_issue.setdefault((title, issue_key), []).append(rec)
        return by_path, by_cv_issue, by_title_issue

    @staticmethod
    def _resolve_matches(
        *,
        raw_file: str,
        embedded_cv: int | None,
        clean_series: str,
        issue_num: str,
        libraries: Sequence[Mapping[str, Any]],
        by_path: Mapping[str, list[dict[str, Any]]],
        by_cv_issue: Mapping[tuple[int, str], list[dict[str, Any]]],
        by_title_issue: Mapping[tuple[str, str], list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        if raw_file:
            if raw_file in by_path:
                return by_path[raw_file]
            # Translate Kavita path -> Kapowarr path via configured library roots if available.
            path = Path(raw_file)
            for lib in libraries:
                kav_root = lib.get("kavita_root")
                kap_root = lib.get("kapowarr_root")
                if kav_root and kap_root and path.is_relative_to(Path(kav_root)):
                    translated = str(Path(kap_root) / path.relative_to(Path(kav_root)))
                    if translated in by_path:
                        return by_path[translated]
        issue_key = issue_num.strip().casefold()
        if embedded_cv is not None and issue_key:
            cv_hits = by_cv_issue.get((embedded_cv, issue_key), [])
            if cv_hits:
                return cv_hits
        if clean_series and issue_key:
            return by_title_issue.get((clean_series.casefold(), issue_key), [])
        return []
