from pathlib import Path
from unittest.mock import Mock

import pytest

from comicforge.core.scheduling import (
    Fingerprint,
    Observation,
    PendingWork,
    SchedulerState,
    WorkReport,
    atomic_json,
    complete,
    fingerprint,
    identity,
    load_state,
    next_delay,
    observe,
    save_state,
    wait_for_work,
)


def test_legacy_poll_and_idle():
    assert next_delay(False, [], PendingWork(), "write") == 300
    assert (
        next_delay(True, [WorkReport(Path("/comics/a/x.cbz"), "unchanged")], PendingWork(), "write")
        == 3600
    )


def test_legacy_settling_followup():
    assert (
        next_delay(True, [WorkReport(Path("/comics/a/x.cbz"), "settling")], PendingWork(), "write")
        == 300
    )


def test_legacy_retries_and_review():
    for pending in (PendingWork(refresh_keys=("1",)), PendingWork(folders=("/comics/a",))):
        assert next_delay(True, [], pending, "write") == 300
    assert next_delay(True, [], PendingWork(), "write", failed=True) == 300
    assert (
        next_delay(
            True,
            [WorkReport(Path("/comics/a/x.cbr"), "review")],
            PendingWork(folders=("/comics/a",)),
            "write",
        )
        == 3600
    )
    assert next_delay(True, [], PendingWork(refresh_keys=("1",)), "preview") == 3600
    assert next_delay(True, [], PendingWork(), "write", reconcile=7200) == 7200
    assert next_delay(True, [], PendingWork(), "write", reconcile=1) == 60
    assert next_delay(True, [], PendingWork(), "write", reconcile=0) is None


def test_stable_observation_and_restart(tmp_path):
    path = tmp_path / "state.json"
    current = Fingerprint(100, 0, 1, 2, 0)
    initial = observe(current, None, "v1", now=1000)
    assert initial.status == "settling"
    assert observe(current, initial.observation, "v1", now=1100).status == "settling"
    assert observe(current, initial.observation, "v1", now=1300).status == "ready"
    done = complete(initial.observation, current, "v1", now=1300, mode="write", verified=True)
    save_state(path, SchedulerState({"book": done}, PendingWork(refresh_keys=("1",))))
    loaded_state = load_state(path)
    assert loaded_state.pending.refresh_keys == ("1",)
    loaded = loaded_state.observations["book"]
    assert loaded == done
    assert observe(current, loaded, "v1", now=1400).status == "unchanged"
    assert observe(current, loaded, "v2", now=1400).status == "ready"


def test_source_change_resets_and_preview_cannot_complete():
    a = Fingerprint(100, 0, 1, 2, 1)
    initial = observe(a, None, "sig", now=10, settle=0)
    assert initial.status == "settling"
    ready = observe(a, initial.observation, "sig", now=10, settle=0)
    assert ready.status == "ready"
    with pytest.raises(PermissionError):
        complete(ready.observation, a, "sig", now=11)
    done = complete(ready.observation, a, "sig", now=11, mode="write", verified=True)
    b = Fingerprint(100, 0, 1, 3, 2)
    changed = observe(b, done, "sig", now=12, settle=0)
    assert changed.status == "settling"
    assert changed.observation.done is None


def test_recent_mtime_and_clock_regression():
    current = Fingerprint(10, 990_000_000_000, 1, 2, 1)
    prior = Observation(current, 500)
    assert observe(current, prior, "sig", now=1000).status == "settling"
    regressed = observe(current, prior, "sig", now=400)
    assert regressed.status == "settling"
    assert regressed.observation.first_seen == 400


def test_atomic_failed_save_retains_old_snapshot(tmp_path):
    path = tmp_path / "state.json"
    atomic_json(path, {"old": True})
    with pytest.raises(TypeError):
        atomic_json(path, {"bad": object()})
    assert path.read_text() == '{\n  "old": true\n}'
    assert list(tmp_path.iterdir()) == [path]


def test_bad_state_does_not_silently_mark_complete(tmp_path):
    path = tmp_path / "state.json"
    assert load_state(path) == SchedulerState()
    atomic_json(path, {"files": {}})
    with pytest.raises(ValueError, match="migration"):
        load_state(path)
    atomic_json(path, {"schema": 1, "files": {"book": {"bad": 1}}})
    with pytest.raises(ValueError):
        load_state(path)


def test_fingerprint_symlink_and_normalization(tmp_path):
    path = tmp_path / "book.cbz"
    path.write_bytes(b"data")
    assert fingerprint(path).size == 4
    symlink = tmp_path / "link.cbz"
    symlink.symlink_to(path)
    with pytest.raises(ValueError, match="symlink"):
        fingerprint(symlink)
    assert identity("e\u0301") == identity("é")


def test_idle_heartbeat_and_webhook_wake():
    clock = [0.0]
    beats = []
    waits = []

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        return len(waits) == 2

    wait_for_work(
        350,
        stopping=lambda: False,
        wait=wait,
        heartbeat=lambda: beats.append(clock[0]),
        monotonic=lambda: clock[0],
    )
    assert beats == [0, 60]
    assert waits == [60, 60]


def test_unhealthy_idle_does_not_claim_health():
    beat = Mock()
    wait_for_work(
        None,
        stopping=lambda: False,
        wait=lambda _: True,
        heartbeat=beat,
        healthy=False,
        monotonic=lambda: 0,
    )
    beat.assert_not_called()


def test_idle_deadline_no_polling():
    clock = [0.0]
    durations = []

    def wait(seconds):
        durations.append(seconds)
        clock[0] += seconds
        return False

    wait_for_work(
        65, stopping=lambda: False, wait=wait, heartbeat=lambda: None, monotonic=lambda: clock[0]
    )
    assert durations == [60, 5]


def test_pending_state_survives_and_review_pauses_only_affected_folder(tmp_path):
    path = tmp_path / "state.json"
    state = SchedulerState(pending=PendingWork(folders=("comics/a", "comics/b")))
    save_state(path, state)
    recovered = load_state(path)
    report = [WorkReport(Path("comics/a/one.cbz"), "review")]
    assert next_delay(True, report, recovered.pending, "write") == 300
    save_state(path, SchedulerState(pending=PendingWork(folders=("comics/a",))))
    assert next_delay(True, report, load_state(path).pending, "write") == 3600


def test_verified_replacement_can_record_new_identity():
    before = Fingerprint(100, 0, 1, 2, 1)
    after = Fingerprint(101, 0, 1, 3, 2)
    first = Observation(before, 10)
    done = complete(first, after, "signature", now=11, mode="write", verified=True)
    assert done.done == after
    assert observe(after, done, "signature", now=11, settle=0).status == "unchanged"
