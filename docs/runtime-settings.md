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
kapowarr_api_key, kavita_api_key, comicvine_api_key, discord_webhook and
webhook_token.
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

Each library keeps its local ComicForge root and optional absolute Kapowarr and
Kavita roots. Translation is relative to the configured library root and rejects
paths outside it. Roots for different libraries in the same path namespace may
not overlap. Kapowarr volume filters are optional. Reconciliation may be disabled
with a null interval. Polling, settling, concurrency and module enablement are
saved defaults; they do not start background processing.

The settings contract persists preview/write preference, CBR conversion and
source removal as separate options, Discord enablement, server-side webhook
token secret, module flags, and retention mode/age (off/preview/write;
retention defaults to off). Source removal requires CBR
conversion to be enabled. These preferences are not an execution mechanism:
no automatic processing, live library writes, notifications, or retention runs
are started by saving settings. Every write job still requires explicit
authorization. Retention remains unimplemented and off by default.

`SettingsStore.cycle_snapshot()` reads a settings revision and its server-side
credentials together for a processing cycle. `SettingsStore.enqueue()` pins
the nonsecret settings, revision, library root and confirmed identities to a
queued job; it never places credentials in job data. If a pinned write job is
claimed or reaches publication after the settings revision changes, it moves to
review instead of using changed endpoints, credentials or identities.

The UI distinguishes saved settings from staged edits. Connection tests are
explicit and operate only on saved settings. Credential replacement/removal is
staged and secrets are never returned; exports omit credentials. Imported
configuration is staged in preview mode with source removal and retention
disabled, regardless of the imported values. ComicVine and Discord credentials
can be stored, but service connection tests are unavailable until their
adapters are implemented.

GET /api/settings returns settings, revision and credential presence only.
PUT /api/settings accepts revision, settings, and optional credential
replacements/removals (null removes). GET /api/settings/export returns the
versioned portable settings without credentials; import is staged in the UI
and uses the same validated update. API test endpoints require authorization.
The minimal Compose deployment uses only deployment/bootstrap options such as
the persistent state and library mount locations. Runtime feature settings
belong in the Settings page rather than mandatory per-feature environment
variables. Legacy configuration/state migration is coordinated by #8; never
import old destructive preferences automatically.
