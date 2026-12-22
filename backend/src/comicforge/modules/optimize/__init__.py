"""Lossless archive conversion and quality-first artwork optimization."""

from comicforge.modules.optimize.batches import (
    OPTIMIZE_JOB_KINDS,
    OPTIMIZE_MANUAL_KIND,
    OPTIMIZE_OBSERVER_KIND,
    OptimizationBatchService,
    profile_fingerprint,
)
from comicforge.modules.optimize.images import (
    BenchmarkEntry,
    OptimizationProfile,
    OptimizationResult,
    OptimizationService,
    PageOutcome,
    benchmark_archive,
    default_benchmark_profiles,
    optimize_archive,
)

__all__ = [
    "OPTIMIZE_JOB_KINDS",
    "OPTIMIZE_MANUAL_KIND",
    "OPTIMIZE_OBSERVER_KIND",
    "BenchmarkEntry",
    "OptimizationBatchService",
    "OptimizationProfile",
    "OptimizationResult",
    "OptimizationService",
    "PageOutcome",
    "benchmark_archive",
    "default_benchmark_profiles",
    "optimize_archive",
    "profile_fingerprint",
]
