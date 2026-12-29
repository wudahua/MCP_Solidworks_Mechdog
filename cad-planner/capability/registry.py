"""Stage 4 Capability Registry: tracks Extract/Normalize/IR/Compile/Execute/Validate status
and computes SHA-256 fingerprints of authoritative source files to detect DRIFT."""
from __future__ import annotations

import hashlib
import os
from typing import Any

STAGE_ORDER = ("extract", "normalize", "ir", "compile", "execute", "validate")

# Authoritative source files per stage (relative to repo root).
STAGE_SOURCE_FILES: dict[str, list[str]] = {
    "extract": [
        "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs",
        "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Reference.cs",
    ],
    "normalize": [
        "adapters/claude/thin_ir_mapper.py",
        "adapters/claude/server.py",
    ],
    "ir": [
        "cad-planner/contracts/feature-graph.schema.json",
        "compiler/solidworks/pycompiler/ir_schema.py",
    ],
    "compile": [
        "compiler/solidworks/pycompiler/lowering.py",
        "compiler/solidworks/pycompiler/durable_reference.py",
    ],
    "execute": [
        "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs",
        "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Sketch.cs",
        "execution/solidworks/SolidworksExecution/Infrastructure/SolidWorksInteropResolver.cs",
        "execution/solidworks/SolidworksExecution/Infrastructure/ReferenceDocumentIdentity.cs",
    ],
    "validate": [
        "cad-planner/validation/engine.py",
        "cad-planner/repair/engine.py",
        "cad-planner/repair/session.py",
    ],
}

CAPABILITY_MATRIX: list[dict[str, Any]] = [
    {
        "capability": "extrude_thin_boss_cut",
        "mcp_surface": "exposed",
        "mcp_tools": ["extrude_feature", "submit_feature_graph", "save_analysis", "rebuild_from_ir"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R08/R09/R10/R14/R16",
    },
    {
        "capability": "revolve_ordinary_and_thin",
        "mcp_surface": "exposed",
        "mcp_tools": ["extrude_feature", "submit_feature_graph", "save_analysis", "rebuild_from_ir"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R08/R09/R11 + SW2026 acceptance",
    },
    {
        "capability": "durable_reference_planar_linear",
        "mcp_surface": "exposed",
        "mcp_tools": ["capture_reference_evidence", "build_reference_request", "resolve_durable_reference"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "not_applicable",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R15 + SW2026 acceptance",
    },
    {
        "capability": "bounded_repair_extrude_params",
        "mcp_surface": "exposed",
        "mcp_tools": ["run_bounded_repair", "validate_part_reconstruction"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R16 + SW2026 acceptance",
    },
    {
        "capability": "stage4_cost_drawing_replay",
        "mcp_surface": "exposed",
        "mcp_tools": [
            "compute_cost_report",
            "build_drawing_evidence",
            "validate_drawing_evidence",
            "build_run_record",
            "compare_replay_runs",
            "compile_evidence_context",
            "get_capability_registry",
        ],
        "stages": {
            "extract": "not_applicable",
            "normalize": "offline_verified",
            "ir": "not_applicable",
            "compile": "not_applicable",
            "execute": "not_applicable",
            "validate": "offline_verified",
        },
        "evidence": "Stage 4 offline suite (v0.1.7 MCP exposed)",
    },
    {
        "capability": "surface_s1_3d_sketch_helix",
        "mcp_surface": "exposed",
        "mcp_tools": ["create_3d_sketch", "add_3d_sketch_entity", "create_helix", "submit_feature_graph"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R17/R18 4/4 + R21 reverse extract PASS on SW2024 SP4 (32.4.0)",
    },
    {
        "capability": "surface_s2_guided_sweep_loft",
        "mcp_surface": "exposed",
        "mcp_tools": ["extrude_feature", "submit_feature_graph"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R17/R18 4/4 + R21 reverse extract PASS on SW2024 SP4 (32.4.0)",
    },
    {
        "capability": "surface_s3_native_surface_knit_thicken",
        "mcp_surface": "exposed",
        "mcp_tools": ["surface_feature", "surface_finish_feature", "submit_feature_graph"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R19 4/4 + R21 reverse extract PASS on SW2024 SP4 (32.4.0)",
    },
    {
        "capability": "surface_s4_curved_durable_reference",
        "mcp_surface": "exposed",
        "mcp_tools": ["capture_reference_evidence", "build_reference_request", "resolve_durable_reference"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "not_applicable",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R20 2/2 PASS on SW2024 SP4 (32.4.0)",
    },
    {
        "capability": "deterministic_edge_selection",
        "mcp_surface": "exposed",
        "mcp_tools": ["add_edge_feature", "submit_feature_graph"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "partial",
            "compile": "partial",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R03/R12",
    },
    {
        "capability": "assembly_read_and_write",
        "mcp_surface": "exposed",
        "mcp_tools": ["insert_component", "insert_components", "add_mate", "analyze_assembly", "compare_assemblies"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "partial",
            "compile": "partial",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R04/R05/R12",
    },
    {
        "capability": "shell_feature",
        "mcp_surface": "exposed",
        "mcp_tools": ["shell_feature", "submit_feature_graph"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R03/R06 + koleso regression",
    },
    {
        "capability": "extrude_up_to_body",
        "mcp_surface": "exposed",
        "mcp_tools": ["extrude_feature", "submit_feature_graph"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R03/R06 + koleso regression",
    },
    {
        "capability": "combine_boolean",
        "mcp_surface": "exposed",
        "mcp_tools": ["surface_finish_feature", "submit_feature_graph"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R19/R21",
    },
    {
        "capability": "thin_revolve",
        "mcp_surface": "exposed",
        "mcp_tools": ["extrude_feature", "submit_feature_graph", "save_analysis", "rebuild_from_ir"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R08/R09/R11 + koleso regression",
    },
    {
        "capability": "linear_pattern_second_direction",
        "mcp_surface": "fail_fast_unsupported",
        "mcp_tools": ["create_pattern"],
        "stages": {
            "extract": "not_extracted",
            "normalize": "unsupported",
            "ir": "unsupported",
            "compile": "unsupported",
            "execute": "fail_fast_unsupported",
            "validate": "verified_sw2024",
        },
        "evidence": "R13 (UNSUPPORTED_SECOND_DIRECTION)",
    },
    {
        "capability": "path_mate_create",
        "mcp_surface": "read_only",
        "mcp_tools": ["analyze_assembly"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "read_only",
            "ir": "unsupported",
            "compile": "unsupported",
            "execute": "unsupported",
            "validate": "not_applicable",
        },
        "evidence": "R05 read-only",
    },
    {
        "capability": "component_pattern",
        "mcp_surface": "exposed",
        "mcp_tools": ["create_component_pattern", "analyze_assembly"],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified",
            "ir": "unsupported",
            "compile": "unsupported",
            "execute": "exposed",
            "validate": "not_applicable",
        },
        "evidence": "v0.4.0 create_component_pattern (linear/circular) + R05 read",
    },
    {
        "capability": "curve_pattern",
        "mcp_surface": "exposed",
        "mcp_tools": ["create_pattern", "analyze_model", "submit_feature_graph", "rebuild_from_ir"],
        "stages": {
            "extract": "verified_sw2026",
            "normalize": "verified",
            "ir": "verified",
            "compile": "verified",
            "execute": "verified_sw2026",
            "validate": "verified",
        },
        "evidence": "v0.2.8/v0.3.0/v0.3.5 SW2024+SW2026 live verified",
    },
    {
        "capability": "imported_basebody_reverse",
        "mcp_surface": "exposed",
        "mcp_tools": [
            "save_analysis",
            "recognize_features",
            "analyze_model",
            "save_body_as_part",
            "delete_feature",
            "edit_feature",
        ],
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "partial",
            "ir": "partial",
            "compile": "partial",
            "execute": "partial",
            "validate": "verified_sw2024",
        },
        "evidence": "v0.34.1 hybrid BaseBody partial_skeleton + rollback decompose_25d + dry_run delete audit",
        "limitations": (
            "Pure dumb solids support rollback/FeatureWorks/2.5D drafts; hybrid BaseBody + downstream native "
            "trees return fail-closed graph=null with partial_skeleton. SolidWorks does not auto-rebind "
            "persistent B-Rep face/edge IDs when deleting a BaseBody in place."
        ),
    },
]


def _sha256_file(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_repo_version(abs_root: str) -> str:
    ver_path = os.path.join(abs_root, "VERSION")
    try:
        with open(ver_path, "r", encoding="utf-8") as fh:
            v = fh.read().strip()
            if v:
                return v
    except OSError:
        pass
    return "unknown"


def build_capability_registry(
    repo_root: str,
    baseline_fingerprints: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Build live 6-stage capability registry and detect source drift against optional baseline."""
    abs_root = os.path.abspath(repo_root)
    fingerprints: dict[str, dict[str, str | None]] = {}
    drifted_files: list[dict[str, Any]] = []
    missing_files: list[str] = []

    for stage in STAGE_ORDER:
        stage_hashes: dict[str, str | None] = {}
        for rel in STAGE_SOURCE_FILES[stage]:
            full = os.path.join(abs_root, rel.replace("/", os.sep))
            digest = _sha256_file(full)
            stage_hashes[rel] = digest
            if digest is None:
                missing_files.append(rel)
            if baseline_fingerprints is not None:
                expected = (baseline_fingerprints.get(stage) or {}).get(rel)
                if expected != digest:
                    drifted_files.append({
                        "stage": stage,
                        "file": rel,
                        "baseline_sha256": expected,
                        "current_sha256": digest,
                    })
        fingerprints[stage] = stage_hashes

    if missing_files:
        drift_status = "DRIFT"
    elif baseline_fingerprints is None:
        drift_status = "UNBOUND"
    elif drifted_files:
        drift_status = "DRIFT"
    else:
        drift_status = "CLEAN"

    return {
        "schema_version": "mechdog-capability-registry/1",
        "mcp_version": _read_repo_version(abs_root),
        "stage_order": list(STAGE_ORDER),
        "drift_status": drift_status,
        "drifted_files": drifted_files,
        "missing_files": missing_files,
        "stage_fingerprints": fingerprints,
        "capabilities": CAPABILITY_MATRIX,
    }
