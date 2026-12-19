# ForgeCore archive transactions

Issue #26 extracts and strengthens the inventory, SHA-256, ComicInfo read and
verified publication logic in the owner's Kapowarr-tagger `writer.py`,
`companion.py` and `cbr.py` (source commit
`d5d1287023d64ffa2afe09e3648b5b6443ffe159`, staged reference PR #25 at
`52c7e40722664d4d7797966b7484b2572b7dfd4f69055cc4d745e6daa550371c`).
It does not import the legacy application or introduce a dependency.

## Internal contract

Use `comicforge.core.archive` from module services, not directly from HTTP
requests. Paths must identify a CBZ within an explicitly configured library root.

- `inspect_archive(path, root, limits=...)` returns a source identity (stat
  identity and SHA-256), ordered non-metadata member names, sizes and hashes,
  archive comment, original ComicInfo bytes and parsed text fields. It never
  writes. ForgeAudit and ForgeOptimize can reuse this inventory.
- `plan_metadata(path, root, values)` produces an immutable preview with
  before/after field values and the inspected source identity. ForgeTag owns
  confirmed mapping, grouping overrides, and which fields may be changed;
  Core does not decide comic identity. Nested or attributed fields cannot be
  overwritten by the scalar-text interface.
- `apply_metadata(plan, root, backups, write=True)` requires explicit write
  authorization, rechecks source identity, takes a per-path exclusive writer
  lock, saves a verified metadata backup, stages the archive on the same
  filesystem, verifies ordered content hashes, metadata and comment, checks
  source identity again, then atomically replaces the original. A result
  includes the before/after archive digests and verified backup identity.
  Before publication failures leave the original untouched. A false
  `directory_synced` means the replacement occurred but its directory
  durability could not be confirmed; report this instead of retrying blindly.
- `restore_metadata(result, root, backups, write=True)` verifies that the
  current file still matches the recorded result, validates the backup hash
  and unchanged content, and restores the original metadata bytes (or absence
  of metadata) using the same transaction. It also backs up the current metadata.

## Boundaries and operating assumptions

- The first implementation supports stored/deflated ZIP/CBZ, including ZIP64.
  RAR/CBR reading and conversion require the existing libarchive adapter in #32;
  its staged CBZ should be verified with the same member inventory contract.
- Limits are configurable internally: 20,000 members, 32 MiB central
  directory, 32 GiB container, 4 GiB/member, 16 GiB expanded contents,
  1,000:1 expansion ratio, 2 MB ComicInfo and 64 MiB free-space reserve
  (in addition to conservative staging space). Unsafe, encrypted, malformed,
  noncanonical, duplicate and colliding members are rejected. UTF-8 XML only;
  DTDs, entities and repeated fields are held for review.
- State/backups must be in a trusted directory outside the library, shared by
  **all** cooperating ComicForge writers. Locks use POSIX flock; the intended
  runtime is Linux/NAS (local macOS development also uses POSIX semantics).
  Never remove live lock files. Symlinked paths and hardlinked archives are
  held for manual review. Do not let another application write the same file
  while a ComicForge job is publishing: filesystem rename is not a compare-and-
  swap against an unrelated, non-cooperating writer. Rechecks narrow that race
  but cannot eliminate it. #7 must coordinate all module writers.
- Page bytes, non-metadata member order, archive comment, unrelated XML
  fields/nested elements, ordinary file mode and owner/group are preserved.
  Recompression and XML serialization can change archive bytes and XML
  formatting. Filesystem ACLs, extended attributes and custom ZIP extra
  metadata have not been validated on NAS filesystems. Test representative
  copies and permissions before production use.
- Backups are metadata and content fingerprints only, **not full original
  archives**. They cannot recover a damaged image or restore the exact original
  compressed bytes. #7 remains responsible for persisting results, coordinating
  locks/jobs, and any legacy state migration. No deployment or library write is
  activated by this extraction.
