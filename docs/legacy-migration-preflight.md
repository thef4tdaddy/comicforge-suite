# Legacy migration preflight (#8)

This is preparation only. Do not merge the full staged baseline #25 or enable
the replacement writer. The actual state import and integration remain blocked
by #49 (settings), #14 (ForgeSync orchestration), #15 (retention/history), and
#6 (Docker preview/rollback). No production libraries or credentials are used.

## Preserve before migration

Stop neither service nor writer until an explicitly approved maintenance window.
Create an offline copy of the legacy state directory and Compose/config (protect
credentials). Preserve:

| Legacy artefact | Destination / disposition |
| --- | --- |
| state.json files, observed/done/signature | Reobserve with Core; do not trust size/mtime as verified identity |
| pending_refresh, pending_folders, old pending_scan | Import into the future Sync outbox with explicit root/ID mapping; never mark delivered |
| metadata-backups and journal.jsonl | Preserve originals and map only provable metadata fingerprints; otherwise review |
| historical-log.json and retention-report.json | Preserve history and review with #15; retention stays off |
| notification state and deduplication | Preserve original notification records; validate keys against #31 before enabling |
| report.json and health.json | Historical diagnostics only; never interpret as current health |
| environment runtime options | Migrate through #49 preview, manually confirm roots and endpoint mappings |
| credential values and secret-file references | Transfer securely via settings/external secrets; never export to a report |

Use the read-only preflight on a **copy**:

```python
from pathlib import Path
from comicforge.migration.legacy import preview_legacy

report = preview_legacy(Path("/offline-copy/state.json"), {"SETTLE_SECONDS": "300"})
assert not report["ready_for_import"]
```

The report identifies the copied state by SHA-256, counts pending work and stale
completion hints, and proposes validated numeric settings. It deliberately omits
credential values, paths and endpoint values. It neither imports nor replays
anything. A boolean pending_scan in an old snapshot requires explicit expansion
into folder requests after root mapping. Keep unknown state items unchanged for
review. An invalid shape fails closed.

## Parity gate

Before cutover, compare sanitized or synthetic old/new fixtures covering: CV
identity grouping, ambiguous files, archive bytes and metadata rollback,
settling, retry and restart, CBR collision/interruption, mocked refresh and
folder scans, notification deduplication, and opt-in reading history restoration.
Use a standalone preview container and copied state. Validate all persisted
queues before authorizing an import. Check original dependency provenance from
#25 and current dependency licenses; real compressed/solid RAR5 compatibility
still needs validation on nonproduction copies.

## Cutover (requires separate owner approval)

1. Back up both state stores and document their schema versions; keep all errors
   and pending work. Start replacement with read-only mounts and preview jobs.
2. Compare reports against the old service, validate integration credentials and
   reconcile all ambiguous results. Ensure the replacement has no enabled
   retention or unintended destructive features.
3. Disable the old writer before granting a new writer access. Verify only one
   service owns the archive mutation locks. Review jobs before enabling writes.
4. If failures occur, stop replacement writes, preserve its state and journal,
   evaluate any published archives, and restore only against verified identities.
   Do not resume the old writer against an unreviewed newer state.

This preflight intentionally does not close #8.

## Operator CLI migration workflow

Always run the importer offline against a **copied** legacy state directory while
ComicForge is stopped (never point it at a live production Kapowarr-tagger volume):

1. **Redacted read-only preview** (does not create or modify any ComicForge state):
   ```bash
   python -m comicforge.migration preview \
     --state-file /path/to/copy/state.json \
     --env-file /path/to/copy/legacy.env \
     --discord-state /path/to/copy/discord-state.json \
     --history-file /path/to/copy/historical-log.json
   ```
2. **Backup** the target ComicForge state directory (`core.sqlite3` and `discord-state.json`)
   if it already exists.
3. **Transactional offline apply** (requires `--confirm`; forces `processing_mode=preview`,
   `remove_cbr_source=false`, and `retention.mode=off` regardless of legacy flags):
   ```bash
   python -m comicforge.migration apply \
     --state-dir /path/to/comicforge-state \
     --state-file /path/to/copy/state.json \
     --library-id comics \
     --library-root /comics \
     --kapowarr-root /kapowarr/comics \
     --kavita-root /kavita/comics \
     --kapowarr-url http://kapowarr:5656 \
     --kavita-url http://kavita:5000 \
     --env-file /path/to/copy/legacy.env \
     --discord-state /path/to/copy/discord-state.json \
     --history-file /path/to/copy/historical-log.json \
     --confirm
   ```
4. **Transfer credentials** separately via the `/settings` UI or mounted read-only secret files
   in `COMICFORGE_SECRETS_DIR` (`kapowarr_api_key`, `kavita_api_key`, `discord_webhook`,
   `webhook_token`). Plaintext credentials are never hashed into audit logs or echoed by the CLI.
5. **Rollback & limitations:** Restoring the pre-import backup of `core.sqlite3` and
   `discord-state.json` completely reverts the import. Metadata rollback inside ComicForge
   restores `ComicInfo.xml` bytes only (not original compressed archive bytes or removed CBR
   sources), and imported reading history preserves JSON sessions without synthesizing Kavita
   session timelines.
