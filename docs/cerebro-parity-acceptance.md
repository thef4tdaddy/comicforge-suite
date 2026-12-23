# Cerebro acceptance guide for ComicForge v0.1.0

Use this guide to validate ComicForge as a replacement for Kapowarr-Tagger. The [release gate (#71)](https://github.com/thef4tdaddy/comicforge-suite/issues/71) tracks the decision. Run the checks in order and mark each **Pass**, **Fail**, **Blocked**, or **Not run**. A green CI run or a successful container startup does not establish parity.

## 1. Pick the build and protect your state

For a new acceptance run, use the published alpha or the specific stable candidate under review. Keep its digest fixed throughout the run. The table below records the original staged rollout for comparison with older evidence.

| Stage | Build to test | What to keep fixed |
| --- | --- | --- |
| Reconciliation performance | The preview published from the merge of [#118](https://github.com/thef4tdaddy/comicforge-suite/pull/118), or an isolated image built from its reviewed commit | Keep #119 and #120 out of this build. Test in Preview, with retention Off and a read-only comics mount. |
| Core parity | The same build against disposable fixtures | Use independent ComicForge state, mock or test Kapowarr/Kavita endpoints and libraries, a separate Discord test channel, and a disposable writable comics mount for mutation checks. |
| UX | Introduce [#119](https://github.com/thef4tdaddy/comicforge-suite/pull/119) as the next build | Verify the shared interface, settings confirmations, startup/build identity, and channel logging. |
| Recovery | Introduce [#120](https://github.com/thef4tdaddy/comicforge-suite/pull/120) as a separate build | Verify rollback details and dismissal. Retest readiness and the warm reconciliation cycle after each update. |

Before pulling or recreating anything:

1. Record the current container image ID and the new image's digest or immutable preview tag. A passing PR build does not mean its commit is published as `:preview`. Use the workflow run to tie the published image to the precise commit you intend to test.
2. Make a consistent backup of the ComicForge `/config` volume, including its SQLite database, token, and metadata backups. Stop the writer for a filesystem copy, or use SQLite's backup API for the database. Keep an independent library backup. Treat state backups and logs as private.
3. Record the container user and mount paths. On Cerebro the host port has been `8766` and the comic path inside the container has been `/comics`. Confirm both against the current stack. Avoid changing the UID/GID or Compose project while troubleshooting.
4. Use a separate Compose project, port, config directory, and isolated or mock upstream services for write testing. A read-only comics mount protects the archive files but does not block outgoing scan requests or notifications. In a shared setup, use Preview with retention Off, disable test notifications, and leave production webhook destinations unchanged.
5. Only one application should ever write to a library. Do not run old and new taggers against the same writable comics. Leave the production deployment in place until you have accepted cutover.

From Cerebro, these commands verify identity and settings without changing the stack:

```sh
CF_CONTAINER=comicforge
CF_URL=http://localhost:8766

sudo docker inspect "$CF_CONTAINER" --format 'image={{.Config.Image}} id={{.Image}} user={{.Config.User}}'
sudo docker inspect "$CF_CONTAINER" --format '{{range .Mounts}}{{println .Destination "writable=" .RW}}{{end}}'
curl -sS "$CF_URL/api/version"; echo
curl -sS -i "$CF_URL/api/health/ready"
sudo docker logs --since 15m "$CF_CONTAINER" 2>&1
```

On builds before #119, `/api/version` may only show the package version. Use Docker image identity and the publishing workflow for the commit. With #119, compare the footer, version response, and startup log. If recreating via Compose or Portainer, use the existing stack and its mounts and explicitly pull the intended image first. See [Deployment and rollback](deployment.md).

## 2. Measure cold and warm reconciliation

In **Settings**, confirm Preview, retention Off, ForgeTag enabled, the correct library mappings, and a successful Kapowarr connection test. Keep the existing settle and polling intervals. Open **Dashboard**, and **Operations** at `/operations` for job and review detail. The latter is called **Diagnostics** after #119.

1. **Cold cycle.** Wait for the startup cycle to finish, or press **Run cycle now** once it is idle. Use the cycle start and completion in Docker logs to time it. The first pass can revalidate old or uncached archives. Do not treat the 10.6-second pre-fix startup scan as a cold archive-inspection baseline: it finished before the next cycle started the heavy work.
2. **Warm cycle.** With no new imports, edits, settings changes, or upgrades, run another cycle. If the first pass was mostly settling, allow those files to settle and complete a verification cycle before taking warm measurements. A successful wake request only means queued. Wait for the completion timestamp to advance.
3. **Compare work.** Capture start/end counters for each whole cycle and keep the same running container. `rchar` is logical reads across the process. `read_bytes` is storage reads as reported by the OS and can vary with filesystem caching. A quiet warm cycle can still do API and SQLite I/O. The expected result is substantially less archive I/O and a shorter warm cycle, not literally zero container reads.

```sh
date
sudo docker exec "$CF_CONTAINER" cat /proc/1/io
curl -sS -i "$CF_URL/api/health/ready"
sudo docker stats --no-stream "$CF_CONTAINER"
```

Repeat after completion. If the command is unavailable, record the cycle duration, readiness, and cache hit count from the logs instead. Verify the PID and container did not change between samples. Watch readiness during planning too, either by running the command periodically or by using Uptime Kuma.

| Check | Pass evidence |
| --- | --- |
| Inventory catch-up | Reconciliation covers the actual Kapowarr library. The original Cerebro reproduction had 347 volumes. Record the observed count rather than requiring exactly 347 after the library changes. |
| Actual progress | Logs or dashboard show progress through snapshot fetch, inventory, mapping, planning, and job processing as applicable. The cycle finishes. No false stalled 503 during active processing. |
| Verified no-op reuse | Settled, previously verified, unchanged comics skip full reinspection. Warm-cycle logs, when available, report cache hits. The warm cycle shows a meaningful reduction in I/O compared with archive verification. |
| Cache invalidation | In the **fixture** instance, change one mapped archive or change its mapping. After settling, confirm that item is evaluated again and unrelated verified items still skip. Restart the fixture container and confirm persisted cache/state can be reused. |
| Safety | No archive writes, deletions, or unintended integration actions during the read-only run. A real cycle failure or stall must still be visible and must not be reported as success. |

Stop this gate if progress stops, readiness falsely reports a stall, or warm runs repeatedly read the same tens of gigabytes. Save build identity, start/end counters, recent sanitized logs, and the last visible phase. Do not change timeout or poll settings to make the symptom disappear during comparison.

## 3. Run the parity matrix on disposable fixtures

Prepare copies of a valid mapped CBZ, a valid CBR, a malformed or ambiguous archive, a protected Keep item, a completed retention candidate, and an unmatched or unread item. Use the same inputs on the old and new taggers with separate state and isolated upstreams. Record actual outcomes from each. For files, record checksums before and after and inspect `ComicInfo.xml` directly. On fixtures you can use `sha256sum` and `unzip -p fixture.cbz ComicInfo.xml` from the host when those tools are installed.

| Area | Where and how to test | Expected result |
| --- | --- | --- |
| Startup, persistent Settings, permissions | Start the fixture Compose stack. Check logs and Dashboard. Unlock Settings, save library paths, restart, then reopen Settings. Verify auth-protected APIs reject requests without the admin token. | Container starts non-root with persistent state, settings survive a restart, correctly mapped files are readable, and protected controls stay locked until authenticated. |
| Legacy migration | On **copied** legacy state use [Migration preflight](legacy-migration-preflight.md). Preview, apply offline once, and verify. Record history, sessions, held legacy work, archives/backups that remain out of scope, and retention settings. Restart. | Supported legacy history survives. Verification identifies holds and differences. Legacy done markers do not force unsafe skips. Credentials and destructive preferences are separately reviewed. Production legacy state remains untouched. |
| Kapowarr and Kavita | **Settings → Integrations**. Test both connections with saved credentials and review detected identity. Confirm shared Docker network or published host port, plus library roots on both sides. On fixtures exercise a wrong key or mismatched identity. | Correct endpoints work. Wrong credentials show actionable failures. An identity mismatch blocks destructive actions. Lack of a detectable identity is visible and must not be represented as a verified match. |
| Scheduler, webhook, and polling | Add a fixture through Kapowarr with a valid inbound webhook. Watch Last run, webhook status, and job list. On isolated endpoints test invalid/no webhook and let fallback poll pick up a different fixture. | Valid webhook wakes a cycle; fallback polling catches later work. Invalid webhook does not authorize work. Settle policy still applies to a newly changing file. |
| Preview metadata and unchanged files | Run a cycle against a mapped fixture in Preview. Inspect Dashboard and jobs. Compare original checksum and `ComicInfo.xml`. Repeat with an ambiguous mapping and invalid archive. | Proposed changes or no-op are reported accurately. No archive bytes change. Ambiguous, invalid, or shared mappings are held for review without blocking unrelated comics. |
| Actual CBZ tagging | In the disposable writable stack, use **Automatic processing (write)** or **Write** with retention Off and source removal disabled. Introduce a new settled mapped CBZ. Compare `ComicInfo.xml`, image entries, and the job result. | The eligible job runs automatically. Correct mapped grouping fields change, unrelated metadata and image content are retained, a backup is recorded, and the job reports success only after verified publication. |
| Rollback and stale work | From Operations/Diagnostics, pick the completed fixture write and select **Rollback metadata**. Check the source and backup details, confirm, and compare `ComicInfo.xml` against the saved original. Separately change a disposable archive after a write and attempt rollback. | Verified rollback restores original metadata only. It does not restore compressed archive bytes or a removed CBR. Stale source or backup mismatch is rejected or held without overwriting new content. Retry of recoverable jobs schedules fresh work; uncertain publication is not blindly replayed. |
| CBR conversion and source removal | Convert one fixture with **Convert CBR** enabled and **Remove CBR source** disabled. Compare page count, order and content with the source. Use another disposable CBR to test explicitly enabled source removal and a failed conversion. | Verified CBZ has the expected pages and metadata; source stays by default. Opt-in removal happens only after successful verification. Failed conversion retains the source and does not publish a misleading success. |
| Kapowarr refresh and Kavita folder scan | After a verified write, inspect **External refreshes & scans**, then confirm the target volume/folder in the test upstream. Simulate a temporary API failure, restore service, retry and restart to check durability. | Correct refresh and scan intent is persisted and retried. `accepted` means HTTP acceptance; confirm actual scan/import separately in the upstream UI. Delivery state does not disappear after restart. |
| Discord | Test saved notification settings, then trigger a fixture write and delivery event. Compare preview and write messages, and repeat an unchanged cycle. | Test message arrives. Actual events report the right outcome without leaking secrets or claiming writes in Preview; unchanged cycles do not send duplicate notices. |
| Retention and Keep list | Follow [ForgeAudit](forgeaudit.md). Use a test Keep list and completed fixture with an eligible age. Preview first. Include a protected, unread, ambiguous, and identity-mismatched case. Only then test retention Write with a disposable eligible comic and inspect the deletion cap. | No deletion in Preview. Only the eligible, revalidated fixture can proceed with explicitly enabled retention. Keep items, unread items, uncertain mappings, and mismatched identities remain protected. Incomplete or failed upstream calls do not get reported as successful deletion. |
| Historical restoration | Verify the imported fixture history, then reimport an exact matching fixture into the test library. Compare against a changed file or mismatched issue/account. | Only the supported exact match can restore completion. Historical sessions remain available as documented; do not expect recreated Kavita timelines, ratings, or bookmarks. |
| Restart and failure recovery | Restart the fixture container with queued jobs or delivery retries; simulate interruption with a disposable archive. Check UI before and after waking a new cycle. | Pending work is retained. Interrupted writes with uncertain outcomes are reviewed rather than being presented as complete. There is no duplicate write or scan from an already confirmed outcome. |
| Monitoring | Set Uptime Kuma to monitor `/api/health/ready` as documented in [Monitoring](monitoring-uptime-kuma.md). Check liveness separately. Test a normal cycle, configured idle, intentional disable, and a controlled failure using test endpoints. | Healthy or intentionally disabled readiness returns HTTP 200 where applicable. A genuine failed or stalled cycle returns 503. The process can remain live while not ready. Logs and Operations provide the reason. |

## 4. Verify the shared UX and recovery controls

- **#119, UX and logs.** Check Dashboard → Diagnostics → Settings for the same header, footer, body width, headings, and responsive layout. Compare footer and startup version/commit; verify all Settings sections retain unsaved edits until saved or locked. Preview-to-Write and non-destructive conversion save normally. New source removal or retention deletion requires confirmation. Lock should clear authenticated views and discard staged values. Preview logs include debug details, stable defaults are concise, and failures remain visible. Confirm channel policy in CI without publishing a stable build just to test the log level. Repeat §2 warm-cache readings and one clean fixture write.
- **#120, cleanup and recovery.** In the fixture instance create/reproduce failed and review deliveries plus an accepted or eligible delivery. Select and dismiss the former. The accepted/eligible item remains untouched. Dismissed items remain in history with timestamps, leave active warning counts, cannot be retried, and remain dismissed after restart. Check rollback confirmation details and repeat one metadata rollback on a disposable file. A retried old delivery that is still eligible cannot be dismissed until it is held or failed.

## 5. Alpha acceptance evidence

The published GitHub tag `v0.1.0-alpha` and GHCR tag `0.1.0-alpha` resolve to source revision `a91c7495e3289a613c2186dc30a3343b24c6c7dc7c9a839127c29dcf58e137a9`. The [release workflow](https://github.com/thef4tdaddy/comicforge-suite/actions/runs/50704118304) verified OCI index digest `sha256:1561c98575643d5414482259f0a95a77a75ffd70612316e26775ab5fb52b9c28`, scanned the platform images, and smoke-tested health, build identity and the static UI for amd64 and arm64. It published the prerelease and revision tags.

| Area | Verified evidence | Still to record |
| --- | --- | --- |
| Legacy behavior and migration | The staged [legacy reference (#25)](https://github.com/thef4tdaddy/comicforge-suite/pull/25) passed 67 tests. The tagged alpha passed 324 tests across backend and release tooling, including real legacy schema, import verification and in-place upgrade fixtures. | Confirm the operator can locate a consistent backup and restore its copied state with the matching rollback image. |
| Reconciliation | The tagged alpha passed cold-to-warm cache, invalidation, large-snapshot and no-false-stall test fixtures. Cerebro completed the observed 347-volume integration-preview cycle. | Capture a same-digest cold/warm pair with whole-cycle duration and I/O if the previous samples cannot be tied to the candidate. |
| Incoming processing | Cerebro operator reports confirmed automatic tagging, Discord notifications, and normal incoming comics appearing correctly in Kavita. An earlier grouping change needed a manual scan and is tracked separately in [#135](https://github.com/thef4tdaddy/comicforge-suite/issues/135). The alpha includes the grouping refresh fix from [#136](https://github.com/thef4tdaddy/comicforge-suite/pull/136). | Record the currently tested revision or digest and one tagged-file result with a verified downstream refresh. |
| Retention and restart | The tagged app factory passed fixtures for normal mapping-provider wiring, Off/Preview safety, explicit Write, Keep and identity gates, uncertain deletion, and exact reimport after app restart. Upstreams were simulated and files were disposable. | Exercise the isolated Compose scenario with disposable upstreams for the candidate. Record the Keep item, retained Preview checksum, verified Write result, and post-restart state. |
| UI and health | Operator reported working password sign-in and HTTP 200 readiness during planning. CI verified static UI and health routes on both architectures; alpha fixtures exercised degraded and failed readiness, webhook fallback, and retry. | Record a candidate-specific Dashboard/Settings/Diagnostics pass and the intended Uptime Kuma behavior through recovery. |

Keep acceptance in [#71](https://github.com/thef4tdaddy/comicforge-suite/issues/71). A test result tied to the alpha is baseline evidence for a later build. Recheck behavior changed by the stable candidate.

## 6. Decide whether parity is achieved

Record the evidence for each test:

| Build tag, digest, commit | Check | Result | Expected vs. observed | Evidence or issue |
| --- | --- | --- | --- | --- |
| | | Pass / Fail / Blocked / Not run | | Sanitized logs, screenshot, checksum comparison, or Actions run |

Parity requires the baseline workflows used by Kapowarr-Tagger to pass against isolated fixtures with comparable outcomes, plus persistent UI Settings and actionable operational status. Record the published preview build, AMD64/ARM64 container validation, license/provenance review, and any accepted differences in #71. Future compression, CBL, additional integrations, MCP, and workers are outside this release gate.

If any core workflow fails, leave its row open with reproduction details. A rollback of the application means restoring the previous immutable image and, if necessary, its matching consistent config/state backup. This does not undo changes to the comic library or upstream services. Restore those separately from their own backups when required. Keep production cutover and stable promotion as explicit operator decisions after acceptance.
