# Settings and first-run configuration

The Settings page is available at /settings. The backend provides a narrow
administrator-only API; no browser localStorage, cookies, or embedded credentials.
Authentication uses an automatically generated 384-bit random bearer token
stored in the private state directory as admin-token (0600). Visiting the
settings API for the first time initializes it even if the request is
unauthorized. Retrieve the token privately on the server from the state volume,
then paste it into the Settings page. Do not expose the token in commands,
logs or public networks. Use HTTPS or a trusted local tunnel; this is a
single-administrator bootstrap mechanism, not a general multi-user login.

## Deployment

COMICFORGE_STATE_DIR is the optional bootstrap state volume (default
~/.local/state/comicforge). Keep it on a local persistent filesystem;
the service restricts the state directory to owner-only access. Existing
COMICFORGE_LOG_LEVEL remains a deployment logging override. Optional
COMICFORGE_SECRETS_DIR points to pre-mounted secret files named
kapowarr_api_key, kavita_api_key, comicvine_api_key and discord_webhook.
External values override stored values and are shown as read-only. No
per-feature environment variables are required for the settings implemented here.

Credentials are stored server-side in the owner-only SQLite database; they are
not encrypted at rest. Protect the private state volume, WAL and all backups
with filesystem permissions and disk encryption where appropriate. Never copy
state or admin-token to the web root or into a bug report. Avoid exposing the
admin API on untrusted networks. Use SQLite's backup API or stop writers
before copying the database. To rotate the local token, stop the service,
remove admin-token, then restart and unlock again with the newly generated token.

## Runtime contract

The SettingsStore shares core.sqlite3 with JobStore; its component schema
and revisions evolve independently of the base job schema. Settings updates
are transactional and require the latest revision; concurrent changes return
409 rather than silently overwriting. Library registration shares the same
authoritative libraries table and rejects overlaps/symlinks or remapping of
existing roots. Library removal/remapping requires a future explicit migration
procedure to avoid orphaning jobs.

The UI supports configuring library roots, scheduling/reconciliation defaults,
worker concurrency, opt-in CBR preference, Kapowarr/Kavita endpoints, and
protected credentials for available and planned adapters. Connection tests
are explicit and operate only on saved settings; tests use mocked adapters.
No connections or archive operations occur when saving settings.

Module orchestration (#14, #15, #11 and #12) must consume the shared service
and pin applicable settings in a reviewed queued job; no background workers,
automatic archive writes or retention are enabled by this PR. Until those
modules are wired, saved preferences are not active processing. Quality
compression, retention and future module settings must be added with those
modules, not invented as fake functional controls here.

GET /api/settings returns settings, revision and credential presence only.
PUT /api/settings accepts revision, settings, and optional credential
replacements/removals (null removes). GET /api/settings/export returns the
versioned portable settings without credentials; import is staged in the UI
and uses the same validated update. API test endpoints require authorization.
Legacy configuration/state migration is coordinated by #8; never import old
destructive preferences automatically.
