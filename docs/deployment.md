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

## Production image policy and CI/CD validation

ComicForge builds a multi-stage, runtime-only production image from [Dockerfile](../Dockerfile)
using [.dockerignore](../.dockerignore):

- **Included in the final `runtime` stage:** Python 3.13 slim base, `comicforge-suite[conversion]`
  runtime Python dependencies, SQLite schema migrations bundled inside `comicforge`, native
  `libarchive13` for CBR conversion, the compiled static Svelte frontend (`/app/frontend`),
  non-root default user `10001:10001`, and the `/api/health/live` container healthcheck.
- **Excluded from the build context and final image:** test suites and fixtures (`tests/`,
  `backend/tests/`, `frontend/src/**/*.test.*`), `pytest`, `coverage`, `ruff`, `httpx`, frontend
  dev dependencies, Node.js/npm runtime binaries, `.git`, `.github`, virtualenvs, and `.env`
  files.
- **Tests run in CI, never in the runtime image or on startup:** backend pytest/Ruff checks and
  frontend type/lint/format/Vitest/build checks run in dedicated CI jobs.

### Gated build, dual-architecture validation, and digest-preserving publication

All three container workflows (`container-validation.yml`, `container-preview.yml`, and
`container-release.yml`) share a single validation action
(`.github/actions/validate-container/action.yml`) to prevent drift:

1. **Required code & security checks:** Branch protection gates PR merges into `develop` and
   `main` on `Backend CI`, `Frontend CI`, `CodeQL`, `Dependency Review` (when enabled), and
   `Container build validation` for the final PR commit. On trusted `develop` pushes and
   owner-published GitHub Releases, `container-preview.yml` and `container-release.yml` also
   invoke `backend.yml` and `frontend.yml` on the exact triggering commit (`git rev-parse HEAD`)
   before building or publishing. Stable releases remain explicitly owner-approved via GitHub
   Releases on `main` (never auto-published on every `main` push).
2. **Single multi-arch OCI build:** `docker/build-push-action` exports a single multi-arch
   (`linux/amd64`, `linux/arm64`) OCI layout tarball (`outputs: type=oci,dest=/tmp/comicforge-oci.tar`)
   with `push: false`. `.github/scripts/oci_digest.py` verifies the root index, rejects duplicate
   platforms, and verifies SHA-256 hashes and byte sizes of every platform manifest, config blob,
   and layer blob.
3. **Dual-architecture pinned Trivy vulnerability scan:** `.github/scripts/scan_oci_images.sh`
   downloads Trivy `v0.77.0`, verifies its SHA-256 checksum, confirms `trivy --version` executes,
   and scans **both** exact per-platform OCI layout directories (`/tmp/comicforge-oci-amd64` and
   `/tmp/comicforge-oci-arm64`), each verified against the original platform config/layer digests
   via `.github/scripts/oci_digest.py --single-platform`. Unfixed `HIGH`/`CRITICAL` findings are
   printed separately for visibility, while fixable `HIGH`/`CRITICAL` OS or library
   vulnerabilities fail the build closed (`--ignore-unfixed --exit-code 1`).
4. **Dual-architecture isolated smoke tests & hygiene checks:** `skopeo` loads both `linux/amd64`
   and `linux/arm64` (tested under QEMU) into Docker, verifies each loaded image's `.Id` matches
   the exact OCI config digest, and runs `.github/scripts/verify_container_image.sh` to check:
   - No `/wheels` layer in image history (wheels are installed via `RUN --mount=type=bind`).
   - Excluded binaries (`node`, `npm`, `git`, `pytest`, `ruff`) and dev Python packages are absent.
   - Required runtime packages (`comicforge`, `fastapi`, `uvicorn`, `libarchive`) and static UI
     assets are present.
   - Startup, `/api/health/live` (`200` `ok`), `/api/health/ready` (`200` `ready:true`, allowing
     `ok` or idle/unconfigured `degraded`), `/api/version`, static UI (`/`, `/settings`), API 404
     handling, unauthenticated `401` + authenticated `/api/settings` & `/api/settings/export` via
     `/config/core/admin-token`, Docker `HEALTHCHECK`, custom `--user <UID>:<GID>` volume
     compatibility, and fail-closed `503` readiness when `/config` is read-only.
5. **Immutable-first digest-preserving publication:** Pull requests never log in to GHCR or
   publish packages. On trusted `develop` and `release` workflows, `.github/scripts/publish_oci_tags.py`
   publishes all immutable tags (`preview-sha-<commit>`, `<version>`, `sha-<commit>`) **before**
   moving mutable channel tags (`preview`, `latest`) using `skopeo copy --all --preserve-digests`
   and post-push `docker buildx imagetools inspect` verification. Conflicting immutable digests fail
   closed; exact-digest reruns safely resume partial publications. `container-release.yml`
   serializes stable channel updates under a single `container-release` concurrency group.

### Image size and tradeoffs

- Baseline observed `linux/amd64` runtime image size on GitHub Actions before bind-mounting
  `/wheels` was **67.2 MiB**; switching to `RUN --mount=type=bind` eliminates the transient
  wheel copy layer, and CI logs exact per-architecture sizes and config digests in every run's
  job summary.
- Choosing `python:3.13-slim-bookworm` plus `libarchive13` and pre-built static Svelte assets
  avoids shipping Node.js, build toolchains, or test runners in production while preserving glibc
  wheel compatibility (`libarchive-c`, `pydantic-core`), predictable NAS/ARM64 behavior, and
  standard Python healthchecks.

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
