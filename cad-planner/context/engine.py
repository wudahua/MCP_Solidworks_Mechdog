"""Stage 4 Evidence-aware Context Compiler (L0/L1/L2/L3).

Compiles compact, provenance-preserving AI context from a Mechdog *.analysis.json
artifact. Hard invariant: units, coordinate system, direction/reversed flags,
source/snapshot hashes, and explicit field_status are NEVER dropped to save tokens.
"""
from __future__ import annotations

import copy
from typing import Any

CONTEXT_LEVELS = ("L0", "L1", "L2", "L3")


def _compact_feature(feat: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": feat.get("name"),
        "type": feat.get("type"),
    }
    if feat.get("suppressed") is True:
        out["suppressed"] = True
    for key in ("extrude", "revolve", "fillet", "chamfer", "shell", "pattern", "mirror"):
        if key in feat and feat[key] is not None:
            out[key] = copy.deepcopy(feat[key])
    return out


def compile_context(
    artifact: dict[str, Any],
    *,
    level: str = "L1",
    repair_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile an evidence-preserving context object at level L0, L1, L2, or L3."""
    if level not in CONTEXT_LEVELS:
        raise ValueError(f"Unsupported context level {level!r}; expected one of {CONTEXT_LEVELS}")
    if not isinstance(artifact, dict):
        raise ValueError("artifact must be a JSON object")

    identity = artifact.get("identity") or {}
    evidence = artifact.get("evidence") or {}
    recipe = artifact.get("recipe") or {}
    geo = recipe.get("geometry") or {}
    mass = recipe.get("mass_properties") or {}

    # L0: mandatory provenance + geometry/bbox invariants (NEVER stripped at any level)
    ctx: dict[str, Any] = {
        "context_schema_version": "mechdog-context/1",
        "level": level,
        "units": "SI (meters, radians)",
        "coordinate_system": "model",
        "document_type": artifact.get("document_type"),
        "provenance": {
            "source_path": identity.get("source_path"),
            "source_hash": identity.get("source_hash"),
            "snapshot_sha256": evidence.get("snapshot_sha256"),
            "server_instance": evidence.get("server_instance"),
            "solidworks_version": evidence.get("solidworks_version"),
            "document": copy.deepcopy(evidence.get("document") or {}),
            "field_status": copy.deepcopy(evidence.get("field_status") or {}),
        },
        "geometry_summary": {
            "bodies": geo.get("bodies"),
            "faces": geo.get("faces"),
            "edges": geo.get("edges"),
            "vertices": geo.get("vertices"),
            "bbox": copy.deepcopy(recipe.get("bbox") or geo.get("bounding_box")),
        },
        "mass_properties": copy.deepcopy(mass),
    }

    if level == "L0":
        return ctx

    # L1 (default): compact modeling features (preserving direction/reversed/thin) + IR summary
    raw_features = (recipe.get("features") or {}).get("features") if isinstance(recipe.get("features"), dict) else None
    if isinstance(raw_features, list):
        ctx["features_compact"] = [
            _compact_feature(f) for f in raw_features
            if isinstance(f, dict) and (
                any(k in f for k in ("extrude", "revolve", "fillet", "chamfer", "shell", "pattern", "mirror"))
                or f.get("type") == "ProfileFeature"
            )
        ]
    else:
        ctx["features_compact"] = None

    ir = artifact.get("ir")
    if isinstance(ir, dict):
        ctx["ir_summary"] = {
            "schema_version": ir.get("ir_schema_version"),
            "generator": copy.deepcopy(ir.get("generator")),
            "verification": copy.deepcopy(ir.get("verification")),
            "node_count": len((ir.get("graph") or {}).get("nodes") or []),
        }
    else:
        ctx["ir_summary"] = None

    if level == "L1":
        return ctx

    # L2: add sketch parameters + operation provenance pointers + full IR graph
    ctx["parameters"] = copy.deepcopy(artifact.get("parameters") or [])
    ctx["operations"] = copy.deepcopy(evidence.get("operations") or {})
    if isinstance(ir, dict) and isinstance(ir.get("graph"), dict):
        ctx["ir_graph"] = copy.deepcopy(ir["graph"])
    if repair_summary is not None:
        ctx["repair_summary"] = copy.deepcopy(repair_summary)

    if level == "L2":
        return ctx

    # L3: full raw artifact + repair summary
    ctx["raw_artifact"] = copy.deepcopy(artifact)
    return ctx
