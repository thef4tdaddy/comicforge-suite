# Versioned JSON processing flows (#11)

JSON is canonical. There is no visual editor and no arbitrary code execution.
The trusted application code assembles a registry of built-in Python
plugins; a flow cannot dynamically import code or override a plugin.
Unknown plugins/settings, duplicate IDs, forward/self conditions and oversized
definitions are rejected.

Example (preview by default):

```json
{
  "schema_version": 1,
  "id": "integrity",
  "version": 1,
  "steps": [
    {"id": "inspect", "plugin": "archive.inspect", "settings": {}}
  ]
}
```

```python
from pathlib import Path
from comicforge.core.jobs import JobStore
from comicforge.core.flows import FlowStore
from comicforge.modules.flow_plugins import builtins

jobs = JobStore(Path("/config/core"))
jobs.register_library("comics", Path("/comics"))
registry = builtins()
flows = FlowStore(jobs, registry)
flows.import_json(Path("integrity.json").read_text())
flows.assign("comics", "integrity", 1)
job = flows.enqueue("comics", "Example.cbz")
with jobs.worker() as worker:
    result = worker.run_one({"flow": registry.run})
```

Definitions and per-library assignments persist in component-versioned tables
in Core's existing database. Published versions are immutable; create a new
version and change the assignment for edits. Each queued job stores the full
validated flow version; it does not silently read the latest assignment.
Flow steps produce bounded structured results in the durable job result.
A condition such as {"step":"inspect","status":"completed"} tests the outcome
of an earlier step; skipped steps are recorded. Explicit on_error: continue
is available for preview only; the resulting job still requires review.
Cancellation and transient pre-publication retries delegate to JobStore;
an interrupted write requires review, never blind replay.

Built-in plugins:

- archive.inspect — read-only Core CBZ integrity and member count.
- metadata.tag — ForgeTag adapter; settings require explicit relative_path,
  title, year, comicvine_id and issue_number for the mapped archive. Reject any
  other queued path; preserve descriptive metadata and grouping safeguards.
- archive.convert_cbr — ForgeOptimize adapter; preview validates the source;
  write publishes a verified CBZ but retains the original CBR.

In v1 at most one mutation-capable step is allowed and it must be final,
including in a conditional flow. Core's queued source identity is not silently
rebased after publication. Write mode requires explicit authorization and a
settled inventory entry and uses shared archive locks; each plugin delegates
filesystem writes to Core or ForgeOptimize, never reimplements them. Failed
write-flow prerequisites stop execution. No automatic source removal, dynamic
plugin loading, job scheduler, background service or API/UI is introduced here.
Runtime defaults from #49 can be pinned in a future job enqueue integration;
the present flow plugin settings are already captured immutably.
