"""Stage 4 Replayable Run Records.

Captures run_id, IR hash, versions, raw operation requests/responses, stop points,
artifacts, and independent validation verdicts. Explicitly enforces that
N identical replays (replay_consistent=True) do NOT automatically imply
engineering_verified=True unless independent validation passed on every run.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from typing import Any


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_run_record(
    run_id: str,
    graph: dict[str, Any],
    operations: list[dict[str, Any]],
    validation_report: dict[str, Any] | None,
    *,
    server_version: str,
    exe_sha256: str | None = None,
    stop_reason: str | None = None,
    artifacts: dict[str, Any] | None = None,
    measured_readback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a self-contained replayable run record."""
    verdict = (validation_report or {}).get("verdict") if isinstance(validation_report, dict) else "UNKNOWN"
    return {
        "schema_version": "mechdog-run-record/1",
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "ir_sha256": _canonical_sha256(graph),
        "server_version": server_version,
        "exe_sha256": exe_sha256,
        "stop_reason": stop_reason,
        "operation_count": len(operations),
        "operations": copy.deepcopy(operations),
        "artifacts": copy.deepcopy(artifacts or {}),
        "measured_readback": copy.deepcopy(measured_readback or {}),
        "validation_verdict": verdict or "UNKNOWN",
        "engineering_verified": verdict == "PASS",
    }


def compare_replay_runs(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare N replay run records; keeps replay_consistent distinct from engineering_verified."""
    if len(records) < 2:
        return {
            "run_count": len(records),
            "replay_consistent": False,
            "engineering_verified": False,
            "reason": "at least 2 run records required for replay comparison",
        }

    ir_hashes = {r.get("ir_sha256") for r in records}
    readback_hashes = {_canonical_sha256(r.get("measured_readback") or {}) for r in records}
    verdicts = [r.get("validation_verdict", "UNKNOWN") for r in records]
    all_have_readback = all(bool(r.get("measured_readback")) for r in records)

    replay_consistent = len(ir_hashes) == 1 and len(readback_hashes) == 1 and all_have_readback
    # 3 identical runs with UNKNOWN or FAIL verdict are NEVER engineering_verified!
    engineering_verified = replay_consistent and all(v == "PASS" for v in verdicts)

    return {
        "run_count": len(records),
        "ir_sha256_unique_count": len(ir_hashes),
        "readback_unique_count": len(readback_hashes),
        "verdicts": verdicts,
        "replay_consistent": replay_consistent,
        "engineering_verified": engineering_verified,
        "note": (
            "consistent and independently verified"
            if engineering_verified
            else (
                "replay outputs are identical, but NOT engineering verified (validation != PASS)"
                if replay_consistent
                else "replay runs differ or lack measured readback"
            )
        ),
    }
