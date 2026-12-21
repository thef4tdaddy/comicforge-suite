"""Versioned JSON flows, backed by Core job ownership and immutable queue snapshots."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from comicforge.core.jobs import CancelledJob, Job, JobContext, JobOutcome, JobStore, RetryJob

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")]
StepStatus = Literal["completed", "skipped", "failed"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Condition(StrictModel):
    step: Identifier
    status: StepStatus


class Step(StrictModel):
    id: Identifier
    plugin: Identifier
    settings: dict[str, Any] = Field(default_factory=dict)
    when: Condition | None = None
    on_error: Literal["stop", "continue"] = "stop"


class Flow(StrictModel):
    schema_version: Literal[1] = 1
    id: Identifier
    version: Annotated[int, Field(ge=1, le=2147483647)]
    steps: Annotated[list[Step], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def ordered_conditions(self):
        seen: set[str] = set()
        for step in self.steps:
            if step.id in seen or (step.when and step.when.step not in seen):
                raise ValueError("Duplicate step or condition does not reference an earlier step")
            seen.add(step.id)
        return self


@dataclass(frozen=True)
class Plugin:
    schema: type[BaseModel]
    execute: Callable[[JobContext, BaseModel], dict[str, Any]]
    mutates: bool = False


class Registry:
    """Only trusted Python built-ins registered by application code; no dynamic imports."""

    def __init__(self, plugins: Mapping[str, Plugin]):
        self.plugins = dict(plugins)

    def validate(self, flow: Flow) -> None:
        for i, step in enumerate(flow.steps):
            plugin = self.plugins.get(step.plugin)
            if plugin is None:
                raise ValueError("Unknown flow plugin")
            plugin.schema.model_validate(step.settings)
            # v1 cannot update a queued source identity after successful publication.
            # Enforce at most one mutation-capable plugin and it must be last.
            if plugin.mutates and i != len(flow.steps) - 1:
                raise ValueError("A mutation-capable plugin must be the final step")

    def run(self, context: JobContext) -> JobOutcome:
        flow = Flow.model_validate(context.job.payload["flow"])
        self.validate(flow)
        log: list[dict[str, Any]] = []
        statuses: dict[str, StepStatus] = {}
        failed = False
        for step in flow.steps:
            context.safe_point()
            plugin = self.plugins[step.plugin]
            if step.when and statuses.get(step.when.step) != step.when.status:
                statuses[step.id] = "skipped"
                log.append({"step": step.id, "status": "skipped"})
                continue
            # Never allow the continuation of a write flow after a failed prerequisite.
            if failed and context.job.mode == "write":
                break
            try:
                result = plugin.execute(context, plugin.schema.model_validate(step.settings))
                if not isinstance(result, dict):
                    raise ValueError("Invalid plugin outcome")
                encoded = json.dumps(result, allow_nan=False)
                if len(encoded.encode()) > 1024:
                    raise ValueError("Step result exceeds limit")
                statuses[step.id] = "completed"
                log.append({"step": step.id, "status": "completed", "result": result})
            except (CancelledJob, RetryJob):
                raise
            except Exception:
                failed = True
                statuses[step.id] = "failed"
                log.append({"step": step.id, "status": "failed", "error": "plugin_failed"})
                if step.on_error == "stop" or context.publishing or context.job.mode == "write":
                    break
        return JobOutcome(
            "review" if failed else "completed",
            {"flow": flow.id, "version": flow.version, "steps": log},
        )


class FlowStore:
    def __init__(self, jobs: JobStore, registry: Registry):
        self.jobs = jobs
        self.registry = registry
        with jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS flow_schema (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL
            )""")
            db.execute("INSERT OR IGNORE INTO flow_schema VALUES (1,1)")
            if db.execute("SELECT version FROM flow_schema").fetchone()[0] != 1:
                raise ValueError("Unknown flow schema")
            db.execute("""CREATE TABLE IF NOT EXISTS flows (
                id TEXT NOT NULL, version INTEGER NOT NULL, definition TEXT NOT NULL,
                PRIMARY KEY(id,version)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS flow_assignments (
                library_id TEXT PRIMARY KEY REFERENCES libraries(id),
                flow_id TEXT NOT NULL, version INTEGER NOT NULL,
                FOREIGN KEY(flow_id,version) REFERENCES flows(id,version)
            )""")

    def save(self, flow: Flow) -> Flow:
        self.registry.validate(flow)
        data = json.dumps(flow.model_dump(mode="json"), allow_nan=False, sort_keys=True)
        if len(data.encode()) > 32 * 1024:
            raise ValueError("Flow definition too large")
        with self.jobs._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT definition FROM flows WHERE id=? AND version=?", (flow.id, flow.version)
            ).fetchone()
            if row:
                if row[0] != data:
                    raise ValueError("Existing flow versions are immutable")
            else:
                db.execute("INSERT INTO flows VALUES (?,?,?)", (flow.id, flow.version, data))
        return flow

    def import_json(self, raw: str) -> Flow:
        if len(raw.encode()) > 32 * 1024:
            raise ValueError("Flow definition too large")
        return self.save(Flow.model_validate_json(raw))

    def get(self, flow_id: str, version: int) -> Flow:
        with self.jobs._connect() as db:
            row = db.execute(
                "SELECT definition FROM flows WHERE id=? AND version=?", (flow_id, version)
            ).fetchone()
        if row is None:
            raise KeyError("Unknown flow version")
        return Flow.model_validate_json(row[0])

    def export_json(self, flow_id: str, version: int) -> str:
        return self.get(flow_id, version).model_dump_json(indent=2)

    def assign(self, library_id: str, flow_id: str, version: int) -> None:
        self.jobs.library_root(library_id)
        self.get(flow_id, version)
        with self.jobs._connect() as db:
            db.execute(
                """INSERT INTO flow_assignments VALUES (?,?,?)
                ON CONFLICT(library_id) DO UPDATE SET flow_id=excluded.flow_id,
                version=excluded.version""",
                (library_id, flow_id, version),
            )

    def enqueue(
        self,
        library_id: str,
        relative_path: str,
        *,
        mode: Literal["preview", "write"] = "preview",
        authorized: bool = False,
        max_attempts: int = 3,
    ) -> Job:
        with self.jobs._connect() as db:
            row = db.execute(
                """SELECT flows.definition FROM flow_assignments
                JOIN flows ON flow_assignments.flow_id=flows.id
                AND flow_assignments.version=flows.version WHERE library_id=?""",
                (library_id,),
            ).fetchone()
        if row is None:
            raise ValueError("Library has no assigned flow")
        flow = Flow.model_validate_json(row[0])
        self.registry.validate(flow)
        return self.jobs.enqueue(
            library_id,
            relative_path,
            "flow",
            {"flow": flow.model_dump(mode="json")},
            mode=mode,
            authorized=authorized,
            max_attempts=max_attempts,
        )
