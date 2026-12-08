"""Deterministic diagnosis, structured Patch Proposal, and Safety Gate (Stage 3).

Supports Mechdog's verified extrude parameter failure slice (depth, reversed,
thin_thickness) without hardcoding any fixed sample dimensions or paths.
Every patch is strictly bound to input_sha256, expected_sha256, target node_id,
old_value, new_value, failed_metrics, and affected_dependencies.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import sys
from typing import Any

PATCH_SCHEMA_VERSION = "mechdog-patch/1"
ALLOWED_EXTRUDE_FIELDS = frozenset({"depth", "reversed", "thin_thickness"})
_REQUIRED_PROPOSAL_KEYS = frozenset({
    "schema_version",
    "input_sha256",
    "expected_sha256",
    "failed_metrics",
    "changes",
    "affected_dependencies",
    "rationale",
})
_REQUIRED_CHANGE_KEYS = frozenset({"node_id", "field", "old_value", "new_value"})


def canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_positive_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _validate_ir_graph(graph: dict[str, Any]) -> list[str]:
    compiler_dir = os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "compiler", "solidworks")
    )
    if compiler_dir not in sys.path:
        sys.path.insert(0, compiler_dir)
    from pycompiler.ir_schema import validate as ir_validate
    return list(ir_validate(graph))


def _modeling_extrude_nodes(graph: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = graph.get("nodes") or []
    return [n for n in nodes if isinstance(n, dict) and n.get("type") == "extrude"]


def _affected_dependencies(graph: dict[str, Any], target_ids: set[str]) -> list[str]:
    nodes = graph.get("nodes") or []
    deps: list[str] = []
    seen_target = False
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        if nid in target_ids:
            seen_target = True
            continue
        if seen_target and isinstance(nid, str):
            deps.append(nid)
    return deps


def diagnose_validation_failure(
    graph: dict[str, Any],
    validation_report: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically diagnose supported extrude parameter failures from a Stage 1 report.

    Returns:
        {"repairable": bool, "status": "REPAIRABLE"|"MANUAL_REVIEW",
         "changes": [...], "failed_metrics": [...], "reason": str}
    """
    verdict = validation_report.get("verdict")
    if verdict == "PASS":
        return {"repairable": False, "status": "VERIFIED", "changes": [], "failed_metrics": [], "reason": "already verified"}
    if verdict != "FAIL":
        return {
            "repairable": False,
            "status": "MANUAL_REVIEW",
            "changes": [],
            "failed_metrics": [],
            "reason": f"validation verdict is {verdict!r} (not deterministic FAIL); escalating to manual review",
        }

    metrics = validation_report.get("metrics") or []
    failed = [m for m in metrics if m.get("status") == "FAIL"]
    failed_names = [m["metric"] for m in failed]
    extrudes = _modeling_extrude_nodes(graph)
    if not extrudes:
        return {
            "repairable": False,
            "status": "MANUAL_REVIEW",
            "changes": [],
            "failed_metrics": failed_names,
            "reason": "graph has no extrude node in supported repair slice",
        }

    # Block automatic repair if provenance/identity/topology/feature sequence failed.
    blocking_prefixes = (
        "distinct_document",
        "server_instance_consistent",
        "source_snapshot_sha256",
        "source_file_sha256",
        "configuration_match",
        "topology.",
        "feature_records_unique",
        "features.modeling_types_order",
    )
    blocking = [name for name in failed_names if any(name == p or name.startswith(p) for p in blocking_prefixes)]
    if blocking:
        return {
            "repairable": False,
            "status": "MANUAL_REVIEW",
            "changes": [],
            "failed_metrics": failed_names,
            "reason": f"non-parametric failure outside safe repair scope: {blocking}",
        }

    changes: list[dict[str, Any]] = []
    seen_targets: set[tuple[str, str]] = set()

    def _add_change(node: dict[str, Any], field: str, old_val: Any, new_val: Any):
        key = (node["id"], field)
        if key not in seen_targets:
            seen_targets.add(key)
            changes.append({
                "node_id": node["id"],
                "field": field,
                "old_value": old_val,
                "new_value": new_val,
            })

    # 1. Direct feature parameter mismatches: feature[idx].extrude.depth / thin_thickness
    # Note: SolidWorks feature-tree indices include non-extrude/annotation items before the
    # extrude feature (e.g. feature[4] on a single-extrude part), so map distinct extrude
    # feature indices in order onto `extrudes` rather than indexing `extrudes[fidx]` directly.
    extrude_metric_indices = sorted({
        int(mm.group(1))
        for mm in (re.fullmatch(r"feature\[(\d+)\]\.extrude\..+", m["metric"]) for m in metrics)
        if mm
    })
    fidx_to_extrude = {
        fidx: extrudes[pos]
        for pos, fidx in enumerate(extrude_metric_indices)
        if pos < len(extrudes)
    }

    for m in failed:
        match = re.fullmatch(r"feature\[(\d+)\]\.extrude\.(depth|thin_thickness)", m["metric"])
        if not match:
            continue
        fidx = int(match.group(1))
        field = match.group(2)
        node = fidx_to_extrude.get(fidx)
        if node is None and len(extrudes) == 1:
            node = extrudes[0]
        if node is None:
            continue
        expected_val = m.get("expected")
        if not _is_positive_finite(expected_val):
            continue
        if field == "depth" and node.get("end") == "blind" and _is_positive_finite(node.get("depth")):
            _add_change(node, "depth", node["depth"], float(expected_val))
        elif field == "thin_thickness" and node.get("thin") is True and _is_positive_finite(node.get("thin_thickness")):
            _add_change(node, "thin_thickness", node["thin_thickness"], float(expected_val))

    # 2. Orientation / reversed flip diagnosis (single-extrude blind part where CG/bbox flipped sign)
    if len(extrudes) == 1 and extrudes[0].get("end") == "blind":
        node = extrudes[0]
        by_name = {m["metric"]: m for m in metrics}
        flipped_axes = []
        for axis in ("x", "y", "z"):
            cg_m = by_name.get(f"mass.cg.{axis}")
            min_m = by_name.get(f"bbox.min_{axis}")
            max_m = by_name.get(f"bbox.max_{axis}")
            if (
                cg_m and cg_m.get("status") == "FAIL"
                and isinstance(cg_m.get("expected"), (int, float))
                and isinstance(cg_m.get("actual"), (int, float))
                and abs(cg_m["expected"]) > 1e-6
                and cg_m["expected"] * cg_m["actual"] < 0
                and min_m and max_m
                and (min_m.get("status") == "FAIL" or max_m.get("status") == "FAIL")
            ):
                flipped_axes.append(axis)
        if len(flipped_axes) == 1:
            old_rev = bool(node.get("reversed", False))
            _add_change(node, "reversed", old_rev, not old_rev)

        # Fallback depth diagnosis from single-axis bbox extent mismatch when feature param wasn't reported
        if not any(c["field"] == "depth" for c in changes):
            extent_fails = [
                by_name[k] for k in ("bbox.dx", "bbox.dy", "bbox.dz")
                if k in by_name and by_name[k].get("status") == "FAIL"
                and _is_positive_finite(by_name[k].get("expected"))
                and _is_positive_finite(by_name[k].get("actual"))
            ]
            if len(extent_fails) == 1 and _is_positive_finite(node.get("depth")):
                ef = extent_fails[0]
                if abs(float(ef["actual"]) - float(node["depth"])) <= 1e-4:
                    _add_change(node, "depth", node["depth"], float(ef["expected"]))

    if not changes:
        return {
            "repairable": False,
            "status": "MANUAL_REVIEW",
            "changes": [],
            "failed_metrics": failed_names,
            "reason": "no deterministic extrude patch could be derived from failed metrics",
        }

    return {
        "repairable": True,
        "status": "REPAIRABLE",
        "changes": changes,
        "failed_metrics": failed_names,
        "reason": "derived deterministic extrude parameter patch from failed validation metrics",
    }


def build_patch_proposal(
    graph: dict[str, Any],
    diagnosis: dict[str, Any],
    expected_sha256: str,
) -> dict[str, Any]:
    changes = copy.deepcopy(diagnosis.get("changes") or [])
    target_ids = {c["node_id"] for c in changes if isinstance(c, dict) and "node_id" in c}
    return {
        "schema_version": PATCH_SCHEMA_VERSION,
        "input_sha256": canonical_sha256(graph),
        "expected_sha256": expected_sha256,
        "failed_metrics": list(diagnosis.get("failed_metrics") or []),
        "changes": changes,
        "affected_dependencies": _affected_dependencies(graph, target_ids),
        "rationale": diagnosis.get("reason") or "deterministic extrude parameter repair",
    }


def validate_patch_safety_gate(
    graph: dict[str, Any],
    proposal: dict[str, Any],
    expected_sha256: str,
) -> tuple[bool, list[str]]:
    """Strict Safety Gate: rejects extra keys, wrong hashes, wrong old_value, out-of-scope edits, or invalid IR."""
    errors: list[str] = []
    if not isinstance(proposal, dict):
        return False, ["proposal must be a dict"]

    extra_keys = set(proposal.keys()) - _REQUIRED_PROPOSAL_KEYS
    missing_keys = _REQUIRED_PROPOSAL_KEYS - set(proposal.keys())
    if extra_keys:
        errors.append(f"unexpected proposal fields: {sorted(extra_keys)}")
    if missing_keys:
        errors.append(f"missing proposal fields: {sorted(missing_keys)}")
    if errors:
        return False, errors

    if proposal["schema_version"] != PATCH_SCHEMA_VERSION:
        errors.append(f"unsupported patch schema_version: {proposal['schema_version']!r}")

    actual_input_sha = canonical_sha256(graph)
    if proposal["input_sha256"] != actual_input_sha:
        errors.append(f"input_sha256 mismatch: expected {actual_input_sha}, got {proposal['input_sha256']!r}")
    if proposal["expected_sha256"] != expected_sha256:
        errors.append(f"expected_sha256 mismatch: expected {expected_sha256}, got {proposal['expected_sha256']!r}")
    if not isinstance(proposal["failed_metrics"], list) or not proposal["failed_metrics"]:
        errors.append("failed_metrics must be a non-empty list")

    changes = proposal["changes"]
    if not isinstance(changes, list) or not changes:
        errors.append("changes must be a non-empty list")
        return False, errors

    nodes_by_id = {
        n["id"]: n for n in (graph.get("nodes") or [])
        if isinstance(n, dict) and isinstance(n.get("id"), str)
    }
    for idx, ch in enumerate(changes):
        if not isinstance(ch, dict):
            errors.append(f"changes[{idx}] must be an object")
            continue
        c_extra = set(ch.keys()) - _REQUIRED_CHANGE_KEYS
        c_missing = _REQUIRED_CHANGE_KEYS - set(ch.keys())
        if c_extra:
            errors.append(f"changes[{idx}] has unexpected fields: {sorted(c_extra)}")
            continue
        if c_missing:
            errors.append(f"changes[{idx}] missing fields: {sorted(c_missing)}")
            continue

        nid = ch["node_id"]
        field = ch["field"]
        old_val = ch["old_value"]
        new_val = ch["new_value"]

        node = nodes_by_id.get(nid)
        if node is None:
            errors.append(f"changes[{idx}] unknown node_id: {nid!r}")
            continue
        if node.get("type") != "extrude":
            errors.append(f"changes[{idx}] node {nid!r} type {node.get('type')!r} is outside allowed repair scope")
            continue
        if field not in ALLOWED_EXTRUDE_FIELDS:
            errors.append(f"changes[{idx}] field {field!r} is outside allowed repair whitelist")
            continue

        if field == "reversed":
            current_val = bool(node.get("reversed", False))
            if type(old_val) is not bool or old_val != current_val:
                errors.append(f"changes[{idx}] old_value mismatch for reversed: actual={current_val!r}, got={old_val!r}")
            if type(new_val) is not bool or new_val == current_val:
                errors.append(f"changes[{idx}] new_value for reversed must be opposite bool")
        else:
            if field == "depth" and node.get("end") != "blind":
                errors.append(f"changes[{idx}] depth repair only permitted on blind extrude")
            if field == "thin_thickness" and node.get("thin") is not True:
                errors.append(f"changes[{idx}] thin_thickness repair only permitted on thin extrude")
            current_val = node.get(field)
            if not _is_positive_finite(old_val) or not _is_positive_finite(current_val) or abs(float(old_val) - float(current_val)) > 1e-12:
                errors.append(f"changes[{idx}] old_value mismatch for {field}: actual={current_val!r}, got={old_val!r}")
            if not _is_positive_finite(new_val):
                errors.append(f"changes[{idx}] new_value for {field} must be a positive finite number")
            elif _is_positive_finite(current_val) and abs(float(new_val) - float(current_val)) <= 1e-12:
                errors.append(f"changes[{idx}] new_value equals current value (no-op patch rejected)")

    if errors:
        return False, errors

    patched = apply_patch(graph, proposal)
    ir_errors = _validate_ir_graph(patched)
    if ir_errors:
        return False, [f"patched IR failed schema validation: {e}" for e in ir_errors]

    return True, []


def apply_patch(graph: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-copied patched graph; never mutates the input graph."""
    patched = copy.deepcopy(graph)
    nodes_by_id = {
        n["id"]: n for n in (patched.get("nodes") or [])
        if isinstance(n, dict) and isinstance(n.get("id"), str)
    }
    for ch in proposal["changes"]:
        nodes_by_id[ch["node_id"]][ch["field"]] = ch["new_value"]
    return patched
