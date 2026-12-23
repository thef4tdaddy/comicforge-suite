import os
import time
import xml.etree.ElementTree as ET
import zipfile

import pytest
from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.settings import (
    Integration,
    Library,
    RuntimeSettings,
    SettingsStore,
    SettingsUpdate,
    admin_token,
)
from comicforge.integrations.cbl_export import (
    ConfirmedSelectionItem,
    LibraryQueryExportService,
    strip_cv_suffix,
)


class MockKapowarr:
    def __init__(self, volumes):
        self.volumes = {v["id"]: v for v in volumes}

    def list_volumes(self):
        return [{"id": vid} for vid in self.volumes]

    def get_volume(self, volume_id):
        return self.volumes[volume_id]


class MockKavita:
    def __init__(self, info, items, chapters=None):
        self.info = info
        self.items = items
        self.chapters = chapters or {}
        self.write_calls = []

    def reading_list_items(self, list_id):
        assert list_id == self.info["id"]
        return {"id": self.info["id"], "title": self.info["title"], "items": list(self.items)}

    def chapter(self, chapter_id):
        return self.chapters[chapter_id]

    def mark_chapter_read(self, *args, **kwargs):
        self.write_calls.append(("mark_chapter_read", args, kwargs))
        raise AssertionError("Export must never mutate Kavita reading progress")

    def restore(self, *args, **kwargs):
        self.write_calls.append(("restore", args, kwargs))
        raise AssertionError("Export must never mutate Kavita reading progress")

    def request_folder_scan(self, *args, **kwargs):
        self.write_calls.append(("request_folder_scan", args, kwargs))
        raise AssertionError("Export must never trigger Kavita scans")

    def request_library_scan(self, *args, **kwargs):
        self.write_calls.append(("request_library_scan", args, kwargs))
        raise AssertionError("Export must never trigger Kavita scans")


def make_cbz(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
    old = time.time() - 600
    os.utime(path, (old, old))


def test_strip_cv_suffix():
    assert strip_cv_suffix("Batman [CV-12345]") == ("Batman", 12345)
    assert strip_cv_suffix("Saga") == ("Saga", None)
    assert strip_cv_suffix("Batman [CV-0]") == ("Batman [CV-0]", None)
    assert strip_cv_suffix("Batman [CV-00]") == ("Batman [CV-00]", None)


def test_kavita_reading_list_export_enrichment_order_duplicates_and_mismatches(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    jobs = JobStore(tmp_path / "state")
    settings = SettingsStore(jobs)
    snap = settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={
            "libraries": [
                Library(
                    id="comics",
                    root=str(root),
                    kapowarr_root="/kap/comics",
                    kavita_root="/kav/comics",
                )
            ]
        }
    )
    settings.update(SettingsUpdate(revision=snap["revision"], settings=cfg))

    kap = MockKapowarr(
        [
            {
                "id": 10,
                "title": "Batman",
                "year": 2016,
                "comicvine_id": 91273,
                "issues": [
                    {
                        "id": 100,
                        "issue_number": "1",
                        "files": [{"filepath": "/kap/comics/Batman/001.cbz"}],
                    }
                ],
            },
            {
                "id": 11,
                "title": "Saga",
                "year": 2012,
                "comicvine_id": 46552,
                "issues": [
                    {
                        "id": 101,
                        "issue_number": "2",
                        "files": [{"filepath": "/kap/comics/Saga/002.cbz"}],
                    }
                ],
            },
            # Two same-name volumes with different years to test ambiguity when un-suffixed.
            {
                "id": 20,
                "title": "X-Men",
                "year": 1991,
                "comicvine_id": 4261,
                "issues": [{"id": 200, "issue_number": "1", "files": []}],
            },
            {
                "id": 21,
                "title": "X-Men",
                "year": 2021,
                "comicvine_id": 137563,
                "issues": [{"id": 201, "issue_number": "1", "files": []}],
            },
        ]
    )

    kav = MockKavita(
        {"id": 7, "title": "Event Reading Order"},
        [
            # 1. Matched via Kavita -> Kapowarr path translation.
            {
                "seriesId": 1,
                "chapterId": 11,
                "seriesName": "Batman [CV-91273]",
                "chapterNumber": "1",
                "filePath": "/kav/comics/Batman/001.cbz",
            },
            # 2. Second distinct confirmed book matched via explicit CV suffix.
            {
                "seriesId": 4,
                "chapterId": 44,
                "seriesName": "Saga [CV-46552]",
                "chapterNumber": "2",
            },
            # 3. Ambiguous same-name series (no path, no CV suffix) -> held as ambiguous!
            {
                "seriesId": 2,
                "chapterId": 22,
                "seriesName": "X-Men",
                "chapterNumber": "1",
            },
            # 4. Missing from Kapowarr -> reported as missing, not silently dropped!
            {
                "seriesId": 3,
                "chapterId": 33,
                "seriesName": "Unowned Special",
                "chapterNumber": "1",
            },
            # 5. Intentional repeated entry -> preserved in exact order!
            {
                "seriesId": 1,
                "chapterId": 11,
                "seriesName": "Batman [CV-91273]",
                "chapterNumber": "1",
                "filePath": "/kav/comics/Batman/001.cbz",
            },
            # 6. Explicit CV suffix not in Kapowarr -> confirmed via explicit identity fallback.
            {
                "seriesId": 5,
                "chapterId": 55,
                "seriesName": "Daredevil [CV-55555]",
                "chapterNumber": "1",
            },
            # 7. Path hit whose Kapowarr CV ID conflicts with explicit suffix -> ambiguous conflict.
            {
                "seriesId": 6,
                "chapterId": 66,
                "seriesName": "Batman [CV-99999]",
                "chapterNumber": "1",
                "filePath": "/kav/comics/Batman/001.cbz",
            },
        ],
    )

    service = LibraryQueryExportService(jobs, settings)
    result = service.export_kavita_reading_list(7, kavita_client=kav, kapowarr_client=kap)

    assert result.name == "Event Reading Order"
    assert result.confirmed_count == 4
    assert len(result.ambiguous_entries) == 2
    assert [e.position for e in result.ambiguous_entries] == [3, 7]
    assert result.ambiguous_entries[1].reason == "conflicting_comicvine_identity"
    assert len(result.missing_entries) == 1
    assert result.missing_entries[0].position == 4
    assert [e.position for e in result.entries] == [1, 2, 3, 4, 5, 6, 7]

    expected_sequence = [
        ("Batman", "1"),
        ("Saga", "2"),
        ("Batman", "1"),
        ("Daredevil", "1"),
    ]
    json_confirmed_seq = [
        (e["series"], e["number"])
        for e in result.json_payload["entries"]
        if e["status"] == "confirmed"
    ]
    assert json_confirmed_seq == expected_sequence

    # Verify generated CBL XML is valid, ordered, and includes ComicVine Database tags.
    xml_root = ET.fromstring(result.cbl_xml)
    assert xml_root.findtext("Name") == "Event Reading Order"
    books = xml_root.findall("./Books/Book")
    assert [(b.attrib["Series"], b.attrib["Number"]) for b in books] == expected_sequence
    assert books[0].attrib["Volume"] == "2016"
    assert books[0].find("Database").attrib == {"Name": "cv", "Series": "91273"}

    # Bounded Kapowarr catalog query respects max_volumes work budget.
    bounded = service.query_kapowarr_catalog(kap, max_volumes=1)
    assert bounded["truncated"] is True
    assert bounded["total"] == 1


def test_custom_selection_and_authenticated_query_export_api(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()
    make_cbz(root / "Series A" / "issue1.cbz")

    app = create_app(state_directory=state)
    api = TestClient(app)
    assert api.get("/api/ops/query/inventory").status_code == 401
    assert api.post("/api/ops/export/cbl", json={"name": "X", "items": []}).status_code == 401

    ops = app.state.get_ops()
    ops.jobs.register_library("comics", root)
    ops.jobs.scan_library("comics", settle=0)

    headers = {"Authorization": f"Bearer {admin_token(state)}"}
    inv = api.get("/api/ops/query/inventory?search=issue1", headers=headers)
    assert inv.status_code == 200
    assert inv.json()["total"] == 1
    assert inv.json()["items"][0]["relative_path"] == "Series A/issue1.cbz"

    export_resp = api.post(
        "/api/ops/export/cbl",
        headers=headers,
        json={
            "name": "MCP Reading Order",
            "items": [
                {
                    "series": "Saga [CV-46552]",
                    "number": "1",
                    "year": 2012,
                },
                {
                    "series": "Saga [CV-46552]",
                    "number": "2",
                    "year": 2012,
                },
            ],
        },
    )
    assert export_resp.status_code == 200
    body = export_resp.json()
    assert body["json"]["counts"]["confirmed"] == 2
    assert 'Series="Saga"' in body["cbl_xml"]
    assert 'Series="46552"' in body["cbl_xml"]

    # Direct service call with incomplete item reports missing without inventing.
    svc = LibraryQueryExportService(ops.jobs, ops.settings)
    partial = svc.export_custom_selection(
        "Partial",
        [ConfirmedSelectionItem(series="Batman", number="")],
    )
    assert len(partial.missing_entries) == 1

    # Whitespace-only name and XML-prohibited control characters return 422.
    ws_resp = api.post(
        "/api/ops/export/cbl",
        headers=headers,
        json={"name": "   ", "items": []},
    )
    assert ws_resp.status_code == 422

    bad_xml_resp = api.post(
        "/api/ops/export/cbl",
        headers=headers,
        json={
            "name": "Bad\x0bName",
            "items": [{"series": "Saga", "number": "1"}],
        },
    )
    assert bad_xml_resp.status_code == 422

    with pytest.raises(ValueError, match="XML-prohibited"):
        svc.export_custom_selection(
            "Valid",
            [ConfirmedSelectionItem(series="Bad\x00Series", number="1")],
        )


def test_authenticated_kavita_reading_list_export_endpoint(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "library"
    root.mkdir()

    kap = MockKapowarr(
        [
            {
                "id": 10,
                "title": "Batman",
                "year": 2016,
                "comicvine_id": 91273,
                "issues": [
                    {
                        "id": 100,
                        "issue_number": "1",
                        "files": [{"filepath": "/kap/comics/Batman/001.cbz"}],
                    }
                ],
            },
            {
                "id": 11,
                "title": "Saga",
                "year": 2012,
                "comicvine_id": 46552,
                "issues": [
                    {
                        "id": 101,
                        "issue_number": "2",
                        "files": [{"filepath": "/kap/comics/Saga/002.cbz"}],
                    }
                ],
            },
            {
                "id": 20,
                "title": "X-Men",
                "year": 1991,
                "comicvine_id": 4261,
                "issues": [{"id": 200, "issue_number": "1", "files": []}],
            },
            {
                "id": 21,
                "title": "X-Men",
                "year": 2021,
                "comicvine_id": 137563,
                "issues": [{"id": 201, "issue_number": "1", "files": []}],
            },
        ]
    )
    kav = MockKavita(
        {"id": 7, "title": "Cerebro Acceptance Order"},
        [
            # 1. File path resolved via chapter() lookup (matching real Kavita ReadingList/items).
            {
                "seriesId": 1,
                "chapterId": 11,
                "seriesName": "Batman [CV-91273]",
                "chapterNumber": "1",
            },
            # 2. Second distinct confirmed book.
            {
                "seriesId": 4,
                "chapterId": 44,
                "seriesName": "Saga [CV-46552]",
                "chapterNumber": "2",
            },
            # 3. Ambiguous same-name series without CV suffix or file path.
            {
                "seriesId": 2,
                "chapterId": 22,
                "seriesName": "X-Men",
                "chapterNumber": "1",
            },
            # 4. Missing item not in Kapowarr and without CV suffix.
            {
                "seriesId": 3,
                "chapterId": 33,
                "seriesName": "Unowned Special",
                "chapterNumber": "1",
            },
            # 5. Intentional repeat of Batman #1.
            {
                "seriesId": 1,
                "chapterId": 11,
                "seriesName": "Batman [CV-91273]",
                "chapterNumber": "1",
            },
        ],
        chapters={
            11: {"id": 11, "files": [{"filePath": "/kav/comics/Batman/001.cbz"}]},
            44: {"id": 44, "files": [{"filePath": "/kav/comics/Saga/002.cbz"}]},
            22: {"id": 22, "files": []},
            33: {"id": 33, "files": []},
        },
    )

    app = create_app(
        state_directory=state,
        kavita_factory=lambda _url, _key: kav,
        client_factory=lambda _url, _key: kap,
    )
    api = TestClient(app)

    # 1. Unauthenticated requests are rejected with 401.
    assert api.get("/api/ops/export/kavita-reading-list/7").status_code == 401
    assert api.get("/api/ops/export/kavita-reading-list/7?format=cbl").status_code == 401

    headers = {"Authorization": f"Bearer {admin_token(state)}"}

    # 2. Invalid list IDs return 422.
    assert api.get("/api/ops/export/kavita-reading-list/0", headers=headers).status_code == 422
    assert api.get("/api/ops/export/kavita-reading-list/-3", headers=headers).status_code == 422
    assert api.get("/api/ops/export/kavita-reading-list/abc", headers=headers).status_code == 422

    # 3. Unconfigured Kavita returns 422 cleanly.
    assert api.get("/api/ops/export/kavita-reading-list/7", headers=headers).status_code == 422

    # Configure Kavita and Kapowarr in settings.
    ops = app.state.get_ops()
    snap = ops.settings.snapshot()
    cfg = RuntimeSettings.model_validate(snap["settings"]).model_copy(
        update={
            "libraries": [
                Library(
                    id="comics",
                    root=str(root),
                    kapowarr_root="/kap/comics",
                    kavita_root="/kav/comics",
                )
            ],
            "kavita": Integration(url="http://kavita.local", enabled=True),
            "kapowarr": Integration(url="http://kapowarr.local", enabled=True),
        }
    )
    ops.settings.update(
        SettingsUpdate(
            revision=snap["revision"],
            settings=cfg,
            secrets={"kavita_api_key": "kav-key", "kapowarr_api_key": "kap-key"},
        )
    )

    # 4. JSON export retains every input row, exact order, intentional repeat, and unresolved items.
    json_resp = api.get("/api/ops/export/kavita-reading-list/7?format=json", headers=headers)
    assert json_resp.status_code == 200
    assert json_resp.headers.get("cache-control") == "no-store"
    payload = json_resp.json()
    assert payload["name"] == "Cerebro Acceptance Order"
    assert payload["source"] == "kavita_reading_list"
    assert payload["counts"] == {"total": 5, "confirmed": 3, "missing": 1, "ambiguous": 1}
    assert [e["position"] for e in payload["entries"]] == [1, 2, 3, 4, 5]
    assert [e["status"] for e in payload["entries"]] == [
        "confirmed",
        "confirmed",
        "ambiguous",
        "missing",
        "confirmed",
    ]
    expected_confirmed = [("Batman", "1"), ("Saga", "2"), ("Batman", "1")]
    assert [
        (e["series"], e["number"]) for e in payload["entries"] if e["status"] == "confirmed"
    ] == expected_confirmed

    # 5. CBL export returns valid XML with only confirmed identities in exact order + repeat.
    cbl_resp = api.get("/api/ops/export/kavita-reading-list/7?format=cbl", headers=headers)
    assert cbl_resp.status_code == 200
    assert cbl_resp.headers.get("cache-control") == "no-store"
    assert "xml" in cbl_resp.headers.get("content-type", "")
    xml_root = ET.fromstring(cbl_resp.text)
    assert xml_root.findtext("Name") == "Cerebro Acceptance Order"
    books = xml_root.findall("./Books/Book")
    assert [(b.attrib["Series"], b.attrib["Number"]) for b in books] == expected_confirmed
    assert books[0].find("Database").attrib == {"Name": "cv", "Series": "91273"}
    assert books[1].find("Database").attrib == {"Name": "cv", "Series": "46552"}

    # 6. Export performed zero Kavita write calls and left reading progress untouched.
    assert kav.write_calls == []
