# Container deployment

ComicForge publishes one multi-architecture image (`linux/amd64` and
`linux/arm64`) to `ghcr.io/thef4tdaddy/comicforge-suite`. Pull request builds
validate the image without logging in to GHCR or publishing packages.

## Select an image channel

The Compose file defaults to the moving `preview` channel for development:

```sh
docker compose pull
docker compose up -d
```

Set `COMICFORGE_TAG` in the shell or a local, untracked `.env` file to select a
different tag before pulling and starting:

```sh
COMICFORGE_TAG=latest docker compose pull
COMICFORGE_TAG=latest docker compose up -d
```

Use `preview` to follow successful builds from trusted `develop` commits. This
is a release channel, **not** a read-only mode: application dry-run and write
authorization remain independent. Stable releases are explicitly published as
GitHub Releases from commits reachable from `main`. Stable releases update
`latest`; prereleases such as `0.2.0-rc.1` do not. Version tags omit the
optional leading `v`. Each release also gets a commit tag (`sha-<full commit
hash>`); preview builds use `preview-sha-<full commit hash>`. Version and
commit-specific tags are guarded against overwrite by the publishing workflows.

Create a GitHub Release for a Docker-compatible semantic version tag to
approve publication and use GitHub's generated release notes. The workflow
rejects invalid versions, prerelease-status mismatches, and commits not
reachable from `main`.
Only `develop` pushes can publish `preview`; a preview build never writes
`latest` or a release version tag.

## Storage, permissions, and health

Compose persists configuration/state under `./config` and mounts `./library`
read-only at `/library`. These paths can be changed with
`COMICFORGE_CONFIG_DIR` and `COMICFORGE_LIBRARY_DIR`; the published container
does not yet register library roots or start background jobs automatically.
The runtime sets `COMICFORGE_STATE_DIR=/config/core` in the image, so Core state
and the settings administrator token (when available) persist beneath the config
mount. The Svelte frontend and Python API share port 8000; no separate Node.js
service is required. The image includes the conversion extra and native libarchive.
Keep the state directory on a local durable filesystem with working POSIX file
locking. Do not put SQLite state on SMB/NFS. The `/api/health` endpoint backs
the container healthcheck.

The image runs as UID/GID `10001` by default. On a NAS, set `PUID` and `PGID`
to an account permitted to access the mounted directories, and make the host
directories writable/readable as appropriate before starting Compose. The
library mount is intentionally read-only; change it only when a specific
authorized write workflow requires it. Do not store secrets in the image or
Compose file. Use the Settings UI for runtime credentials when it is available, or optional
external secret files. Do not introduce per-feature environment variables.

For example, set `PUID`/`PGID` to the NAS account, create the mount points, and
grant that account write permission to config and read permission to the
library:

```sh
export PUID=1000 PGID=1000
mkdir -p config library
sudo chown "$PUID:$PGID" config
sudo chmod a+rX library
```

## Safe update and rollback

Before trying `preview`, stop the service and make a consistent backup of
`./config` and any other persistent state. Use SQLite's backup API or stop all
writers before copying its database and WAL files. A preview image may introduce
a schema migration, and preview is not a read-only guarantee.

Pin deployments to a version or full commit tag when reproducibility matters.
To roll back, set `COMICFORGE_TAG` to the prior known-good tag, pull, and restart.
Restore the matching state backup if the newer image migrated its schema;
never assume that an older binary can safely read a newer schema. Backing up
configuration/state does not back up comic-library files. Verify the library
separately, and do not roll back while a writer is active.

## Container log levels

The published `preview` and `preview-sha-*` images default to `DEBUG`,
including reconciliation batch progress. Stable release images, including
`latest`, and ordinary Docker builds default to `INFO`. Normal logs include
startup configuration, cycle summaries, processing pauses, delivery outcomes
and errors. Successful health probes and dashboard polling remain quiet.

To override either default, set `COMICFORGE_LOG_LEVEL` in the container's
environment (for example, `INFO` to quiet a preview instance or `DEBUG` to
diagnose a stable instance).

## Release workflow

1. Prepare and review a semantic-version tag on `main`.
2. Publish a GitHub Release for that tag, with generated notes. Publishing is
   the approval point for package publication.
3. Confirm the release workflow published the version and `sha-<commit>` tags.
   Stable versions also update `latest`; prereleases do not.
4. For rollback, select the previous version or commit tag using the same
   Compose file and restore compatible state as described above.

Package publication uses the repository's `GITHUB_TOKEN` with package-write
permission only in the trusted publishing workflows. Pull request validation
has read-only contents permission and no package credentials.
