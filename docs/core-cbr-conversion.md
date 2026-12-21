# ForgeOptimize: CBR to CBZ conversion

Adapted from the owner's existing Kapowarr-tagger CBR converter (draft #25);
the original source branch remains unchanged. Uses Core archive validation,
identity, metadata backup/transaction and writer locking.

Install the optional backend conversion extra (`pip install '.[conversion]'`)
and the native libarchive shared library (e.g. libarchive13 on Debian).
Development dependencies include the Python binding so regression tests run.

```python
from pathlib import Path
from comicforge.modules.optimize.cbr import plan_conversion, convert_cbr

root = Path("/comics")
state = Path("/config/core/archive-state")
plan = plan_conversion(root / "Example.cbr", root)
# Review plan.members, plan.identity and plan.target before authorizing.
result = convert_cbr(plan, root, state, write=True)
```

Planning is read-only. Execution requires explicit write authorization.
Original CBRs are retained by default; `remove_source=True` is a second
explicit choice, only after the published CBZ has been verified and its
directory synced. Never pre-delete an original or override an existing
target. Use the same state directory as Core jobs and ForgeTag.
Optional metadata_values use Core's existing metadata transaction;
existing ComicInfo content is copied unless a specific update is requested.
The metadata backup stores original ComicInfo bytes, not a full CBR backup.

Confirmed ForgeTag jobs can supply the three grouping fields during conversion.
The Settings page must separately enable write mode, CBR conversion, and (if
desired) CBR source removal. The job pins that settings revision and records a
durable Core publication intent before the replacement is made. A changed
source, existing target, uncertain publication, or failed verification retains
the original and results in review.

The converter streams members without extracting paths, preserves page bytes
and order, non-image entries and ComicInfo, and verifies member hashes and
the final archive. ZIP-mislabeled CBRs retain the ZIP comment. Native RAR
archive-level comments are not exposed by the binding. CBZ uses stored
members; this is lossless format normalization, not image compression or a
guarantee of smaller files. The same-directory staging/publish operation
requires filesystem support for hardlinks and directory durability.
Encrypted, unsafe, oversized, invalid or conflicting archives fail closed.
If interrupted after publication, retain both files and review manually;
a hard kill during link publication may leave a staging name, ignored by
Core inventory. Do not automatically replay an uncertain conversion.

Regression tests use synthetic real RAR4 and ZIP-mislabeled fixtures, not
any user's comics. Compressed/solid RAR5 production archives have not been
validated on a real library yet. No live library, integrations or automatic
conversion worker is invoked.
