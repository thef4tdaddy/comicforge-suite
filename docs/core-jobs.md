# Core inventory and job service

Core is filesystem-first. A caller supplies explicitly registered absolute library
roots and a separate local, persistent state directory. SQLite's versioned schema
records inventory observations, job payloads, expected file identities, attempts,
results, cancellation and review state. No integrations, network requests, automatic
write jobs, or background service are started by this module.

```python
from pathlib import Path
from comicforge.core.jobs import JobStore, JobOutcome

store = JobStore(Path("/config/core"))
store.register_library("comics", Path("/comics"))
store.scan_library("comics", settle=300, inspect=True)
# Scan again after the settle interval before enabling a write.
job = store.enqueue("comics", "Example.cbz", "metadata", {"Title": "Example"})

def preview(ctx):
    plan = ctx.plan_metadata(ctx.job.payload)
    return JobOutcome("completed", {"changes": list(plan.changes)})

# At service startup, when no worker holds the process lock:
store.recover_interrupted()
with store.worker() as worker:
    result = worker.run_one({"metadata": preview})
```

Preview is the default and never grants write authority. Write enqueue requires
`mode="write", authorized=True` and a settled, unchanged inventory entry.
ForgeTag's confirmed-write service additionally requires saved write mode and
pins the current settings revision; a changed revision is held for review before
publication.
Handlers must use Core archive transactions such as `ctx.apply_metadata(plan)`,
and use the shared `ctx.state_directory` for writer locks/backups.
A custom write handler must check `ctx.before_publish()` before mutation,
and revalidate the strong content identity with the archive primitive itself.
Handlers are trusted internal code, not arbitrary untrusted plugins.

Inventory scans do not rename or edit library files. They record new/changed
files as settling, ready after two observations, verified CBZ content when
inspection is requested, and review on validation errors. Missing paths remain
recorded. CBR entries are observed but not CBZ-verified. Fresh scans after a
write re-establish settling and verification; preview never advances a write
completion marker. Archive paths are validated against configured roots;
symlinks, overlapping roots and unsafe writes are rejected.

Multiple local worker sessions use transactional claims with one running job
per normalized archive path; archive primitives provide independent mutation
locks. Queued cancellations take effect immediately; running cancellation is
cooperative. RetryJob means a transient pre-publication failure, retried with
the Core fallback interval (five minutes), up to the configured retry limit.
After publication is possible, errors become review rather than replay.
Interrupted previews can be requeued; all interrupted writes require review.
Recovery takes an exclusive worker lock; never recover while workers are active.
Inspect stored results before manually submitting a replacement job. Low-level
claim is intended for orchestration/testing; use run_one for normal execution.
Before a trusted handler publishes, Core persists a publication intent. Verified
completion records a pending downstream refresh event; uncertain outcomes and
interrupted publication are recorded as review. Read these durable records with
`JobStore.publication_events()`; pending means delivery is requested, not that an
external scan or import has completed.

Keep the SQLite database, WAL and archive-state backups on a local durable
Linux filesystem with working POSIX locking, not a shared SMB/NFS volume.
Use SQLite's backup API or stop workers before copying state. Unknown schema
versions fail closed. No distributed worker, UI, webhook service or legacy
state importer is included.

## Legacy migration boundary

Issue #8 owns the actual import. Back up the original tagger state/outbox,
validate root mappings and schemas, preserve pending refresh keys and folders
without assuming delivery, and reobserve the library. Legacy size/mtime
records alone cannot prove a current verified write; do not convert them into
completed jobs. Any uncertain old write is a review item, not an automatic
replay. Keep original state unchanged until migration is verified.
