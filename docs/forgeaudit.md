# ForgeAudit: read-only library reports

ForgeAudit builds structured health, duplicate, metadata-gap and storage
reports from the registered ForgeCore inventory. Audits validate CBZ files with
`comicforge.core.archive.inspect_archive` and CBR files with the existing
ForgeOptimize libarchive inspection adapter. Neither the audit nor report export
extracts, rewrites or deletes library files.

New or changed files remain in Core's settling state until the next stable
inventory observation; those files are reported for review instead of being
treated as verified. Audit inventory observations are persisted in the Core
state database, outside the library root.

```python
from pathlib import Path

from comicforge.core.jobs import JobStore
from comicforge.modules.audit import run_audit

store = JobStore(Path("/config/state"))
store.register_library("comics", Path("/comics"))
report = run_audit(store, "comics")
json_text = report.to_json()
```

The inventory scan performs observations only; the audit inspects each settled
archive once, rechecking its observed fingerprint before and after inspection.

Reports include page counts, image formats detected from supported headers and supported image-header
resolutions; unknown resolutions are marked for review. Exact archive hashes
identify byte-identical duplicates. Matching ComicInfo series/number/volume/year
identifies *potential* same-issue duplicates only; neither finding authorizes
deletion or implies confirmed comic identity. Storage totals by image format
use uncompressed page bytes, while totals by series use archive file sizes.
Mismatched filename/header formats or unreadable resolutions require review and
are excluded from optimization candidates. Archive verification is not a full
image decoder health check. Optimization candidates are suggestions for archives at or above the
configurable size threshold (100 MiB by default); they are never modified.
