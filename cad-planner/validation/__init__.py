"""Independent dual-mode CAD validation engine for MCP_Solidworks_Mechdog (Stage 1)."""
from .engine import (
    DEFAULT_TOLERANCES,
    FIELD_STATUSES,
    METRIC_STATUSES,
    POLICY_VERSION_ROUNDTRIP,
    POLICY_VERSION_SPEC,
    canonical_snapshot_sha256,
    validate_against_spec,
    validate_roundtrip_evidence,
)

__all__ = [
    "DEFAULT_TOLERANCES",
    "FIELD_STATUSES",
    "METRIC_STATUSES",
    "POLICY_VERSION_ROUNDTRIP",
    "POLICY_VERSION_SPEC",
    "canonical_snapshot_sha256",
    "validate_against_spec",
    "validate_roundtrip_evidence",
]
