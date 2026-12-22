# ForgeOptimize — Quality-First Image Optimization

ForgeOptimize reduces digital comic archive size while preserving artwork dimensions, cover quality, reader-visible page order, embedded ICC color profiles, display orientation, `ComicInfo.xml`, and non-image members. It reuses ForgeCore's shared archive inspection/locking/atomic replacement (`comicforge.core.archive`) and the lossless CBR-to-CBZ conversion service (`comicforge.modules.optimize.cbr`).

## Synthetic Comic-Art Benchmark (Savings, Timing & Quality)

Measured locally with `benchmark_archive()` (Pillow 12.3.0, WebP enabled) on synthetic 5-page 1600×2400 comic-art CBZ fixtures (6-panel layouts, flat fills, gradients, halftone dots, crisp black ink borders, and speech balloons; no copyrighted comic art):

### 1. Synthetic Comic-Art PNG Source (`comic-png-5pages.cbz`, 231,870 bytes)

| Profile | Status | Bytes Before | Bytes After | Saved | Avg PSNR | Processing Time |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `webp-lossless` | `completed` | 231,870 | 73,254 | 68.41% | Pixel-exact | 743.5 ms |
| `webp-q90-preserve-cover` | `skipped` (`no_eligible_pages`) | 231,870 | 231,870 | 0.00% | — | 595.7 ms |
| `webp-q85-preserve-cover` | `skipped` (`no_eligible_pages`) | 231,870 | 231,870 | 0.00% | — | 611.5 ms |
| `jpeg-q88-preserve-cover` | `skipped` (`no_eligible_pages`) | 231,870 | 231,870 | 0.00% | — | 185.2 ms |

*Observation:* For clean flat-color/line-art PNG pages, lossless WebP achieved 68.41% savings with exact pixel preservation, whereas lossy modes did not beat PNG size/quality thresholds and were safely skipped.

### 2. Synthetic Comic-Art JPEG q95 Source (`comic-jpeg-q95-5pages.cbz`, 3,244,458 bytes)

| Profile | Status | Bytes Before | Bytes After | Saved | Avg PSNR | Processing Time |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `webp-lossless` | `completed` | 3,244,458 | 1,741,874 | 46.31% | Pixel-exact | 5,892.1 ms |
| `webp-q90-preserve-cover` | `completed` | 3,244,458 | 1,148,444 | 64.60% | 39.45 dB | 975.2 ms |
| `webp-q85-preserve-cover` | `completed` | 3,244,458 | 1,057,558 | 67.40% | 38.94 dB | 849.3 ms |
| `jpeg-q88-preserve-cover` | `skipped` (`already_optimized`) | 3,244,458 | 3,244,458 | 0.00% | — | 18.5 ms |

*Observation:* On high-bitrate JPEG pages, `webp-q90` and `webp-q85` saved 64–67% at ~170–195 ms/page (~39 dB PSNR), while `webp-lossless` saved 46.3% pixel-exact at ~1.18 s/page.

> **Important:** Automated savings, timing, and PSNR metrics are **separate from actual reader compatibility**. PSNR does not verify how a specific reader decodes WebP, handles cover thumbnails, or renders fine lettering/halftones on target devices.

## Reader Compatibility & Hands-On Kavita Checks Required

Expected format support across common readers (not yet live-verified on Cerebro by this PR):

| Target Format | Expected Support | Notes |
| --- | --- | --- |
| **WebP** | Kavita, Komga, Panels, CDisplayEx, Mihon | Strongest lossless and lossy compression; requires hands-on visual verification before enabling lossy writes. |
| **JPEG** | Broad legacy support | Optional fallback; skips alpha-channel PNGs rather than dropping transparency. |
| **PNG** | Broad lossless support | Lossless recompression (`optimize=True, compress_level=9`). |

### Remaining Manual Checks Before Enabling Lossy Writes or Broad Rollout

1. **Kavita library scan & cover extraction:** Place a lossless WebP and an opt-in lossy WebP (`q85` / `q90`) test CBZ in a non-production test library and verify Kavita scans the archive, extracts the preserved cover thumbnail cleanly, and displays the expected page count and reading order.
2. **Visual & lettering inspection in Kavita reader:** Check speech-balloon text, thin ink lines, screentones/halftones, dark gradients, and double-page spreads in Kavita's web reader and any mobile/OPDS clients you use.
3. **Color profile & orientation check:** Verify a page with an embedded ICC profile and a page originally carrying EXIF orientation render with matching colors and upright orientation in Kavita.
4. **CBR conversion + optimization check:** Verify a sample `.cbr` converts to `.cbz` while retaining the `.cbr` original by default, and confirm Kavita picks up the `.cbz` without duplicate chapter issues.

## Safe Defaults

- **Default target format:** `webp`
- **Default mode:** `lossless` (`allow_lossy=False`). **Lossy writes are explicitly opt-in** (`mode="lossy", allow_lossy=True`) until manual reader/visual tradeoffs are reviewed. Dry-run previews and benchmarks may evaluate lossy profiles without writing.
- **Default cover policy:** `preserve` (explicit `FrontCover` in `ComicInfo.xml` if present, otherwise first page in natural reader-visible order, kept byte-for-byte identical).
- **Default dimensions:** `preserve_dimensions=True` (no silent downscaling).
- **Default savings thresholds:** `min_savings_percent=5.0` and `min_savings_bytes=65536`.
- **Generational protection:** `skip_already_target_format=True` skips pages already in the target format.
- **CBR source retention:** `remove_cbr_source=False` by default.

## Safety Guarantees

1. **Preview by default:** `optimize_archive(..., write=False)` and `OptimizationService.run(..., write=False)` never modify files on disk.
2. **Fail-closed verification:** Before atomic replacement through `archive.replace_archive()`, ForgeOptimize verifies:
   - Archive integrity and bounds (`archive.inspect_archive`)
   - Unambiguous reader-visible natural page order and valid `ComicInfo.xml` `FrontCover` metadata (skips with `ambiguous_page_order`, `unsafe_cover_metadata`, or `page_order_not_preserved` when unsafe)
   - Target filename collision checks across all archive members (earlier and later entries)
   - Byte-identical `ComicInfo.xml`, ZIP comment, and non-image members
   - Full decode, dimensions, embedded ICC profile preservation, canonical EXIF orientation, exact pixel+alpha equality (lossless), or RGB+RGBA PSNR floor (lossy)
   - Minimum byte and percentage savings thresholds
   - Unchanged source identity under the shared Core per-file writer lock
3. **Distinct CBR conversion and optimization outcomes:** `.cbr` files delegate to `comicforge.modules.optimize.cbr.convert_cbr()` while keeping `.cbr` originals by default. `OptimizationResult` reports `conversion_status`, `optimization_status`, `converted_path`, and `cbr_source_removed` separately. If optimization fails after conversion, the verified `.cbz` remains usable and the `.cbr` original is retained.
4. **History & savings tracking:** `OptimizationService` persists every preview, write, skipped, and failed run in the shared Core SQLite database (`forgeoptimize_history`).

## Flow Plugin (`optimize.images`)

ForgeOptimize is registered in `comicforge.modules.flow_plugins.builtins()` as `optimize.images` (defaulting to lossless WebP; set `"mode": "lossy"` and `"allow_lossy": true` only when explicitly opting into lossy writes):

```json
{
  "id": "optimize-library",
  "version": 1,
  "steps": [
    {
      "id": "opt",
      "plugin": "optimize.images",
      "settings": {
        "target_format": "webp",
        "mode": "lossless",
        "allow_lossy": false,
        "cover_policy": "preserve",
        "min_savings_percent": 5.0,
        "min_savings_bytes": 65536
      }
    }
  ]
}
```

## Explicit Selection, Batches, and Observer Mode (#151)

- **Enabling ForgeOptimize alone schedules nothing:** Setting `modules.forgeoptimize = true` only exposes the ForgeOptimize controls and `/api/optimize/*` endpoints. It enqueues zero jobs and starts zero writes on its own.
- **Explicit selection scopes:**
  - `archives`: individual archive paths inside registered libraries.
  - `series`: one or more series folder prefixes inside one registered library.
  - `reading_list`: an existing Kavita reading list (read-only; uses ForgeSync when available, otherwise `KavitaClient` read-only endpoints). Items are resolved to confirmed local archive identities, deduplicated, and any missing or ambiguous matches are reported under `unresolved` without modifying Kavita lists or reading progress.
  - `library`: explicit full-library scope for one registered library.
  - All scopes support an optional `max_archives` cap for trial runs.
- **Preview-first & write confirmation:** Previewing a selection reports `eligible_count`, `skipped_count`, and `unresolved_count`. Starting a write batch is a separate explicit action requiring `confirm_write=true` (and `allow_lossy=true` if lossy compression is chosen). Optional `keep_originals=true` saves pre-optimization copies inside the state directory (`archive-state/optimize-originals/...`) without cluttering comic libraries.
- **Resumable isolated execution:** Batch progress is persisted in SQLite, supports pause/resume across restarts without repeating completed items, skips unchanged archives already processed with the same profile, defers archives with active ForgeTag jobs, and runs on a dedicated single-worker loop isolated from ForgeTag cycles while sharing Core archive locks.
- **Per-library Observer mode:** Off by default per registered library (`optimize.observers.<library_id>`). Starts in preview; automatic writes require explicit `write_authorized=true` for that library and profile (and `allow_lossy=true` for lossy). On restart, resumes the saved queue and reconciles new settled arrivals at higher priority than remaining backfill without restarting backfill. Turning Observer mode off immediately stops new scheduling and pauses queued work while letting any active atomic write finish safely.
