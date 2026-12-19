"""Integration-neutral observation, retry and idle scheduling.

Extracted from the owner's Kapowarr-tagger service.py (draft #25).
Durable job orchestration and SQLite migrations belong to issue #7.
"""

from __future__ import annotations

import json
import math
import os
import stat
import tempfile
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

Mode = Literal["preview", "write"]
WorkStatus = Literal["settling", "ready", "unchanged", "review", "failed", "completed"]


@dataclass(frozen=True)
class Fingerprint:
    size: int
    mtime_ns: int
    device: int
    inode: int
    ctime_ns: int

    def __post_init__(self) -> None:
        if any(type(value) is not int for value in asdict(self).values()) or self.size < 0:
            raise ValueError("Invalid file fingerprint")


def fingerprint(path: Path) -> Fingerprint:
    """Legacy size/mtime observation, strengthened with non-followed identity."""
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Observation requires a regular non-symlink file")
    return Fingerprint(info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino, info.st_ctime_ns)


def identity(value: str | Path) -> str:
    return unicodedata.normalize("NFC", str(value))


@dataclass(frozen=True)
class Observation:
    observed: Fingerprint
    first_seen: float
    done: Fingerprint | None = None
    signature: str | None = None

    def __post_init__(self) -> None:
        if type(self.first_seen) not in (int, float) or not math.isfinite(self.first_seen):
            raise ValueError("Invalid observation time")
        if self.done is not None and self.done != self.observed:
            raise ValueError("Completed fingerprint must match observation")
        if (self.done is None) != (self.signature is None):
            raise ValueError("Completion fingerprint and work signature must be paired")
        if self.signature is not None and (
            not isinstance(self.signature, str) or not self.signature
        ):
            raise ValueError("Invalid completion signature")


@dataclass(frozen=True)
class Decision:
    status: WorkStatus
    observation: Observation


def observe(
    current: Fingerprint,
    previous: Observation | None,
    signature: str,
    *,
    now: float,
    settle: float = 300,
) -> Decision:
    """New/changed files always require a second observation, even with settle=0."""
    if (
        not math.isfinite(now)
        or not math.isfinite(settle)
        or settle < 0
        or not isinstance(signature, str)
        or not signature
    ):
        raise ValueError("Invalid timing or signature")
    if previous is None or previous.observed != current or now < previous.first_seen:
        return Decision("settling", Observation(current, now))
    if now - previous.first_seen < settle or now - current.mtime_ns / 1e9 < settle:
        return Decision("settling", previous)
    if previous.done == current and previous.signature == signature:
        return Decision("unchanged", previous)
    return Decision("ready", previous)


def complete(
    observation: Observation,
    actual: Fingerprint,
    signature: str,
    *,
    now: float,
    mode: Mode = "preview",
    verified: bool = False,
) -> Observation:
    """Record only explicitly verified write-mode work, including verified no-ops.

    A successful atomic writer may supply its changed, verified post-write fingerprint.
    Preview must never advance the completion cache.
    """
    if mode != "write" or verified is not True:
        raise PermissionError("Completion requires verified write-mode work")
    if not math.isfinite(now) or now < observation.first_seen:
        raise ValueError("Invalid completion time")
    first_seen = observation.first_seen if actual == observation.observed else now
    return Observation(actual, first_seen, actual, signature)


def atomic_json(path: Path, data: object) -> None:
    """Same-directory replacement of a small snapshot; one owner per state file."""
    fd, name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


def _fingerprint(data: object) -> Fingerprint:
    if not isinstance(data, dict):
        raise ValueError("Invalid persisted fingerprint")
    try:
        return Fingerprint(**data)
    except TypeError as exc:
        raise ValueError("Invalid persisted fingerprint") from exc


@dataclass(frozen=True)
class PendingWork:
    """Opaque retry keys and folders; integrations own delivery and acknowledgements."""

    refresh_keys: tuple[str, ...] = ()
    folders: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for values in (self.refresh_keys, self.folders):
            if (
                not isinstance(values, tuple)
                or any(not isinstance(value, str) or not value for value in values)
                or len(set(values)) != len(values)
            ):
                raise ValueError("Invalid pending work keys")


@dataclass(frozen=True)
class SchedulerState:
    observations: Mapping[str, Observation] = field(default_factory=dict)
    pending: PendingWork = field(default_factory=PendingWork)


def save_state(path: Path, state: SchedulerState) -> None:
    atomic_json(
        path,
        {
            "schema": 1,
            "files": {key: asdict(value) for key, value in state.observations.items()},
            "pending": asdict(state.pending),
        },
    )


def load_state(path: Path, *, max_bytes: int = 32 * 1024**2) -> SchedulerState:
    """Only valid versioned snapshots restore completion; old formats are not trusted."""
    if path.is_symlink():
        raise ValueError("Unsafe observation state")
    if not path.exists():
        return SchedulerState()
    if path.stat().st_size > max_bytes:
        raise ValueError("Oversized observation state")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("schema") != 1
        or not isinstance(data.get("files"), dict)
    ):
        raise ValueError("Unsupported observation state; migration required")
    pending = data.get("pending")
    if (
        not isinstance(pending, dict)
        or set(pending) != {"refresh_keys", "folders"}
        or any(not isinstance(value, list) for value in pending.values())
    ):
        raise ValueError("Invalid pending work state")
    work = PendingWork(tuple(pending["refresh_keys"]), tuple(pending["folders"]))
    result = {}
    for key, value in data["files"].items():
        if not isinstance(value, dict) or set(value) != {
            "observed",
            "first_seen",
            "done",
            "signature",
        }:
            raise ValueError("Invalid observation state")
        result[key] = Observation(
            _fingerprint(value["observed"]),
            value["first_seen"],
            _fingerprint(value["done"]) if value["done"] is not None else None,
            value["signature"],
        )
    return SchedulerState(result, work)


@dataclass(frozen=True)
class WorkReport:
    file: Path
    status: WorkStatus


def next_delay(
    webhook_seen: bool,
    report: Sequence[WorkReport],
    pending: PendingWork,
    mode: Mode,
    *,
    failed: bool = False,
    poll: float = 300,
    settle: float = 300,
    reconcile: float = 3600,
) -> float | None:
    """Legacy fallback/settling/retry/idle policy, with optional idle reconciliation."""
    if mode not in ("preview", "write") or any(
        not math.isfinite(n) or n < 0 for n in (poll, settle, reconcile)
    ):
        raise ValueError("Invalid scheduling policy")
    if failed or not webhook_seen or any(row.status == "failed" for row in report):
        return max(60, poll)
    if any(row.status == "settling" for row in report):
        return max(60, settle)
    blocked = {str(row.file.parent) for row in report if row.status == "review"}
    if mode == "write" and (
        pending.refresh_keys or any(folder not in blocked for folder in pending.folders)
    ):
        return max(60, poll)
    return max(60, reconcile) if reconcile > 0 else None


def wait_for_work(
    delay: float | None,
    *,
    stopping: Callable[[], bool],
    wait: Callable[[float], bool],
    heartbeat: Callable[[], None],
    healthy: bool = True,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Idle heartbeat and wakeable wait; never polls libraries or integrations."""
    if delay is not None and (not math.isfinite(delay) or delay < 0):
        raise ValueError("Invalid wait delay")
    deadline = None if delay is None else monotonic() + delay
    while not stopping():
        if healthy:
            heartbeat()
        remaining = 60 if deadline is None else min(60, max(0, deadline - monotonic()))
        if remaining <= 0 or wait(remaining):
            return
