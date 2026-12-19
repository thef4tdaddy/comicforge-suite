import os
import time
import zipfile

import pytest
from pydantic import ValidationError

from comicforge.core.flows import Flow, FlowStore, Plugin, Registry, StrictModel
from comicforge.core.jobs import JobStore
from comicforge.modules.flow_plugins import builtins


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path / "comics"
    root.mkdir()
    path = root / "book.cbz"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("001.jpg", b"synthetic page")
    old = time.time() - 600
    os.utime(path, (old, old))
    jobs = JobStore(tmp_path / "state")
    jobs.register_library("comics", root)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0, inspect=True)
    return jobs, path


def definition(version=1, steps=None):
    return Flow.model_validate(
        {
            "id": "test",
            "version": version,
            "steps": steps or [{"id": "inspect", "plugin": "archive.inspect"}],
        }
    )


def test_immutable_version_and_snapshot(fixture):
    jobs, path = fixture
    registry = builtins()
    store = FlowStore(jobs, registry)
    store.save(definition())
    store.assign("comics", "test", 1)
    queued = store.enqueue("comics", path.name)
    changed = definition(1, [{"id": "different", "plugin": "archive.inspect"}])
    with pytest.raises(ValueError, match="immutable"):
        store.save(changed)
    store.save(definition(2, [{"id": "new", "plugin": "archive.inspect"}]))
    store.assign("comics", "test", 2)
    reopened = FlowStore(JobStore(jobs.directory), registry)
    assert reopened.import_json(reopened.export_json("test", 1)).version == 1
    original = path.read_bytes()
    with jobs.worker() as worker:
        result = worker.run_one({"flow": registry.run})
    assert result.id == queued.id and result.status == "completed"
    assert result.result["version"] == 1
    assert result.result["steps"][0]["step"] == "inspect"
    assert path.read_bytes() == original


def test_conditional_branch_and_failure(fixture):
    jobs, path = fixture

    def fail(ctx, settings):
        raise ValueError("secret")

    def success(ctx, settings):
        return {"ok": True}

    registry = Registry(
        {"fail": Plugin(StrictModel, fail), "success": Plugin(StrictModel, success)}
    )
    store = FlowStore(jobs, registry)
    store.save(
        definition(
            1,
            [
                {"id": "first", "plugin": "fail", "on_error": "continue"},
                {
                    "id": "skip",
                    "plugin": "success",
                    "when": {"step": "first", "status": "completed"},
                },
                {
                    "id": "branch",
                    "plugin": "success",
                    "when": {"step": "first", "status": "failed"},
                },
            ],
        )
    )
    store.assign("comics", "test", 1)
    store.enqueue("comics", path.name)
    with jobs.worker() as worker:
        result = worker.run_one({"flow": registry.run})
    assert result.status == "review"
    assert [s["status"] for s in result.result["steps"]] == ["failed", "skipped", "completed"]
    assert "secret" not in str(result.result)


def tag_step(path):
    return {
        "id": "tag",
        "plugin": "metadata.tag",
        "settings": {
            "relative_path": path,
            "title": "Example",
            "year": 2024,
            "comicvine_id": 1,
            "issue_number": "1",
        },
    }


def test_write_auth_and_tag_adapter(fixture):
    jobs, path = fixture
    registry = builtins()
    store = FlowStore(jobs, registry)
    store.save(definition(1, [tag_step(path.name)]))
    store.assign("comics", "test", 1)
    original = path.read_bytes()
    with pytest.raises(PermissionError):
        store.enqueue("comics", path.name, mode="write")
    store.enqueue("comics", path.name)
    with jobs.worker() as worker:
        assert worker.run_one({"flow": registry.run}).status == "completed"
    assert path.read_bytes() == original
    store.enqueue("comics", path.name, mode="write", authorized=True)
    with jobs.worker() as worker:
        assert worker.run_one({"flow": registry.run}).status == "completed"
    with zipfile.ZipFile(path) as z:
        assert b"CV-1" in z.read("ComicInfo.xml")
        assert z.read("001.jpg") == b"synthetic page"


def test_bad_flows_and_unreviewed_mapping(fixture):
    jobs, path = fixture
    registry = builtins()
    store = FlowStore(jobs, registry)
    with pytest.raises(ValidationError):
        definition(
            1,
            [
                {
                    "id": "a",
                    "plugin": "archive.inspect",
                    "when": {"step": "b", "status": "completed"},
                }
            ],
        )
    with pytest.raises(ValueError, match="Unknown"):
        store.save(definition(1, [{"id": "a", "plugin": "untrusted"}]))
    with pytest.raises(ValueError, match="final step"):
        store.save(
            definition(1, [tag_step(path.name), {"id": "after", "plugin": "archive.inspect"}])
        )
    store.save(definition(1, [tag_step("another.cbz")]))
    store.assign("comics", "test", 1)
    store.enqueue("comics", path.name, mode="write", authorized=True)
    original = path.read_bytes()
    with jobs.worker() as worker:
        assert worker.run_one({"flow": registry.run}).status == "review"
    assert path.read_bytes() == original


def test_conversion_adapter_retains_source(fixture):
    jobs, path = fixture
    cbr = path.with_suffix(".cbr")
    path.rename(cbr)
    jobs.scan_library("comics", settle=0)
    jobs.scan_library("comics", settle=0)
    registry = builtins()
    store = FlowStore(jobs, registry)
    store.save(definition(1, [{"id": "convert", "plugin": "archive.convert_cbr"}]))
    store.assign("comics", "test", 1)
    original = cbr.read_bytes()
    store.enqueue("comics", cbr.name)
    with jobs.worker() as worker:
        assert worker.run_one({"flow": registry.run}).status == "completed"
    assert not path.exists()
    store.enqueue("comics", cbr.name, mode="write", authorized=True)
    with jobs.worker() as worker:
        assert worker.run_one({"flow": registry.run}).status == "completed"
    assert cbr.read_bytes() == original and path.exists()
