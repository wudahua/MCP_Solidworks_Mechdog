"""STEP-to-native FeatureManager reverse engineering framework (Phase 0 + Phase 1 + Phase 2 quiddity fusion)."""
from .report import (
    Observation,
    Hypothesis,
    Operation,
    build_step_reverse_report,
    classify_reverse_status,
)
from .corpus import BENCHMARK_PARTS, sha256_file
from .quiddity_adapter import (
    is_quiddity_available,
    quiddity_version,
    analyze_step_with_quiddity,
    fuse_brep_and_quiddity,
)
from .pipeline import run_step_to_sldprt

__all__ = [
    "Observation",
    "Hypothesis",
    "Operation",
    "build_step_reverse_report",
    "classify_reverse_status",
    "BENCHMARK_PARTS",
    "sha256_file",
    "is_quiddity_available",
    "quiddity_version",
    "analyze_step_with_quiddity",
    "fuse_brep_and_quiddity",
    "run_step_to_sldprt",
]
