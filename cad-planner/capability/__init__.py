"""Stage 4 Capability Registry: 6-stage capability matrix with source-hash drift detection."""
from .registry import STAGE_ORDER, build_capability_registry

__all__ = ["STAGE_ORDER", "build_capability_registry"]
