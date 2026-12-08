"""Stage 4 Evidence-aware Context Compiler (L0/L1 default, L2/L3 on-demand)."""
from .engine import CONTEXT_LEVELS, compile_context

__all__ = ["CONTEXT_LEVELS", "compile_context"]
