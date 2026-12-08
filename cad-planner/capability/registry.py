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
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R08/R09/R11",
    },
    {
        "capability": "durable_reference_planar_linear",
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "not_applicable",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R15",
    },
    {
        "capability": "bounded_repair_extrude_params",
        "stages": {
            "extract": "verified_sw2024",
            "normalize": "verified_sw2024",
            "ir": "verified_sw2024",
            "compile": "verified_sw2024",
            "execute": "verified_sw2024",
            "validate": "verified_sw2024",
        },
        "evidence": "R16",
    },
    {
        "capability": "deterministic_edge_selection",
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
        "capability": "linear_pattern_second_direction",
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
        "capability": "component_pattern_and_curve_pattern",
        "stages": {
            "extract": "read_only",
            "normalize": "unsupported",
            "ir": "unsupported",
            "compile": "unsupported",
            "execute": "unsupported",
            "validate": "not_applicable",
        },
        "evidence": "R05 read-only",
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
        "stage_order": list(STAGE_ORDER),
        "drift_status": drift_status,
        "drifted_files": drifted_files,
        "missing_files": missing_files,
        "stage_fingerprints": fingerprints,
        "capabilities": CAPABILITY_MATRIX,
    }
