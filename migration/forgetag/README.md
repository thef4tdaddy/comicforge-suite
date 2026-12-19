# ForgeTag compatibility port (migration staging)

**Not yet an integrated ComicForge module or a published production release.**
This isolated compatibility baseline is the first preparatory part of issue #8.
ForgeTag is the ComicForge metadata module; the temporary standalone service is
named `comicforge-tagger`. Its source is the existing
[Kapowarr Tagger](https://github.com/thef4tdaddy/kapowarr-tagger/tree/d5d1287023d64ffa2afe09e3648b5b6443ffe159)
at commit `d5d1287023d64ffa2afe09e3648b5b6443ffe159`. The repository owner confirmed this is their own AI-assisted project and
requested migration into ComicForge. No upstream root LICENSE was present;
retain provenance and review third-party dependency license compatibility
before promotion into the unified application. This staged copy is governed
by the ComicForge repository license.

## Migration boundary

- Keep the existing planner, verified archive writer, CBR conversion, settling,
  incremental reconciliation, notifications, durable state and scan requests,
  and retention/history behavior together until ForgeCore provides equivalents.
- User-facing notification branding becomes ForgeTag; the service name becomes
  comicforge-tagger. Keep Kapowarr/Kavita configuration keys, state filenames,
  metadata identities, webhook format and legacy temporary-file naming intact.
- Existing integration clients are compatibility code, **not** a requirement
  for future filesystem-first ForgeTag. Retention remains opt-in and should be
  extracted under #15. Do not enable retention during migration.
- The source folder is outside the application package. Do not add it to the
  main backend's runtime import path, merge it with unfinished ForgeCore, or
  publish its image until the migration and compatibility reviews are complete.

## Local verification

From this directory using Python 3.13 (Linux or macOS; the service uses POSIX
file locking; libarchive must be installed):

```sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -v
```

Baseline and renamed port each passed all 67 existing regression tests on
Python 3.13.5 with libarchive-c 5.3 in an isolated environment. The container
and live integration have not been tested yet.

The tests use temporary files and mocked integrations. No production credentials,
comic archives, or state files belong in this directory. The Dockerfile is a
local-build example; Compose preview mounts a deliberately isolated comic
library read-only, with a separate writable state directory. Preview still makes
authenticated read-only integration requests if credentials are supplied. Do
not use production credentials for test validation. No published image exists.

The [original documentation](https://github.com/thef4tdaddy/kapowarr-tagger/blob/d5d1287023d64ffa2afe09e3648b5b6443ffe159/README.md)
is a historical behavior/configuration reference, not an instruction to deploy
this staging port.

## Production migration checklist (not yet authorized)

1. Confirm the exact deployed tagger version and source state schema; the pinned
   source snapshot may not be the currently deployed image.
2. Back up the entire state directory and configuration privately. Never run two
   writers against the same comic files. Stop the legacy writer before enabling
   any replacement writer.
3. Validate a separate test-state copy, compare preview reports and original file
   fingerprints, prove state/retry/rollback compatibility and read-only API
   behavior. Do not enable cleanup, conversion, scans or metadata writes during
   initial validation.
4. Integrate with ForgeCore's coordinated locking, persistent jobs and archive
   operations after #7. Extract adapters and retention under their assigned
   issues. Verify identity mappings and write safeguards.
5. Plan cutover separately: container names, mounted roots, webhook destination,
   health monitoring and notifications. Keep existing environment keys and
   preserve the prior state directory and old image/config so rollback is possible.
6. Only after explicit approval and successful isolated/live preview validation,
   switch to the replacement implementation. If verification fails, stop the
   replacement before restoring the old service and state.

No production deployment, scan, archive rewrite or deletion is part of this
preparatory change.
