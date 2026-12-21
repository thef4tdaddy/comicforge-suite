# ForgeTag metadata planning

ForgeTag accepts normalized mapping objects and owns the confirmed ComicInfo
grouping policy. It does not call Kapowarr or discover ComicVine identities.
Adapters such as `comicforge.integrations.kapowarr.KapowarrClient.get_volume`
may supply its normalized input:

```python
{
    "title": "Series title",
    "year": 2024,
    "comicvine_id": 12345,
    "issues": [
        {
            "issue_number": "1",
            "files": [{"filepath": "/library/Series/Issue 1.cbz"}],
        }
    ],
}
```

Call `comicforge.modules.tag.plan(volumes, library_root)` for a read-only list of
`FilePlan` results. A confirmed mapping produces only `Series`, `Volume`, and
`Number`: the series title includes `[CV-{comicvine_id}]` to distinguish same-name
runs, `Volume` is the run year, and `Number` retains the issue number. Existing
descriptive fields are not replaced. Unchanged files report `unchanged`; unsafe
or unsupported files, multiple-file/multiple-issue mappings, and existing
`LocalizedSeries` or `SeriesSort` grouping overrides report `review`.

The planner supports CBZ metadata planning only. CBR conversion is not performed
here. Plans inspect and hash archives through ForgeCore and do not write files.
Apply only a `proposed` result, and only after explicit authorization:

```python
result = comicforge.modules.tag.apply_plan(
    file_plan,
    library_root,
    state_directory,
    write=True,
)
```

ForgeCore revalidates the reviewed source identity and fields, writes a verified
metadata backup outside the library, and atomically publishes the archive. Keep
the state directory shared by cooperating ComicForge writers. A `WriteResult`
with `directory_synced=False` means publication occurred but directory durability
could not be confirmed; do not retry blindly. Backups preserve metadata and
content fingerprints, not original compressed archive bytes.

As in the staged metadata planner, recently changed files (less than five minutes
old) are held for review/retry. Archive safety limits and XML validation are
provided by ForgeCore.

## Kapowarr reconciliation

`KapowarrReconciler` fetches and validates the bounded Kapowarr volume snapshot
before it scans the configured Core libraries. It accepts only stable,
unambiguous mappings with confirmed Kapowarr volume, issue, and file identities.
Incomplete API responses fail the cycle without queueing partial work; unsafe,
out-of-library, multi-file, and ambiguous mappings are persisted for review.

The cycle records observations, signatures, preview job links, and outcomes in
the shared Core SQLite database. Repeated cycles reuse idempotent jobs for the
same mapping and file fingerprint. CBZ work is queued as `forgetag.preview` with
the relevant settings and mapping pinned in the job payload. CBR files are
checked for conversion eligibility and may receive a preview job, but neither
their source nor a CBZ target is changed.

The service does not start a scheduler, authorize writes, or request a Kapowarr
refresh/scan. `run_one()` claims only `forgetag.preview` jobs; other job types,
including assigned flows, remain queued for their owning worker.

## Confirmed jobs

The saved Settings page defaults to preview-only behavior. Enable write mode
before queuing confirmed automatic work. `ForgeTagJobService.enqueue_confirmed`
accepts exactly one confirmed title, run year, ComicVine ID, and issue number
for one library-relative file; Core requires a settled inventory fingerprint
and stores the current settings revision with the write job. If settings change
before publication, the job is held for review. A successful publication first
records a durable intent; after verification it becomes a pending downstream
refresh event in `JobStore.publication_events()`. Preview, no-op, failed, and
uncertain writes do not produce a completed event.

CBR conversion additionally requires its saved permission. Source removal is
disabled by default and has a separate saved permission; a verified replacement
and metadata backup are required before removal. Interrupted writes remain in
review and are not replayed automatically. `ForgeTagJobService.enqueue_rollback`
supports verified metadata-only rollback for completed CBZ metadata writes;
it restores `ComicInfo.xml` bytes only and cannot restore original compressed
archive bytes or removed CBR sources.
