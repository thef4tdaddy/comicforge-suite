# ForgeOptimize — Quality-First Image Optimization

ForgeOptimize reduces digital comic archive size while preserving artwork dimensions, cover quality, page order, `ComicInfo.xml`, and non-image members. It reuses ForgeCore's shared archive inspection/locking/atomic replacement (`comicforge.core.archive`) and the lossless CBR-to-CBZ conversion service (`comicforge.modules.optimize.cbr`).

## Reader Compatibility & Default Selection

| Target Format | Kavita | Komga | Panels / CDisplayEx / Mihon | Notes |
| --- | --- | --- | --- | --- |
| **WebP** (default) | Supported | Supported | Supported | Best compression ratio for both lossy (`q=85`) and pixel-exact lossless modes. |
| **JPEG** | Supported | Supported | Supported | Optional fallback for legacy readers; skips alpha-channel PNGs rather than dropping transparency. |
| **PNG** | Supported | Supported | Supported | Lossless-only recompression (`optimize=True, compress_level=9`). |

### Synthetic Dry-Run Benchmark

Measured with `benchmark_archive()` on a synthetic 4-page 512×768 mixed CBZ (PNG cover, PNG interior, high-bitrate JPEG interior, already-WebP interior, plus `ComicInfo.xml`; no copyrighted comic art):

| Profile | Bytes Before | Bytes After | Saved | Pages Converted | Avg PSNR |
| --- | ---: | ---: | ---: | ---: | ---: |
| `webp-lossless` | 146,106 | 101,189 | 30.74% | 3 | Pixel-exact |
| `webp-q85-preserve-cover` | 146,106 | 45,858 | 68.61% | 2 | 37.40 dB |
| `webp-q90-preserve-cover` | 146,106 | 52,042 | 64.38% | 2 | 37.53 dB |
| `jpeg-q88-preserve-cover` | 146,106 | 146,106 | 0.00% (skipped) | 0 | — |

Based on this benchmark and reader compatibility:
- **Default target format:** `webp`
- **Default mode & quality:** `lossy` at `quality=85` with a `min_psnr_db=35.0` per-page quality floor (pages below threshold keep their original bytes).
- **Default cover policy:** `preserve` (page 0 is kept byte-for-byte identical unless explicitly configured to `lossless` or `same`).
- **Default dimensions:** `preserve_dimensions=True` (no silent downscaling).
- **Default savings thresholds:** `min_savings_percent=5.0` and `min_savings_bytes=65536`.
- **Generational protection:** `skip_already_target_format=True` skips pages already in the target format.

## Safety Guarantees

1. **Preview by default:** `optimize_archive(..., write=False)` and `OptimizationService.run(..., write=False)` never modify files on disk.
2. **Fail-closed verification:** Before atomic replacement through `archive.replace_archive()`, ForgeOptimize verifies:
   - Archive integrity and bounds (`archive.inspect_archive`)
   - Byte-identical `ComicInfo.xml`, ZIP comment, and non-image members
   - Identical page count and page order
   - Full decode and dimension check of every converted page
   - Minimum byte and percentage savings thresholds
   - Unchanged source identity under the shared Core per-file writer lock
3. **CBR handling:** `.cbr` files are never extracted directly by the image optimizer; preview reports `cbr_conversion_required_first`, and write mode delegates to `comicforge.modules.optimize.cbr.convert_cbr()` (retaining the source `.cbr` unless `remove_cbr_source=True` is explicitly set).
4. **History & savings tracking:** `OptimizationService` persists every preview, write, skipped, and failed run in the shared Core SQLite database (`forgeoptimize_history`).

## Flow Plugin (`optimize.images`)

ForgeOptimize is registered in `comicforge.modules.flow_plugins.builtins()` as `optimize.images`:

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
        "mode": "lossy",
        "quality": 85,
        "cover_policy": "preserve",
        "min_savings_percent": 5.0,
        "min_savings_bytes": 65536,
        "min_psnr_db": 35.0
      }
    }
  ]
}
```
