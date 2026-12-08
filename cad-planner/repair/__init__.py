"""Stage 3 bounded structured repair loop for MCP_Solidworks_Mechdog."""
from .engine import (
    ALLOWED_EXTRUDE_FIELDS,
    PATCH_SCHEMA_VERSION,
    apply_patch,
    build_patch_proposal,
    canonical_sha256,
    diagnose_validation_failure,
    validate_patch_safety_gate,
)
from .session import (
    MAX_REPAIR_ROUNDS,
    RepairLedger,
    run_repair_session,
    verify_cached_verdict,
)

__all__ = [
    "ALLOWED_EXTRUDE_FIELDS",
    "MAX_REPAIR_ROUNDS",
    "PATCH_SCHEMA_VERSION",
    "RepairLedger",
    "apply_patch",
    "build_patch_proposal",
    "canonical_sha256",
    "diagnose_validation_failure",
    "run_repair_session",
    "validate_patch_safety_gate",
    "verify_cached_verdict",
]
