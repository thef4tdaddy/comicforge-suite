import os
import time
import xml.etree.ElementTree as ET
import zipfile

from fastapi.testclient import TestClient

from comicforge.api.app import create_app
from comicforge.core.jobs import JobStore
from comicforge.core.settings import (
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
    def __init__(self, info, items):
        self.info = info
        self.items = items

    def reading_list_items(self, list_id):
        assert list_id == self.info["id"]
        return self.info, list(self.items)


def make_cbz(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page one")
    old = time.time() - 600
    os.utime(path, (old, old))


def test_strip_cv_suffix():
    assert strip_cv_suffix("Batman [CV-12345]") == ("Batman", 12345)
    assert strip_cv_suffix("Saga") == ("Saga", None)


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
            # 2. Ambiguous same-name series (no path, no CV suffix) -> held as ambiguous!
            {
                "seriesId": 2,
                "chapterId": 22,
                "seriesName": "X-Men",
                "chapterNumber": "1",
            },
            # 3. Missing from Kapowarr -> reported as missing, not silently dropped!
            {
                "seriesId": 3,
                "chapterId": 33,
                "seriesName": "Unowned Special",
                "chapterNumber": "1",
            },
            # 4. Intentional repeated entry -> preserved in exact order!
            {
                "seriesId": 1,
                "chapterId": 11,
                "seriesName": "Batman [CV-91273]",
                "chapterNumber": "1",
                "filePath": "/kav/comics/Batman/001.cbz",
            },
        ],
    )

    service = LibraryQueryExportService(jobs, settings)
    result = service.export_kavita_reading_list(7, kavita_client=kav, kapowarr_client=kap)

    assert result.name == "Event Reading Order"
    assert result.confirmed_count == 2
    assert len(result.ambiguous_entries) == 1
    assert result.ambiguous_entries[0].position == 2
    assert len(result.missing_entries) == 1
    assert result.missing_entries[0].position == 3
    assert [e.position for e in result.entries] == [1, 2, 3, 4]

    # Verify generated CBL XML is valid, ordered, and includes ComicVine Database tags.
    xml_root = ET.fromstring(result.cbl_xml)
    assert xml_root.findtext("Name") == "Event Reading Order"
    books = xml_root.findall("./Books/Book")
    assert len(books) == 2
    assert books[0].attrib["Series"] == "Batman"
    assert books[0].attrib["Volume"] == "2016"
    assert books[0].find("Database").attrib == {"Name": "cv", "Series": "91273"}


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
