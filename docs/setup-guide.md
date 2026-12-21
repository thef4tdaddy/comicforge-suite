# ComicForge Installation & Setup Guide

This guide walks through deploying ComicForge with Docker Compose, unlocking the local admin UI, mapping library paths across containers, configuring optional integrations (Kapowarr, Kavita, ComicVine, Discord, inbound webhooks), progressing safely from preview mode to live writes, and setting up health monitoring.

> [!NOTE]
> ComicForge is currently in **`v0.1.0` preview** (`ghcr.io/thef4tdaddy/comicforge-suite:preview`, published from `develop`). It defaults to **preview mode**, mounts your library **read-only** (`/library:ro`), and keeps **retention off** until you explicitly opt in. See [Container Deployment](deployment.md) for release channels, backups, and rollback procedures.

---

For an ordered test plan before replacing Kapowarr-Tagger, see the [Cerebro parity acceptance guide](cerebro-parity-acceptance.md).

## 1. Docker & Docker Compose Quickstart

ComicForge ships as a single multi-architecture container (`linux/amd64` and `linux/arm64`) that serves both the Svelte web UI and the FastAPI backend on port `8000`.

### Default `compose.yaml`

The repository includes a minimal [compose.yaml](../compose.yaml):

```yaml
services:
  comicforge:
    image: ghcr.io/thef4tdaddy/comicforge-suite:${COMICFORGE_TAG:-preview}
    restart: unless-stopped
    user: "${PUID:-10001}:${PGID:-10001}"
    ports:
      - "${COMICFORGE_PORT:-8000}:8000"
    volumes:
      - "${COMICFORGE_CONFIG_DIR:-./config}:/config"
      - "${COMICFORGE_LIBRARY_DIR:-./library}:/library:ro"
```

### Container environment variables

| Variable | Default in image | Purpose |
| --- | --- | --- |
| `COMICFORGE_STATE_DIR` | `/config/core` | Persistent state directory containing `core.sqlite3` and `admin-token`. |
| `COMICFORGE_SECRETS_DIR` | *(unset)* | Optional directory of pre-mounted secret files (`kapowarr_api_key`, `kavita_api_key`, `comicvine_api_key`, `discord_webhook`, `webhook_token`) that override UI-stored credentials as read-only. |
| `COMICFORGE_LOG_LEVEL` | `INFO` | Optional deployment logging override. |

No per-feature environment variables are required; runtime configuration is managed in `/settings`.

### Persistent `/config` storage and permissions (`10001:10001`)

The container runs as non-root UID/GID `10001:10001` by default, and enforces owner-only (`0700`) permissions on `COMICFORGE_STATE_DIR` (`/config/core`).

1. Keep `./config` on a **local durable filesystem** with working POSIX file locking. **Do not place SQLite state on SMB/NFS shares.**
2. Create the host directories and set ownership before starting Compose:

```sh
mkdir -p config library
sudo chown 10001:10001 config
```

On a NAS (such as Synology `1026:100`, Unraid `99:100`, or Linux `1000:1000`) where your media stack already runs under an existing service account, set Docker's `user: "${PUID:-10001}:${PGID:-10001}"` to match that existing account rather than the default container UID/GID `10001:10001`. Because ComicForge enforces strict owner checks on `COMICFORGE_STATE_DIR` (`/config/core`), the host `config` directory **must** be owned by that exact `PUID:PGID` (and when switching an existing `/config` volume to another UID/GID, run `chown -R "$PUID:$PGID" config` before restarting):

```sh
export PUID=1000 PGID=1000
mkdir -p config library
sudo chown -R "$PUID:$PGID" config
sudo chmod 700 config
sudo chmod a+rX library
```

3. Pull and start ComicForge:

```sh
docker compose pull
docker compose up -d
```

4. Open `http://<your-host-or-nas>:8000` in your browser. The home page checks `/api/health/ready` and `/api/version` and reports **Connected** when ready.

### Shared Docker networks

If Kapowarr and Kavita run in Docker on the same host, attach ComicForge to the same external Docker network so services can communicate by container/service name (for example `http://kapowarr:5656`, `http://kavita:5000`, and `http://comicforge:8000`) without exposing internal ports publicly:

```yaml
services:
  comicforge:
    image: ghcr.io/thef4tdaddy/comicforge-suite:${COMICFORGE_TAG:-preview}
    restart: unless-stopped
    user: "${PUID:-10001}:${PGID:-10001}"
    ports:
      - "${COMICFORGE_PORT:-8000}:8000"
    volumes:
      - "${COMICFORGE_CONFIG_DIR:-./config}:/config"
      - "${COMICFORGE_LIBRARY_DIR:-./library}:/library:ro"
    networks:
      - media-net

networks:
  media-net:
    external: true
```

---

## 2. Set up the administrator account

Open ComicForge in your browser. On an existing installation, the local admin token
links the new username and password to the existing settings and migrated state.
Read it locally with:

```sh
sudo docker exec comicforge cat /config/core/admin-token
```

Enter the token once, then choose a username and a new password of at least 12
characters. ComicForge supports one administrator. You can sign in with the
username and password after enrollment, including after restart. **Remember me**
keeps the browser session for up to 30 days; otherwise it is a browser session
cookie with a 12-hour server-side expiry. Use HTTPS for remote access and
configure your trusted reverse proxy so the app sees the HTTPS request scheme.

The legacy token stops working as an API bearer credential once enrollment
succeeds. Before enrolling, identify any scripts using that token. In **Settings
→ Administrator account**, create a separate API key for each script, save it
when it is shown, and use it as `Authorization: Bearer <key>`. API keys grant
administrator access. Revoke a key from the same screen when it is no longer
needed. Health monitoring endpoints remain public.

Use **Administrator account** to change your password. If you forget it, use the
local console and run the recovery command as the container's configured user:

```sh
sudo docker exec -it comicforge python -m comicforge.core.admin_auth --state-dir /config/core
```

Recovery resets the password for the existing username and signs out browser
sessions. It keeps settings, library state and existing automation keys. Keep
the original token file until account recovery has been verified. Legacy
compatibility cleanup is tracked in #122.

**Rollback and database restore notes:**
- **Image rollback:** Downgrading to a pre-enrollment image restores acceptance of
  `/config/core/admin-token` as a bearer credential and ignores enrolled password
  sessions and API keys. Rotate or remove `/config/core/admin-token` (or restrict
  network access) before reopening a downgraded container.
- **Database backup restore:** `core.sqlite3` stores enrolled credentials, active
  sessions, and API key hashes. After restoring an older database snapshot, run
  the password recovery command above (which signs out restored browser sessions)
  and review/revoke any restored API keys under **Settings → Account** before
  reopening access.

## 3. Library Mount & Path Mapping

Different containers frequently mount the same host comic directory at different paths. ComicForge translates paths **relative to each configured library root** and rejects paths outside the root or overlapping roots across libraries.

### Example container mounts

| Application | Host directory | Path inside container | Setting in `/settings` → **Libraries** |
| --- | --- | --- | --- |
| **ComicForge** | `/srv/media/comics` | `/library` | **Mounted path**: `/library` |
| **Kapowarr** | `/srv/media/comics` | `/comics-root` | **Kapowarr path root**: `/comics-root` |
| **Kavita** | `/srv/media/comics` | `/data/comics` | **Kavita path root**: `/data/comics` |

With this mapping, a file at `/library/Publisher/Series/Issue 001.cbz` in ComicForge maps cleanly to:
- `/comics-root/Publisher/Series/Issue 001.cbz` in Kapowarr
- `/data/comics/Publisher/Series/Issue 001.cbz` in Kavita

### Registering your library in `/settings`

1. Under **Libraries**, enter:
   - **Library ID**: a short identifier (letters, digits, `-`, `_`, e.g. `comics`)
   - **Mounted path**: the path **inside the ComicForge container** (e.g. `/library`)
2. Click **Add to configuration**.
3. For the newly added library, fill in the optional mapping fields if you use Kapowarr or Kavita:
   - **Kapowarr path root**: absolute path as seen inside Kapowarr (e.g. `/kapowarr/comics`)
   - **Kavita path root**: absolute path as seen inside Kavita (e.g. `/kavita/comics`)
   - **Kapowarr volume IDs (optional, comma-separated)**: optionally restrict processing to specific positive Kapowarr volume IDs (e.g. `12, 45`)
4. Click **Save settings**.

> [!IMPORTANT]
> Registered library roots are authoritative and cannot be removed or remapped in place yet to avoid orphaning existing jobs. Double-check the **Mounted path** before saving.

---

## 4. Required vs. Optional Configuration

All runtime settings are configured in `/settings` and saved transactionally with optimistic revision checking.

| Setting / Credential | Required? | Purpose |
| --- | --- | --- |
| **At least one Library** (`Library ID` + `Mounted path`) | **Required** | Completes initial setup and defines the root ComicForge inspects. |
| **Kapowarr** (`Server URL`, `Kapowarr API key`, `Kapowarr path root`) | Optional | Required for Kapowarr volume/issue metadata reconciliation and Kapowarr-backed retention. |
| **Kavita** (`Server URL`, `Kavita API key`, `Kavita path root`) | Optional | Required for Kavita library scans and retention reading-progress checks. |
| **Confirmed account identity** (Kapowarr / Kavita) | Optional *(recommended for Kavita/retention)* | Explicitly confirms the connected account and scopes retention reading history. |
| **ComicVine API key** | Optional | Stored server-side for ForgeTag / future ComicVine module wiring. |
| **Discord webhook URL** + **Enable Discord notifications** | Optional | Sends deduplicated cycle/retention notifications to a Discord channel. |
| **Webhook token** | Optional | Enables instant wakeups via `POST /hooks/<token>` from Kapowarr instead of waiting for fallback polling. |

### Kapowarr setup

1. In Kapowarr, copy your API key from **Settings → General**.
2. In ComicForge `/settings` → **Integrations → Kapowarr**:
   - **Server URL**: e.g. `http://kapowarr:5656` (HTTP/HTTPS only; no embedded username/password, query string, or fragment).
   - Check **Enable preference for future job integration**.
   - Paste the key into **Kapowarr API key**.
3. Click **Save settings**, then click **Test saved connection** under Kapowarr.

### Kavita setup

1. In Kavita, copy the API key for the target user account from **Account Settings** (OPDS / API Key).
2. In ComicForge `/settings` → **Integrations → Kavita**:
   - **Server URL**: e.g. `http://kavita:5000`.
   - Check **Enable preference for future job integration**.
   - Paste the key into **Kavita API key**.
3. Click **Save settings**, then click **Test saved connection** under Kavita.

### Optional ComicVine API key

If you plan to use ComicVine-backed metadata features, paste your key into **ComicVine API key** and save. ComicForge stores the credential server-side (it is never returned in API responses or settings exports). Connection tests are currently available for Kapowarr and Kavita only.

### Discord webhook creation & test notification

1. In Discord, open **Server Settings → Integrations → Webhooks** (or **Edit Channel → Integrations → Webhooks**).
2. Click **New Webhook**, pick the target channel, and copy the webhook URL (`https://discord.com/api/webhooks/<webhook-id>/<webhook-token>`).
3. In ComicForge `/settings` → **Integrations**:
   - Paste the URL into **Discord webhook URL**.
   - Enable **Discord notifications**.
   - Click **Save settings**.
4. Run the Discord connection test (`POST /api/settings/test/discord` or the Discord test button in `/settings`). ComicForge sends a test notification (`ComicForge test notification: Discord webhook delivery is working.`) using the saved webhook URL and reports whether delivery succeeded (`sent`) or failed (`unavailable`). (In preview mode, cycle notifications never announce applied writes or conversions.)

### Inbound Kapowarr webhook (`/hooks/<token>`)

By default, ComicForge polls on your configured `Polling seconds` interval. Configuring an inbound webhook wakes reconciliation immediately when Kapowarr imports new comics:

1. Generate a random secret token that is **at least 24 characters long**, for example:

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

2. In ComicForge `/settings`, paste the token into **Webhook token** and click **Save settings** (or mount it as `COMICFORGE_SECRETS_DIR/webhook_token`).
3. In Kapowarr, configure a webhook notification pointing to:

```text
http://comicforge:8000/hooks/<your-webhook-token-24-plus-chars>
```

   *(Replace `comicforge:8000` with your reachable ComicForge host and port if not on a shared Docker network.)*
4. ComicForge immediately redacts `/hooks/<token>` to `/hooks/[redacted]` in ASGI scopes so access logs do not record the secret.
5. Trigger a test or import event from Kapowarr, then open `/operations`. The badge changes from **`Webhook: Fallback poll`** to **`Webhook: Verified`** once a valid event is received for the active token.

### Optional external secret files (`COMICFORGE_SECRETS_DIR`)

If you prefer Docker secrets or mounted files over storing credentials in SQLite, set `COMICFORGE_SECRETS_DIR` (for example `/run/secrets`) and provide plain-text files named:

- `kapowarr_api_key`
- `kavita_api_key`
- `comicvine_api_key`
- `discord_webhook`
- `webhook_token`

Mounted secret files take precedence over database values and appear as `(external)` (read-only) in `/settings`.

---

## 5. Account Identity Detection & Explicit Confirmation

In `/settings`, both Kapowarr and Kavita include a **Confirmed account identity (optional)** field and automatic identity detection during connection tests.

1. Save your Kapowarr or Kavita **Server URL** and API key, then click **Test saved connection** (`POST /api/settings/test/kapowarr` or `POST /api/settings/test/kavita`).
2. ComicForge queries the connected service to detect the active account identity (`detected_identity`) and compares it against your saved `confirmed_identity`:
   - `unconfirmed` — an account identity was detected, but you have not yet saved it as confirmed.
   - `matched` — the detected identity matches your saved `confirmed_identity`.
   - `mismatch` — the connected service returned a different identity than your saved `confirmed_identity`; review your URL/API key before continuing.
   - `unknown` — the service connected, but did not return a detectable account identity.
3. Review the detected identity, enter/confirm it in **Confirmed account identity (optional)**, and click **Save settings**.

- **How Kavita identity scopes retention history:** Retention reading-progress history in ComicForge is scoped to a hash of `(kavita_url, kavita_api_key, confirmed_identity)`. Confirming your Kavita account identity ensures reading history is tied to that exact reader account and is never silently mixed if the API key or user changes.
- **Safety on change:** Queued write jobs pin the settings revision and confirmed identities at enqueue time. If you change an endpoint, credential, or confirmed identity before a pinned write job executes, ComicForge moves that job to **review** rather than running it against a changed target.

---

## 6. Kavita Keep Reading List & Safe Preview-to-Write Progression

ComicForge is designed so you can validate every path mapping, metadata decision, and retention candidate before allowing any file mutation.

### Step 1: Validate in Preview Mode (default)

1. Keep `compose.yaml` mounting your library read-only (`:ro`).
2. Keep **Default processing mode** set to **Preview only**.
3. Keep **Allow CBR conversion in explicitly authorized jobs**, **Remove CBR source after verified conversion**, and **Retention mode** (`Off`) disabled.
4. Click **Run reconciliation** in `/operations` and review **Per-library totals** and **Jobs & review queue** to verify files are discovered and mapped cleanly without unexpected `Unmapped` or `Review` counts.

### Step 2: Enable Write Mode (when ready)

1. Back up `./config` and ensure you have independent backups of your comic library.
2. Update your library volume in `compose.yaml` from read-only (`/library:ro`) to read-write (`/library`) and recreate the container (`docker compose up -d`).
3. In `/settings`:
   - Change **Default processing mode** to **Write (still requires per-job authorization)**.
   - Check the confirmation box: **I confirm saving write / source-removal / retention-write settings**.
   - Click **Save settings**.

### Step 3: Opt in to CBR Conversion & Source Removal (optional)

1. Enable **Allow CBR conversion in explicitly authorized jobs** to convert `.cbr` archives into verified `.cbz` archives.
2. **Remove CBR source after verified conversion** is a separate opt-in checkbox (disabled unless CBR conversion is enabled). ComicForge never deletes a source `.cbr` until the converted `.cbz` has passed archive integrity and verification checks.

### Step 4: Configure Kavita Keep Reading List & Opt-in Retention (optional)

Retention identifies completed issues in Kavita that have aged past your threshold and are **not** protected by your Keep list.

1. In Kavita, create (or locate) a reading list for comics you never want retention to remove (for example, `Keep`).
2. Find its numeric reading list ID (visible in Kavita's reading list URL, e.g. `/lists/<id>`).
3. In ComicForge `/settings` → **Retention**:
   - Enter the numeric ID in **Keep reading list ID (optional)**.
   - Set **Minimum age in days** (default `30`), **Retention interval seconds** (default `86400`), and **Max deletions per cycle** (default `5`, max `100`).
   - Confirm your Kavita **Confirmed account identity** is set.
   - Start with **Retention mode** set to **Preview only** and save.
4. Inspect the retention preview in `/operations` (and `/api/ops/retention`) to confirm every candidate and protected item matches your expectations.
5. Only after verifying preview output, switch **Retention mode** to **Write**, check the destructive-settings confirmation box, and save.

---

## 7. Monitoring with Uptime Kuma

ComicForge provides unauthenticated, zero-network health endpoints suitable for Uptime Kuma and Docker healthchecks:

| Endpoint | Purpose | Healthy response |
| --- | --- | --- |
| `GET /api/health/ready` | **Recommended for Uptime Kuma** — checks SQLite storage and scheduler health | HTTP `200` with `"ready": true` (`"status": "ok"` or `"degraded"`) |
| `GET /api/health/live` | Process liveness (used by Docker `HEALTHCHECK`) | HTTP `200` with `{"status": "ok"}` |
| `GET /api/health` | Backward-compatible summary | HTTP `200` (`ok` / `degraded`) or HTTP `503` |

You can copy the exact monitor URLs directly from the `/operations` page. For full Uptime Kuma heartbeat settings, JSON query options (`$.ready` == `true`), and smoke tests, see [Monitoring ComicForge with Uptime Kuma](monitoring-uptime-kuma.md).

---

## 8. Connection Tests & Troubleshooting

### Running connection tests

1. Always click **Save settings** first — connection tests operate **only on saved settings**, not unsaved edits.
2. **Kapowarr & Kavita:** Click **Test saved connection** under **Kapowarr** or **Kavita** in `/settings` (`POST /api/settings/test/kapowarr`, `POST /api/settings/test/kavita`):
   - A successful test confirms connectivity and authentication, reports the detected account identity (`identity_status`: `matched`, `unconfirmed`, `mismatch`, or `unknown`), and for Kavita reports the count of `accessible_libraries`.
   - An unavailable result indicates an unreachable URL, wrong port/network, invalid API key, or unsaved changes.
3. **Discord:** Run the Discord webhook test (`POST /api/settings/test/discord`) after saving **Discord webhook URL** to confirm ComicForge can deliver a test message to your channel.

### Common issues

| Symptom | Likely cause | Resolution |
| --- | --- | --- |
| **Container fails to start / `Unsafe state directory` / `503 Settings storage unavailable`** | `./config` is not owned by the container UID/GID (`10001:10001` or `PUID:PGID`), is a symlink, or is on an SMB/NFS share without POSIX locking. | Move `./config` to a local filesystem, run `sudo chown 10001:10001 config` (or `"$PUID:$PGID"`), and restart the container. |
| **Cannot unlock `/settings` or `/operations`** | Wrong token pasted, trailing whitespace, or reading the wrong host directory. | Re-read `./config/core/admin-token` on the host, verify `COMICFORGE_CONFIG_DIR` matches your Compose mount, and paste the token cleanly. |
| **Files show as `Unmapped` or `Review` after reconciliation** | Path mapping mismatch between ComicForge (`/library`), Kapowarr, and Kavita, or overlapping roots. | Verify **Mounted path**, **Kapowarr path root**, and **Kavita path root** point to the exact same underlying directory inside each container. Ensure roots are absolute and do not contain `..`. |
| **Home page shows `Connected (attention needed)` or `/api/health/ready` reports `"status": "degraded"` (HTTP 200)** | Core storage and scheduler are healthy, but there are failed/review external deliveries (Kapowarr/Kavita), a retention run in `review`/`skipped` state, or the scheduler is disabled. | Open `/operations` to inspect **External deliveries**, **Jobs & review queue**, and **Retention**, resolve or retry failed deliveries, and confirm at least one library is configured. |
| **Home page shows `Backend not ready` or `/api/health/ready` returns HTTP `503`** | Storage is unavailable, the last reconciliation/retention cycle failed, or the scheduler heartbeat stalled/crashed. | Check `docker compose logs comicforge` and `/operations` for the failing cycle or storage error. |
| **Kapowarr webhook returns HTTP `404` and `/operations` stays on `Webhook: Fallback poll`** | **Webhook token** is missing or **shorter than 24 characters**, or the URL path does not match `/hooks/<token>`. | Generate a token of at least 24 characters, save it in `/settings` (or `COMICFORGE_SECRETS_DIR/webhook_token`), update the Kapowarr webhook URL to `http://<comicforge-host>:8000/hooks/<token>`, and trigger a new event. |
| **Write jobs fail with read-only filesystem error** | Library volume in `compose.yaml` is still mounted with `:ro`. | Change `${COMICFORGE_LIBRARY_DIR:-./library}:/library:ro` to `${COMICFORGE_LIBRARY_DIR:-./library}:/library`, ensure the container UID/GID has write permission on the host directory, and run `docker compose up -d`. |
| **`409` error when saving settings** | Settings were updated in another tab/request, or you attempted to remap an already registered library root. | Click **Reload saved settings** to load the latest revision before reapplying edits. |
