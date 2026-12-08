"""Stage 4 Verified Model Cost Metering.

Strict accounting rules:
- Failed, MANUAL_REVIEW, and UNKNOWN runs STILL enter the numerator (total consumption).
- Denominator counts strictly VERIFIED runs (deduplicated by run_id).
- Missing/non-finite readings keep the affected total & unit cost as "UNKNOWN"
  while reporting `known_subtotal` separately — NEVER coerced to 0.
- Zero verified runs yields "UNKNOWN" for all per-verified-model unit costs.
"""
from __future__ import annotations

import math
from typing import Any

_METRIC_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "duration_s",
    "ai_calls",
    "exec_ops",
    "repair_rounds",
)


def _is_nonneg_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def compute_cost_report(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate cost metrics across a list of run records."""
    if not isinstance(runs, list):
        raise ValueError("runs must be a list of run dicts")

    verified_ids: set[str] = set()
    failed_or_unverified = 0
    totals: dict[str, Any] = {}
    known_subtotals: dict[str, float] = {}
    missing_counts: dict[str, int] = {}

    for key in _METRIC_KEYS:
        known = 0.0
        missing = 0
        for r in runs:
            val = r.get(key) if isinstance(r, dict) else None
            if _is_nonneg_finite(val):
                known += float(val)
            else:
                missing += 1
        known_subtotals[key] = known
        missing_counts[key] = missing
        totals[key] = "UNKNOWN" if (missing > 0 or not runs) else known

    # Combined total_tokens (prompt + completion)
    if totals["prompt_tokens"] != "UNKNOWN" and totals["completion_tokens"] != "UNKNOWN":
        totals["total_tokens"] = totals["prompt_tokens"] + totals["completion_tokens"]
    else:
        totals["total_tokens"] = "UNKNOWN"
    known_subtotals["total_tokens"] = known_subtotals["prompt_tokens"] + known_subtotals["completion_tokens"]

    for idx, r in enumerate(runs):
        if not isinstance(r, dict):
            failed_or_unverified += 1
            continue
        rid = str(r.get("run_id") or f"anon-{idx}")
        if r.get("verified") is True:
            verified_ids.add(rid)
        else:
            failed_or_unverified += 1

    verified_count = len(verified_ids)
    unit_cost: dict[str, Any] = {}
    for key in (*_METRIC_KEYS, "total_tokens"):
        if verified_count == 0 or totals[key] == "UNKNOWN":
            unit_cost[key] = "UNKNOWN"
        else:
            unit_cost[key] = totals[key] / verified_count

    return {
        "schema_version": "mechdog-cost/1",
        "total_runs": len(runs),
        "verified_count": verified_count,
        "failed_or_unverified_runs": failed_or_unverified,
        "totals": totals,
        "known_subtotals": known_subtotals,
        "missing_counts": missing_counts,
        "cost_per_verified_model": unit_cost,
    }
