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

_CV_SUFFIX_RE = re.compile(r"\s*\[CV-([1-9]\d*)\]\s*$")
_MAX_EXPORT_ITEMS = 5000
_DEFAULT_MAX_KAPOWARR_VOLUMES = 250

MatchStatus = Literal["confirmed", "missing", "ambiguous"]


def _validate_xml_text(value: str, field_name: str) -> str:
    """Reject characters prohibited by XML 1.0 before serializing CBL output."""
    for ch in value:
        code = ord(ch)
        if not (
            code in (0x9, 0xA, 0xD)
            or 0x20 <= code <= 0xD7FF
            or 0xE000 <= code <= 0xFFFD
            or 0x10000 <= code <= 0x10FFFF
        ):
            raise ValueError(f"Field '{field_name}' contains XML-prohibited control character")
    return value


def strip_cv_suffix(title: str) -> tuple[str, int | None]:
    """Return display series title and any explicit positive [CV-ID] suffix without guessing."""
    match = _CV_SUFFIX_RE.search(title)
    if not match:
        return title.strip(), None
    cv_id = int(match.group(1))
    if cv_id <= 0:
        return title.strip(), None
    return title[: match.start()].strip(), cv_id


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
    _validate_xml_text(name, "name")
    root = ET.Element("ReadingList")
    root.set("xmlns:xsd", "http://www.w3.org/2001/XMLSchema")
    root.set("xmlns:xsi", "http://www.w3.org/2001/XMLSchema-instance")
    ET.SubElement(root, "Name").text = name
    books = ET.SubElement(root, "Books")
    for entry in entries:
        if entry.status != "confirmed":
            continue
        _validate_xml_text(entry.series, "series")
        _validate_xml_text(entry.number, "number")
        book = ET.SubElement(books, "Book")
        book.set("Series", entry.series)
        book.set("Number", entry.number)
        if entry.volume is not None:
            _validate_xml_text(entry.volume, "volume")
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
        return self.jobs.query_inventory(
            library_id=library_id,
            status=status,
            search=search,
            offset=offset,
            limit=limit,
        )

    def query_kapowarr_catalog(
        self,
        client: KapowarrClient,
        *,
        search: str | None = None,
        offset: int = 0,
        limit: int = 100,
        max_volumes: int = _DEFAULT_MAX_KAPOWARR_VOLUMES,
    ) -> dict[str, Any]:
        """Bounded, read-only query of confirmed Kapowarr volumes/issues/files."""
        if offset < 0 or not 1 <= limit <= 500 or max_volumes < 1:
            raise ValueError("Invalid pagination bounds")
        needle = search.strip().casefold() if search else ""
        records, truncated = self._index_kapowarr(client, max_volumes=max_volumes)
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
            "truncated": truncated,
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
        if isinstance(list_id, bool) or type(list_id) is not int or list_id <= 0:
            raise ValueError("Kavita reading list ID must be a positive integer")
        raw_response = kavita_client.reading_list_items(list_id)
        if isinstance(raw_response, dict):
            info = raw_response
            items = list(raw_response.get("items") or [])
        else:
            info, items = raw_response
        if len(items) > _MAX_EXPORT_ITEMS:
            raise ValueError("Reading list exceeds export size limit")
        name = str(info.get("title") or f"Reading List {list_id}")

        kap_records, _ = (
            self._index_kapowarr(kapowarr_client) if kapowarr_client is not None else ([], False)
        )
        by_path, by_cv_issue, by_title_issue = self._build_lookup(kap_records)
        libraries = self.settings.snapshot()["settings"]["libraries"]
        chapter_file_cache: dict[int, str] = {}

        entries: list[ExportEntry] = []
        for idx, raw in enumerate(items, start=1):
            raw_series = str(raw.get("seriesName") or "").strip()
            clean_series, embedded_cv = strip_cv_suffix(raw_series)
            issue_num = str(raw.get("chapterNumber") or raw.get("volumeNumber") or "").strip()
            series_id = int(raw["seriesId"]) if isinstance(raw.get("seriesId"), int) else None
            chapter_id = int(raw["chapterId"]) if isinstance(raw.get("chapterId"), int) else None
            raw_file = str(raw.get("filePath") or "").strip()
            if (
                not raw_file
                and chapter_id is not None
                and chapter_id > 0
                and hasattr(kavita_client, "chapter")
            ):
                if chapter_id not in chapter_file_cache:
                    chapter_path = ""
                    try:
                        chapter = kavita_client.chapter(chapter_id)
                        files = chapter.get("files") if isinstance(chapter, dict) else None
                        if isinstance(files, list):
                            paths = [
                                str(f["filePath"]).strip()
                                for f in files
                                if isinstance(f, dict)
                                and isinstance(f.get("filePath"), str)
                                and str(f["filePath"]).strip()
                            ]
                            if len(paths) == 1:
                                chapter_path = paths[0]
                    except Exception:
                        chapter_path = ""
                    chapter_file_cache[chapter_id] = chapter_path
                raw_file = chapter_file_cache[chapter_id]

            matches, conflict_reason = self._resolve_matches(
                raw_file=raw_file,
                embedded_cv=embedded_cv,
                clean_series=clean_series,
                issue_num=issue_num,
                libraries=libraries,
                by_path=by_path,
                by_cv_issue=by_cv_issue,
                by_title_issue=by_title_issue,
            )

            if conflict_reason is not None:
                entries.append(
                    ExportEntry(
                        position=idx,
                        status="ambiguous",
                        series=clean_series or raw_series,
                        number=issue_num,
                        comicvine_volume_id=embedded_cv,
                        kavita_series_id=series_id,
                        kavita_chapter_id=chapter_id,
                        reason=conflict_reason,
                    )
                )
            elif len(matches) == 1:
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
            elif embedded_cv is not None and clean_series and issue_num:
                # Explicitly identified entry with no Kapowarr match/conflict: preserve identity.
                entries.append(
                    ExportEntry(
                        position=idx,
                        status="confirmed",
                        series=clean_series,
                        number=issue_num,
                        comicvine_volume_id=embedded_cv,
                        kavita_series_id=series_id,
                        kavita_chapter_id=chapter_id,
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
                        reason=(
                            "kapowarr_unavailable_unconfirmed"
                            if kapowarr_client is None
                            else "no_confirmed_kapowarr_match"
                        ),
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
    def _index_kapowarr(
        client: KapowarrClient, *, max_volumes: int | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        stubs = client.list_volumes()
        truncated = False
        if max_volumes is not None and len(stubs) > max_volumes:
            stubs = stubs[:max_volumes]
            truncated = True
        records: list[dict[str, Any]] = []
        for stub in stubs:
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
        return records, truncated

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
    ) -> tuple[list[dict[str, Any]], str | None]:
        issue_key = issue_num.strip().casefold()
        path_hits: list[dict[str, Any]] = []
        if raw_file:
            if raw_file in by_path:
                path_hits = list(by_path[raw_file])
            else:
                # Translate Kavita path -> Kapowarr path via configured library roots if available.
                path = Path(raw_file)
                for lib in libraries:
                    kav_root = lib.get("kavita_root")
                    kap_root = lib.get("kapowarr_root")
                    if kav_root and kap_root and path.is_relative_to(Path(kav_root)):
                        translated = str(Path(kap_root) / path.relative_to(Path(kav_root)))
                        if translated in by_path:
                            path_hits = list(by_path[translated])
                            break
        if path_hits:
            if len(path_hits) == 1:
                rec = path_hits[0]
                rec_cv = rec.get("comicvine_id")
                if embedded_cv is not None and rec_cv is not None and rec_cv != embedded_cv:
                    return [], "conflicting_comicvine_identity"
                rec_issue = str(rec.get("issue_number") or "").strip().casefold()
                if issue_key and rec_issue and rec_issue != issue_key:
                    return [], "conflicting_issue_number"
            return path_hits, None
        if embedded_cv is not None:
            if issue_key:
                cv_hits = by_cv_issue.get((embedded_cv, issue_key), [])
                if cv_hits:
                    return cv_hits, None
            # Do not fall back to title-only lookup when an explicit CV ID is present.
            return [], None
        if clean_series and issue_key:
            return by_title_issue.get((clean_series.casefold(), issue_key), []), None
        return [], None
