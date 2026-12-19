# ForgeCore scheduling primitives

Issue #27 extracts the original stable observation, fingerprint, atomic JSON,
adaptive delay and idle heartbeat logic from the owner's Kapowarr-tagger
`service.py` (source commit `d5d1287023d64ffa2afe09e3648b5b6443ffe159`,
staged reference PR #25 at
`52c7e40722664d4d7797966b7484b2572b7dfd4f69055cc4d745e6daa550371c`).
No integration or legacy application import is required.

## Internal contract for #7

- `fingerprint(path)` observes regular files without following a final symlink.
  Size and nanosecond mtime are strengthened with device, inode and ctime.
  The caller owns root/path containment and strong archive hash verification.
- `observe(current, previous, signature, now=..., settle=...)` returns
  `settling`, `ready` or `unchanged` plus the observation to persist.
  The first observation always settles, even with settle=0. A changed file,
  recent mtime or backward clock resets/extends settling. A changed work
  signature invalidates the completion cache without guessing metadata.
- `complete(observation, actual, signature, now=..., mode="write", verified=True)`
  accepts an explicitly verified post-write fingerprint. A verified no-op
  can also be recorded. Preview, failed work and review holds cannot be
  recorded as completed unless the caller falsely asserts verification.
- `SchedulerState` contains observations and `PendingWork` (opaque refresh
  keys and folders). `save_state`/ `load_state` round-trip a versioned,
  single-owner JSON snapshot with atomic replacement and fsync. Persist
  retry intent before an external action; only remove it after the caller
  confirms the expected outcome. An accepted scan request is not a scan
  completion. Corrupt or unsupported state fails closed rather than
  silently resetting completion. SQLite schema, legacy-state migration,
  retry ownership and concurrent jobs belong to #7/#8; do not point this API
  at the production legacy JSON file.
- `next_delay` preserves the old policy: before an authenticated webhook,
  poll every 300 seconds; settling or eligible retry work uses the same
  short interval; idle uses 3,600-second reconciliation. Review-blocked
  folder requests do not cause rapid retry loops. Preview does not trigger
  write retries. Reconciliation can be disabled with zero; nonzero delays
  have a 60-second floor.
- `wait_for_work` receives injected stopping, wake-wait, heartbeat and
  monotonic clock callables. It performs no integration calls or library
  polling itself. Healthy idle periods emit heartbeats at most once per
  60-second wait; failed/unhealthy cycles do not emit success heartbeats.
  Use a wake event for early exit on external signals.

This is a primitive layer, not a running scheduler. The integration layer
owns webhook authentication, scan/refresh delivery, review reporting and
migration. Core #7 owns durable job cancellation, concurrent writer
coordination and SQLite migrations. Tests use simulated time and temporary
files, not production paths or network services.
