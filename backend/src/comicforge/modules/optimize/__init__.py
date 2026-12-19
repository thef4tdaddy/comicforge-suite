"""Lossless archive conversion and quality-first artwork optimization."""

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
    "BenchmarkEntry",
    "OptimizationProfile",
    "OptimizationResult",
    "OptimizationService",
    "PageOutcome",
    "benchmark_archive",
    "default_benchmark_profiles",
    "optimize_archive",
]
