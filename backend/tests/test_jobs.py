import sqlite3
import time
import zipfile

import pytest

from comicforge.core.jobs import JobOutcome, JobStore, RetryJob


def make_book(path):
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("001.jpg", b"page bytes")
        book.writestr("ComicInfo.xml", b"<ComicInfo><Title>Original</Title></ComicInfo>")


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "books"
    root.mkdir()
    path = root / "book.cbz"
    make_book(path)
    now = [time.time() + 1000]
    store = JobStore(tmp_path / "state", clock=lambda: now[0])
    store.register_library("comics", root)
    return store, root, path, now


def settle(store):
    store.scan_library("comics", settle=0)
    return store.scan_library("comics", settle=0, inspect=True)


def enqueue(store, **kwargs):
    return store.enqueue("comics", "book.cbz", "tag", {"Title": "New"}, **kwargs)


def run(store, handler):
    with store.worker() as worker:
        return worker.run_one({"tag": handler})


def test_inventory_persists_and_detects_changes(library):
    store, root, path, now = library
    assert store.scan_library("comics", settle=0)[0].status == "settling"
    store = JobStore(store.directory, clock=lambda: now[0])
    item = store.scan_library("comics", settle=0, inspect=True)[0]
    assert item.status == "verified" and item.digest
    assert store.scan_library("comics", settle=0)[0].digest == item.digest
    path.write_bytes(b"bad archive")
    assert store.scan_library("comics", settle=0)[0].status == "settling"
    assert store.scan_library("comics", settle=0, inspect=True)[0].status == "review"
    assert store.scan_library("comics", settle=0)[0].status == "review"
    path.unlink()
    assert store.scan_library("comics")[0].status == "missing"


def test_root_and_path_guards(library):
    store, root, path, _ = library
    store.register_library("comics", root)
    sub = root / "sub"
    sub.mkdir()
    with pytest.raises(ValueError):
        store.register_library("sub", sub)
    with pytest.raises(ValueError):
        store.register_library("state", store.directory)
    (root / "link.cbz").symlink_to(path)
    with pytest.raises(ValueError):
        store.enqueue("comics", "link.cbz", "tag", {})
    with pytest.raises(ValueError):
        store.enqueue("comics", "../outside.cbz", "tag", {})
    with pytest.raises(ValueError):
        enqueue(store, max_attempts=1.5)


def test_idempotent_enqueue_returns_the_original_job(library):
    store, _, _, _ = library
    settle(store)
    key = "a" * 64
    first = store.enqueue("comics", "book.cbz", "tag", {"Title": "New"}, idempotency_key=key)
    repeated = store.enqueue("comics", "book.cbz", "tag", {"Title": "New"}, idempotency_key=key)

    assert repeated.id == first.id
    assert len(store.list_jobs()) == 1
    with pytest.raises(ValueError, match="reused"):
        store.enqueue("comics", "book.cbz", "tag", {"Title": "Other"}, idempotency_key=key)


def test_kind_filtered_worker_leaves_other_jobs_queued(library):
    store, _, _, _ = library
    settle(store)
    flow = store.enqueue("comics", "book.cbz", "flow", {"flow": {}})
    preview = store.enqueue("comics", "book.cbz", "tag", {"Title": "New"})

    def handle(_):
        return JobOutcome("completed", {"action": "preview"})

    with store.worker() as worker:
        result = worker.run_one({"tag": handle}, kinds=("tag",))

    assert result.id == preview.id and result.status == "completed"
    assert store.get(flow.id).status == "queued"


def test_core_database_migrates_job_idempotency_column(tmp_path):
    import sqlite3

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "core.sqlite3") as db:
        db.execute(
            """CREATE TABLE jobs (
                id TEXT PRIMARY KEY, library_id TEXT NOT NULL, relative_path TEXT NOT NULL,
                resource TEXT NOT NULL, kind TEXT NOT NULL, mode TEXT NOT NULL,
                payload TEXT NOT NULL, expected TEXT NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, available REAL NOT NULL, updated REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
                owner TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
                result TEXT, error TEXT
            )"""
        )
        db.execute("PRAGMA user_version=1")

    JobStore(state)

    with sqlite3.connect(state / "core.sqlite3") as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
    assert {"idempotency_key", "settings_revision"} <= columns


def test_preview_and_authorized_metadata(library):
    store, _, path, _ = library
    original = path.read_bytes()
    with pytest.raises(PermissionError):
        enqueue(store, mode="write")
    with pytest.raises(ValueError):
        enqueue(store, mode="write", authorized=True)
    settle(store)
    preview = enqueue(store)

    def inspect(ctx):
        plan = ctx.plan_metadata(ctx.job.payload)
        assert plan.changes
        with pytest.raises(PermissionError):
            ctx.apply_metadata(plan)
        return JobOutcome("completed", {"changes": list(plan.changes)})

    assert run(store, inspect).id == preview.id
    assert path.read_bytes() == original
    job = enqueue(store, mode="write", authorized=True)

    def write(ctx):
        result = ctx.apply_metadata(ctx.plan_metadata(ctx.job.payload))
        return JobOutcome("completed", {"digest": result.after_sha256})

    result = run(store, write)
    assert result.id == job.id and result.status == "completed"
    assert result.result["digest"]
    with zipfile.ZipFile(path) as book:
        assert b"New" in book.read("ComicInfo.xml")
        assert book.read("001.jpg") == b"page bytes"


def test_stale_job_never_executes(library):
    store, _, path, _ = library
    settle(store)
    job = enqueue(store, mode="write", authorized=True)
    path.write_bytes(b"changed")
    result = run(store, lambda _: pytest.fail("stale handler called"))
    assert result.id == job.id and result.status == "review"


def test_claim_ownership_and_recovery(library):
    store, root, _, now = library
    settle(store)
    a = enqueue(store)
    b = enqueue(store)
    make_book(root / "other.cbz")
    c = store.enqueue("comics", "other.cbz", "tag", {})
    with store.worker() as one, store.worker() as two:
        first = one.claim()
        second = two.claim()
        assert {first.relative_path, second.relative_path} == {"book.cbz", "other.cbz"}
        assert two.claim() is None
        with pytest.raises(BlockingIOError):
            store.recover_interrupted()
    restarted = JobStore(store.directory, clock=lambda: now[0])
    assert restarted.recover_interrupted() == 2
    assert all(restarted.get(job.id).status == "queued" for job in (a, b, c))
    assert store.get(first.id).attempts == 1


def test_interrupted_write_requires_review(library):
    store, _, _, _ = library
    settle(store)
    job = enqueue(store, mode="write", authorized=True)
    with store.worker() as worker:
        assert worker.claim().id == job.id
    assert store.recover_interrupted() == 1
    assert store.get(job.id).status == "review"
    assert run(store, lambda _: pytest.fail("write replayed")) is None


def test_cancel_and_bounded_retry(library):
    store, _, _, now = library
    job = enqueue(store)
    assert store.cancel(job.id).status == "cancelled"
    job = enqueue(store, max_attempts=2)

    def retry(_):
        raise RetryJob("private secret")

    first = run(store, retry)
    assert first.status == "queued" and first.error == "retry_pending"
    assert run(store, retry) is None
    now[0] += 300
    second = run(store, retry)
    assert second.id == job.id and second.status == "failed" and second.attempts == 2

    def cancel(ctx):
        store.cancel(ctx.job.id)
        ctx.safe_point()
        pytest.fail("continued after cancellation")

    enqueue(store)
    assert run(store, cancel).status == "cancelled"


def test_unknown_write_outcome_keeps_review(library):
    store, _, path, _ = library
    settle(store)
    enqueue(store, mode="write", authorized=True)

    def fail_after_write(ctx):
        ctx.apply_metadata(ctx.plan_metadata(ctx.job.payload))
        raise RetryJob("uncertain")

    result = run(store, fail_after_write)
    assert result.status == "review" and result.error == "uncertain_write"
    with zipfile.ZipFile(path) as book:
        assert b"New" in book.read("ComicInfo.xml")
    assert run(store, fail_after_write) is None


def test_future_schema_rejected(library):
    store, *_ = library
    with sqlite3.connect(store.path) as db:
        db.execute("PRAGMA user_version=999")
    with pytest.raises(ValueError, match="schema"):
        JobStore(store.directory)


def test_v1_database_migrates_for_pinned_settings_and_events(tmp_path):
    from comicforge.core.jobs import SCHEMA

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "core.sqlite3") as db:
        for statement in SCHEMA[:-1]:
            old_statement = statement.replace(
                "expected TEXT NOT NULL, settings_revision INTEGER, status TEXT",
                "expected TEXT NOT NULL, status TEXT",
            )
            db.execute(old_statement)
        db.execute("PRAGMA user_version=2")

    JobStore(state)

    with sqlite3.connect(state / "core.sqlite3") as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        event_table = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='publication_events'"
        ).fetchone()
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
    assert "settings_revision" in columns
    assert event_table == ("publication_events",)


def test_concurrent_workers_claim_one_archive_once(library):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store, _, _, _ = library
    enqueue(store)
    enqueue(store)
    gate = Barrier(2)

    def claim():
        with store.worker() as worker:
            gate.wait(timeout=5)
            job = worker.claim()
            gate.wait(timeout=5)
            return job

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = list(pool.map(lambda _: claim(), range(2)))
    assert sum(job is not None for job in jobs) == 1
    assert store.recover_interrupted() == 1
