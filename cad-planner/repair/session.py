"""Persistent 2-round repair session ledger and bounded orchestrator (Stage 3).

Preserves all Section 7.3 constraints:
- Maximum 2 rounds persisted on disk (`ledger.json`); changing `run_id` or restarting
  from a failed child graph NEVER resets budget (child hashes map back to root lineage).
- Duplicate patch proposals are rejected without replaying COM.
- Timeouts, exceptions, and UNKNOWN revalidation verdicts consume budget and escalate
  to MANUAL_REVIEW (never treated as unexecuted).
- Cached VERIFIED verdicts are revoked if input or output file bytes change.
- Disk persistence reuses Stage 0's Windows atomic replace with bounded retry.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from .engine import (
    apply_patch,
    build_patch_proposal,
    canonical_sha256,
    diagnose_validation_failure,
    validate_patch_safety_gate,
)

MAX_REPAIR_ROUNDS = 2


def _atomic_write_text(path: str, text: str) -> None:
    adapter_dir = os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "adapters", "claude")
    )
    if adapter_dir not in sys.path:
        sys.path.insert(0, adapter_dir)
    from atomic_io import atomic_write_text
    atomic_write_text(path, text)


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class RepairLedger:
    """Persistent lineage-keyed repair budget & history stored atomically in ledger.json."""

    def __init__(self, ledger_path: str):
        self.path = os.path.abspath(ledger_path)
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if os.path.isfile(self.path):
            with open(self.path, "r", encoding="utf-8-sig") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                loaded.setdefault("lineages", {})
                loaded.setdefault("child_to_root", {})
                return loaded
        return {"schema_version": "mechdog-repair-ledger/1", "lineages": {}, "child_to_root": {}}

    def save(self) -> None:
        payload = json.dumps(self.data, ensure_ascii=False, indent=2)
        _atomic_write_text(self.path, payload)

    def resolve_lineage_key(self, graph_sha: str, expected_sha: str) -> str:
        """Map any known child graph back to its original root lineage so budget cannot be reset."""
        child_key = f"{graph_sha}:{expected_sha}"
        root_key = self.data["child_to_root"].get(child_key)
        if root_key and root_key in self.data["lineages"]:
            return root_key
        if child_key not in self.data["lineages"]:
            self.data["lineages"][child_key] = {
                "root_graph_sha256": graph_sha,
                "expected_sha256": expected_sha,
                "rounds_consumed": 0,
                "patch_fingerprints": [],
                "child_graph_hashes": [],
                "history": [],
                "verified_cache": None,
            }
            self.data["child_to_root"][child_key] = child_key
        return child_key

    def register_child(self, root_key: str, child_graph_sha: str, expected_sha: str) -> None:
        child_key = f"{child_graph_sha}:{expected_sha}"
        self.data["child_to_root"][child_key] = root_key
        entry = self.data["lineages"][root_key]
        if child_graph_sha not in entry["child_graph_hashes"]:
            entry["child_graph_hashes"].append(child_graph_sha)


def verify_cached_verdict(
    ledger: RepairLedger,
    root_key: str,
    input_path: str,
    output_path: str,
) -> dict[str, Any]:
    """Check cached VERIFIED record against live disk bytes; revoke immediately if bytes changed."""
    entry = ledger.data["lineages"].get(root_key)
    if not entry or not entry.get("verified_cache"):
        return {"valid": False, "status": "NONE", "reason": "no cached verified record"}

    cache = entry["verified_cache"]
    if not os.path.isfile(input_path) or not os.path.isfile(output_path):
        entry["verified_cache"] = None
        ledger.save()
        return {"valid": False, "status": "REVOKED", "reason": "cached input or output file no longer exists"}

    cur_in = _file_sha256(input_path)
    cur_out = _file_sha256(output_path)
    if cur_in != cache.get("input_file_sha256") or cur_out != cache.get("output_file_sha256"):
        entry["verified_cache"] = None
        ledger.save()
        return {
            "valid": False,
            "status": "REVOKED",
            "reason": "input or output file bytes changed since verification; cached VERIFIED revoked",
        }
    return {"valid": True, "status": "VERIFIED", "cache": copy.deepcopy(cache)}


def run_repair_session(
    graph: dict[str, Any],
    initial_validation_report: dict[str, Any],
    expected_sha256: str,
    rebuild_and_validate_fn: Callable[[dict[str, Any], int], dict[str, Any]],
    session_dir: str,
    *,
    run_id: str | None = None,
    max_rounds: int = MAX_REPAIR_ROUNDS,
    source_input_path: str | None = None,
) -> dict[str, Any]:
    """Run bounded Diagnose -> Patch -> Safety Gate -> Fresh Rebuild -> Revalidate loop.

    `rebuild_and_validate_fn(patched_graph, round_index)` must rebuild in a dedicated fresh
    document (never overwriting source files) and return a Stage 1 validation report dict.
    """
    abs_dir = os.path.abspath(session_dir)
    os.makedirs(abs_dir, exist_ok=True)
    effective_max = min(max(1, int(max_rounds)), MAX_REPAIR_ROUNDS)
    rid = run_id or str(uuid.uuid4())

    ledger = RepairLedger(os.path.join(abs_dir, "ledger.json"))
    current_graph = copy.deepcopy(graph)
    current_report = copy.deepcopy(initial_validation_report)
    root_key = ledger.resolve_lineage_key(canonical_sha256(current_graph), expected_sha256)
    entry = ledger.data["lineages"][root_key]

    if current_report.get("verdict") == "PASS":
        return {
            "status": "VERIFIED",
            "run_id": rid,
            "root_lineage": root_key,
            "rounds_consumed": entry["rounds_consumed"],
            "max_rounds": effective_max,
            "final_graph": current_graph,
            "final_validation": current_report,
            "rounds": [],
            "reason": "initial validation already passed",
        }

    session_rounds: list[dict[str, Any]] = []
    final_status = "MANUAL_REVIEW"
    final_reason = ""

    while True:
        if entry["rounds_consumed"] >= effective_max:
            final_status = "MANUAL_REVIEW"
            final_reason = f"repair budget exhausted ({entry['rounds_consumed']}/{effective_max} rounds consumed)"
            break

        diagnosis = diagnose_validation_failure(current_graph, current_report)
        if not diagnosis.get("repairable"):
            final_status = "MANUAL_REVIEW"
            final_reason = diagnosis.get("reason") or "failure is not deterministically repairable"
            break

        proposal = build_patch_proposal(current_graph, diagnosis, expected_sha256)
        gate_ok, gate_errors = validate_patch_safety_gate(current_graph, proposal, expected_sha256)
        if not gate_ok:
            final_status = "MANUAL_REVIEW"
            final_reason = "safety gate rejected patch proposal: " + "; ".join(gate_errors)
            session_rounds.append({
                "round": entry["rounds_consumed"] + 1,
                "status": "REJECTED_BY_SAFETY_GATE",
                "proposal": proposal,
                "gate_errors": gate_errors,
            })
            break

        fp = canonical_sha256(proposal["changes"])
        if fp in entry["patch_fingerprints"]:
            final_status = "MANUAL_REVIEW"
            final_reason = f"duplicate patch proposal rejected without replay (fingerprint={fp[:12]})"
            session_rounds.append({
                "round": entry["rounds_consumed"] + 1,
                "status": "DUPLICATE_PROPOSAL_REJECTED",
                "proposal": proposal,
            })
            break

        # Consume 1 budget round BEFORE executing COM so timeouts/crashes/UNKNOWN always count!
        round_num = entry["rounds_consumed"] + 1
        entry["rounds_consumed"] = round_num
        entry["patch_fingerprints"].append(fp)

        patched_graph = apply_patch(current_graph, proposal)
        patched_sha = canonical_sha256(patched_graph)
        ledger.register_child(root_key, patched_sha, expected_sha256)

        round_dir = os.path.join(abs_dir, f"run-{rid[:8]}-round-{round_num}")
        os.makedirs(round_dir, exist_ok=True)
        patched_graph_path = os.path.join(round_dir, "patched_graph.json")
        proposal_path = os.path.join(round_dir, "patch_proposal.json")
        _atomic_write_text(proposal_path, json.dumps(proposal, ensure_ascii=False, indent=2))
        _atomic_write_text(patched_graph_path, json.dumps(patched_graph, ensure_ascii=False, indent=2))
        ledger.save()

        # Execute dedicated fresh rebuild + independent revalidation
        try:
            reval = rebuild_and_validate_fn(patched_graph, round_num)
        except Exception as ex:
            rec = {
                "round": round_num,
                "run_id": rid,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "patch_fingerprint": fp,
                "patched_graph_sha256": patched_sha,
                "outcome": "ERROR_OR_TIMEOUT",
                "error": f"{type(ex).__name__}: {ex}",
            }
            entry["history"].append(rec)
            ledger.save()
            session_rounds.append(rec)
            final_status = "MANUAL_REVIEW"
            final_reason = f"round {round_num} execution/validation error consumed budget: {type(ex).__name__}: {ex}"
            break

        reval_path = os.path.join(round_dir, "revalidation_report.json")
        _atomic_write_text(reval_path, json.dumps(reval, ensure_ascii=False, indent=2))

        verdict = reval.get("verdict")
        rec = {
            "round": round_num,
            "run_id": rid,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "patch_fingerprint": fp,
            "patched_graph_sha256": patched_sha,
            "patched_graph_path": patched_graph_path,
            "revalidation_path": reval_path,
            "verdict": verdict,
        }
        entry["history"].append(rec)
        session_rounds.append(rec)

        current_graph = patched_graph
        current_report = reval

        if verdict == "PASS":
            if source_input_path and os.path.isfile(source_input_path):
                entry["verified_cache"] = {
                    "run_id": rid,
                    "round": round_num,
                    "input_file_sha256": _file_sha256(source_input_path),
                    "output_file_sha256": _file_sha256(patched_graph_path),
                    "patched_graph_path": patched_graph_path,
                }
            ledger.save()
            final_status = "VERIFIED"
            final_reason = f"verified after round {round_num} independent revalidation"
            break

        ledger.save()
        if verdict == "UNKNOWN":
            final_status = "MANUAL_REVIEW"
            final_reason = f"round {round_num} revalidation returned UNKNOWN; budget consumed, escalating to manual review"
            break

        # verdict == "FAIL": continue loop if budget remains, else exit as MANUAL_REVIEW on next check

    result = {
        "status": final_status,
        "run_id": rid,
        "root_lineage": root_key,
        "rounds_consumed": entry["rounds_consumed"],
        "max_rounds": effective_max,
        "final_graph": current_graph,
        "final_validation": current_report,
        "rounds": session_rounds,
        "ledger_path": ledger.path,
        "reason": final_reason,
    }
    _atomic_write_text(
        os.path.join(abs_dir, f"run-{rid[:8]}-summary.json"),
        json.dumps(result, ensure_ascii=False, indent=2),
    )
    return result
