"""Independent dual-mode CAD validation engine (Stage 1).

Mode A (validate_roundtrip_evidence):
    Compares a source part's read-only analysis artifact against an independent
    readback of a rebuilt document. Verifies provenance (distinct document,
    operation IDs, server_instance, source_hash, snapshot_sha256), topology,
    mass properties, centroid, per-axis bounding box, and modeling feature
    sequence/parameters.

Mode B (validate_against_spec):
    Validates an independent readback of a CAD document against an external
    specification dict (expected geometry, bbox, feature types/params, sketch
    dimensions, and explicit per-metric tolerances).

Strict verdict discipline:
- Missing, non-finite (NaN/Inf), or wrong-type readings are NEVER coerced to 0
  and NEVER pass: they produce UNKNOWN or FAIL.
- If ANY required metric is FAIL, overall status is FAIL (never hidden by UNKNOWN).
- If NO required metric is FAIL, and ANY required metric is UNKNOWN, overall status
  is UNKNOWN (never auto-PASS).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any

POLICY_VERSION_ROUNDTRIP = "mechdog-validation-roundtrip/1"
POLICY_VERSION_SPEC = "mechdog-validation-spec/1"

FIELD_STATUSES = (
    "EXTRACTED",
    "NOT_PRESENT",
    "NOT_EXTRACTED",
    "UNSUPPORTED",
    "FAILED",
    "UNKNOWN",
)

METRIC_STATUSES = ("PASS", "FAIL", "UNKNOWN", "NOT_APPLICABLE")

DEFAULT_TOLERANCES: dict[str, float] = {
    "length_m": 1e-5,        # 0.01 mm
    "bbox_m": 1e-5,          # 0.01 mm per axis
    "cg_m": 1e-5,            # 0.01 mm centroid
    "volume_abs_m3": 1e-10,  # 0.1 mm^3
    "volume_rel": 1e-4,      # 0.01%
    "area_abs_m2": 1e-8,     # 0.01 mm^2
    "area_rel": 1e-4,        # 0.01%
    "angle_rad": 1e-5,       # ~0.0006 deg
}

# SolidWorks tree boilerplate types excluded from modeling feature sequence comparison.
_BOILERPLATE_FEATURE_TYPES = frozenset({
    "CommentsFolder",
    "FavoriteFolder",
    "HistoryFolder",
    "SelectionSetFolder",
    "DocsFolder",
    "SensorFolder",
    "DetailCabinet",
    "SurfaceBodyFolder",
    "SolidBodyFolder",
    "MaterialFolder",
    "RefPlane",
    "RefAxis",
    "RefPoint",
    "CoordSys",
    "OriginProfileFeature",
    "ProfileFeature",
    "3DProfileFeature",
    "LiveSectionFolder",
    "EqnFolder",
    "MateGroup",
    "AnnotationViewFeat",
    "NativeConfigurationTableFeature",
    "LightSource",
    "AmbientLight",
    "DirectionLight",
    "FeatSurfaceBodyFolder",
    "FeatSolidBodyFolder",
    "RefAxisFtrFolder",
    "RefPlaneFtrFolder",
    "FeatGraphicsBodyFolder",
    "ProfileFtrFolder",
    "CurveFtrFolder",
})

_DEFAULT_CONFIG_ALIASES = frozenset({"default", "默认", "по умолчанию"})


def _normalize_config_name(cfg: Any) -> Any:
    if isinstance(cfg, str) and cfg.strip().casefold() in _DEFAULT_CONFIG_ALIASES:
        return "<default>"
    return cfg


def canonical_snapshot_sha256(obj: Any) -> str:
    """Deterministic SHA-256 hex digest of a JSON-serializable object."""
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _safe_actual(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _make_metric(
    name: str,
    expected: Any,
    actual: Any,
    tolerance: Any,
    method: str,
    status: str,
    evidence: dict[str, Any] | None,
    policy_version: str,
    reason: str | None = None,
    delta: float | None = None,
    required: bool = True,
) -> dict[str, Any]:
    return {
        "metric": name,
        "expected": expected,
        "actual": _safe_actual(actual),
        "delta": delta,
        "tolerance": tolerance,
        "method": method,
        "status": status,
        "evidence": evidence or {},
        "policy_version": policy_version,
        "reason": reason,
        "required": required,
    }


def _eval_numeric(
    name: str,
    expected: Any,
    actual: Any,
    abs_tol: float,
    method: str,
    evidence: dict[str, Any],
    policy_version: str,
    rel_tol: float = 0.0,
    required: bool = True,
) -> dict[str, Any]:
    if not _is_finite_number(expected):
        return _make_metric(
            name, None, actual, abs_tol, method, "UNKNOWN", evidence, policy_version,
            reason="expected reading missing or non-finite", required=required,
        )
    if actual is None:
        return _make_metric(
            name, expected, None, abs_tol, method, "UNKNOWN", evidence, policy_version,
            reason="actual reading missing", required=required,
        )
    if not _is_finite_number(actual):
        return _make_metric(
            name, expected, actual, abs_tol, method, "FAIL", evidence, policy_version,
            reason=f"actual reading is invalid or non-finite ({type(actual).__name__})", required=required,
        )
    eff_tol = max(abs_tol, abs(expected) * rel_tol)
    delta = float(actual) - float(expected)
    passed = abs(delta) <= eff_tol
    return _make_metric(
        name, float(expected), float(actual), eff_tol, method,
        "PASS" if passed else "FAIL",
        evidence, policy_version,
        reason=None if passed else f"|delta|={abs(delta):.6g} exceeds tolerance {eff_tol:.6g}",
        delta=delta, required=required,
    )


def _eval_exact(
    name: str,
    expected: Any,
    actual: Any,
    method: str,
    evidence: dict[str, Any],
    policy_version: str,
    required: bool = True,
) -> dict[str, Any]:
    if expected is None:
        return _make_metric(
            name, None, actual, 0, method, "UNKNOWN", evidence, policy_version,
            reason="expected value missing", required=required,
        )
    if actual is None:
        return _make_metric(
            name, expected, None, 0, method, "UNKNOWN", evidence, policy_version,
            reason="actual value missing", required=required,
        )
    if type(actual) is not type(expected):
        return _make_metric(
            name, expected, actual, 0, method, "FAIL", evidence, policy_version,
            reason=f"type mismatch: expected {type(expected).__name__}, got {type(actual).__name__}",
            required=required,
        )
    passed = actual == expected
    return _make_metric(
        name, expected, actual, 0, method,
        "PASS" if passed else "FAIL",
        evidence, policy_version,
        reason=None if passed else f"expected {expected!r}, got {actual!r}",
        required=required,
    )


def _modeling_features(features_payload: Any) -> list[dict[str, Any]] | None:
    if not isinstance(features_payload, dict):
        return None
    raw = features_payload.get("features")
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        ftype = item.get("type")
        if ftype in _BOILERPLATE_FEATURE_TYPES:
            continue
        if item.get("suppressed") is True:
            continue
        out.append(item)
    return out


def _check_duplicate_entities(features_payload: Any, policy_version: str) -> dict[str, Any]:
    """Detect duplicate feature names in a feature-tree readback."""
    if not isinstance(features_payload, dict) or not isinstance(features_payload.get("features"), list):
        return _make_metric(
            "feature_records_unique", True, None, 0, "unique_feature_names",
            "UNKNOWN", {"source": "features"}, policy_version,
            reason="features list missing",
        )
    seen: set[str] = set()
    dups: list[str] = []
    for item in features_payload["features"]:
        if not isinstance(item, dict):
            return _make_metric(
                "feature_records_unique", True, False, 0, "unique_feature_names",
                "FAIL", {"source": "features"}, policy_version,
                reason="malformed feature record (not an object)",
            )
        name = item.get("name")
        if isinstance(name, str) and name:
            if name in seen:
                dups.append(name)
            seen.add(name)
    if dups:
        return _make_metric(
            "feature_records_unique", True, False, 0, "unique_feature_names",
            "FAIL", {"source": "features", "duplicates": dups}, policy_version,
            reason=f"duplicate feature records detected: {dups}",
        )
    return _make_metric(
        "feature_records_unique", True, True, 0, "unique_feature_names",
        "PASS", {"source": "features", "count": len(seen)}, policy_version,
    )


def _aggregate_verdict(metrics: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {s: 0 for s in METRIC_STATUSES}
    req_fail = 0
    req_unknown = 0
    for m in metrics:
        st = m["status"]
        counts[st] = counts.get(st, 0) + 1
        if m.get("required", True):
            if st == "FAIL":
                req_fail += 1
            elif st == "UNKNOWN":
                req_unknown += 1
    if req_fail > 0:
        status = "FAIL"
    elif req_unknown > 0:
        status = "UNKNOWN"
    else:
        status = "PASS"
    return {
        "status": status,
        "counts": counts,
        "required_fail": req_fail,
        "required_unknown": req_unknown,
        "total_metrics": len(metrics),
    }


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_bbox_dict(container: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(container, dict):
        return None
    if isinstance(container.get("bounding_box"), dict):
        return container["bounding_box"]
    keys = ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z", "dx", "dy", "dz")
    if any(f"bbox_{k}" in container for k in keys):
        return {k: container.get(f"bbox_{k}") for k in keys}
    return None


def _compare_feature_params(
    src_feats: list[dict[str, Any]],
    act_feats: list[dict[str, Any]],
    tols: dict[str, float],
    policy_version: str,
) -> list[dict[str, Any]]:
    metrics: list[dict[str, Any]] = []
    if len(src_feats) != len(act_feats):
        return metrics
    for idx, (sf, af) in enumerate(zip(src_feats, act_feats)):
        ev = {"feature_index": idx, "source_name": sf.get("name"), "actual_name": af.get("name")}
        if isinstance(sf.get("extrude"), dict):
            se = sf["extrude"]
            ae = af.get("extrude") if isinstance(af.get("extrude"), dict) else {}
            if "depth" in se:
                metrics.append(_eval_numeric(
                    f"feature[{idx}].extrude.depth", se.get("depth"), ae.get("depth"),
                    tols["length_m"], "feature_param_numeric", ev, policy_version,
                ))
            if se.get("thin") is True:
                metrics.append(_eval_exact(
                    f"feature[{idx}].extrude.thin_type", se.get("thin_type"), ae.get("thin_type"),
                    "feature_param_exact", ev, policy_version,
                ))
                metrics.append(_eval_numeric(
                    f"feature[{idx}].extrude.thin_thickness", se.get("thin_thickness"), ae.get("thin_thickness"),
                    tols["length_m"], "feature_param_numeric", ev, policy_version,
                ))
                if se.get("thin_type") == "two_direction":
                    metrics.append(_eval_numeric(
                        f"feature[{idx}].extrude.thin_thickness2", se.get("thin_thickness2"), ae.get("thin_thickness2"),
                        tols["length_m"], "feature_param_numeric", ev, policy_version,
                    ))
        if isinstance(sf.get("revolve"), dict):
            sr = sf["revolve"]
            ar = af.get("revolve") if isinstance(af.get("revolve"), dict) else {}
            if "operation" in sr:
                metrics.append(_eval_exact(
                    f"feature[{idx}].revolve.operation", sr.get("operation"), ar.get("operation"),
                    "feature_param_exact", ev, policy_version,
                ))
            if "angle" in sr:
                metrics.append(_eval_numeric(
                    f"feature[{idx}].revolve.angle", sr.get("angle"), ar.get("angle"),
                    tols["angle_rad"], "feature_param_numeric", ev, policy_version,
                ))
            if sr.get("thin") is True:
                metrics.append(_eval_numeric(
                    f"feature[{idx}].revolve.thin_thickness", sr.get("thin_thickness"), ar.get("thin_thickness"),
                    tols["length_m"], "feature_param_numeric", ev, policy_version,
                ))
        if isinstance(sf.get("helix"), dict):
            sh = sf["helix"]
            ah = af.get("helix") if isinstance(af.get("helix"), dict) else {}
            if "defined_by" in sh:
                metrics.append(_eval_exact(
                    f"feature[{idx}].helix.defined_by", sh.get("defined_by"), ah.get("defined_by"),
                    "feature_param_exact", ev, policy_version,
                ))
            for hk in ("pitch", "height"):
                if hk in sh:
                    metrics.append(_eval_numeric(
                        f"feature[{idx}].helix.{hk}", sh.get(hk), ah.get(hk),
                        tols["length_m"], "feature_param_numeric", ev, policy_version,
                    ))
            if "revolutions" in sh:
                metrics.append(_eval_numeric(
                    f"feature[{idx}].helix.revolutions", sh.get("revolutions"), ah.get("revolutions"),
                    1e-4, "feature_param_numeric", ev, policy_version,
                ))
        if isinstance(sf.get("sweep"), dict):
            ssw = sf["sweep"]
            asw = af.get("sweep") if isinstance(af.get("sweep"), dict) else {}
            if ssw.get("circular_profile") is True:
                metrics.append(_eval_numeric(
                    f"feature[{idx}].sweep.circular_diameter",
                    ssw.get("circular_diameter"), asw.get("circular_diameter"),
                    tols["length_m"], "feature_param_numeric", ev, policy_version,
                ))
        if isinstance(sf.get("loft"), dict):
            slf = sf["loft"]
            alf = af.get("loft") if isinstance(af.get("loft"), dict) else {}
            for lk in ("is_surface", "closed", "maintain_tangency", "start_tangency", "end_tangency"):
                if lk in slf:
                    metrics.append(_eval_exact(
                        f"feature[{idx}].loft.{lk}", slf.get(lk), alf.get(lk),
                        "feature_param_exact", ev, policy_version,
                    ))
        if isinstance(sf.get("surface_extrude"), dict):
            sse = sf["surface_extrude"]
            ase = af.get("surface_extrude") if isinstance(af.get("surface_extrude"), dict) else {}
            if "depth" in sse:
                metrics.append(_eval_numeric(
                    f"feature[{idx}].surface_extrude.depth", sse.get("depth"), ase.get("depth"),
                    tols["length_m"], "feature_param_numeric", ev, policy_version,
                ))
        if isinstance(sf.get("knit_surface"), dict):
            skn = sf["knit_surface"]
            akn = af.get("knit_surface") if isinstance(af.get("knit_surface"), dict) else {}
            if "try_to_form_solid" in skn:
                metrics.append(_eval_exact(
                    f"feature[{idx}].knit_surface.try_to_form_solid",
                    skn.get("try_to_form_solid"), akn.get("try_to_form_solid"),
                    "feature_param_exact", ev, policy_version,
                ))
        if isinstance(sf.get("thicken"), dict):
            sth = sf["thicken"]
            ath = af.get("thicken") if isinstance(af.get("thicken"), dict) else {}
            if "thickness" in sth:
                metrics.append(_eval_numeric(
                    f"feature[{idx}].thicken.thickness", sth.get("thickness"), ath.get("thickness"),
                    tols["length_m"], "feature_param_numeric", ev, policy_version,
                ))
            if "side" in sth:
                metrics.append(_eval_exact(
                    f"feature[{idx}].thicken.side", sth.get("side"), ath.get("side"),
                    "feature_param_exact", ev, policy_version,
                ))
        if isinstance(sf.get("combine"), dict):
            scb = sf["combine"]
            acb = af.get("combine") if isinstance(af.get("combine"), dict) else {}
            if "combine_type" in scb:
                metrics.append(_eval_exact(
                    f"feature[{idx}].combine.combine_type", scb.get("combine_type"), acb.get("combine_type"),
                    "feature_param_exact", ev, policy_version,
                ))
    return metrics


def validate_roundtrip_evidence(
    source_artifact: dict[str, Any],
    actual_evidence: dict[str, Any],
    *,
    tolerances: dict[str, float] | None = None,
    verify_source_file: bool = False,
    policy_version: str = POLICY_VERSION_ROUNDTRIP,
) -> dict[str, Any]:
    """Mode A: Validate rebuilt document readback against a source part's analysis artifact."""
    tols = {**DEFAULT_TOLERANCES, **(tolerances or {})}
    metrics: list[dict[str, Any]] = []

    identity = source_artifact.get("identity") or {}
    src_evidence = source_artifact.get("evidence") or {}
    recipe = source_artifact.get("recipe") or {}
    act_doc = actual_evidence.get("document") or {}
    act_ops = actual_evidence.get("operations") or {}

    # 1. Provenance & identity guards
    src_path = identity.get("source_path") or (src_evidence.get("source") or {}).get("path")
    act_path = act_doc.get("path")
    src_title = (src_evidence.get("document") or {}).get("title") or os.path.basename(src_path or "")
    act_title = act_doc.get("title")
    same_path = bool(src_path and act_path and os.path.normcase(os.path.abspath(src_path)) == os.path.normcase(os.path.abspath(act_path)))
    same_unsaved = bool(not act_path and src_title and act_title and src_title.casefold() == act_title.casefold())
    metrics.append(_make_metric(
        "distinct_document", True, not (same_path or same_unsaved), 0, "document_identity_guard",
        "FAIL" if (same_path or same_unsaved) else "PASS",
        {"source_path": src_path, "actual_path": act_path, "actual_title": act_title},
        policy_version,
        reason="refused self-comparison against the same document" if (same_path or same_unsaved) else None,
    ))

    # Operation IDs & server_instance consistency across actual readbacks
    required_ops = ("verify_state", "geometry", "mass_properties", "features")
    op_ids = {k: (act_ops.get(k) or {}).get("operation_id") for k in required_ops}
    missing_ops = [k for k, v in op_ids.items() if not isinstance(v, str) or not v.strip()]
    metrics.append(_make_metric(
        "actual_operation_ids_present", True, not missing_ops, 0, "provenance_binding",
        "PASS" if not missing_ops else "UNKNOWN",
        {"operation_ids": op_ids}, policy_version,
        reason=f"missing operation_id for: {missing_ops}" if missing_ops else None,
    ))

    inst_set = {
        (act_ops.get(k) or {}).get("server_instance")
        for k in required_ops
        if (act_ops.get(k) or {}).get("server_instance")
    }
    act_server_inst = actual_evidence.get("server_instance")
    if act_server_inst:
        inst_set.add(act_server_inst)
    if len(inst_set) == 1:
        inst_status, inst_reason = "PASS", None
    elif len(inst_set) == 0:
        inst_status, inst_reason = "UNKNOWN", "server_instance missing from actual evidence"
    else:
        inst_status, inst_reason = "FAIL", f"inconsistent server_instance across readbacks: {sorted(inst_set)}"
    metrics.append(_make_metric(
        "server_instance_consistent", True, len(inst_set) == 1, 0, "provenance_binding",
        inst_status, {"server_instances": sorted(inst_set)}, policy_version, reason=inst_reason,
    ))

    # Source artifact snapshot_sha256 integrity (when present)
    recorded_snap = src_evidence.get("snapshot_sha256")
    if recorded_snap is not None:
        computed_snap = canonical_snapshot_sha256(recipe)
        metrics.append(_eval_exact(
            "source_snapshot_sha256", recorded_snap, computed_snap,
            "sha256_integrity", {"source": "artifact.evidence.snapshot_sha256"}, policy_version,
        ))

    # Optional on-disk source file hash verification
    if verify_source_file:
        recorded_hash = (identity.get("source_hash") or "").removeprefix("sha256:")
        if not src_path or not os.path.isfile(src_path) or not recorded_hash:
            metrics.append(_make_metric(
                "source_file_sha256", recorded_hash or None, None, 0, "sha256_integrity",
                "UNKNOWN", {"source_path": src_path}, policy_version,
                reason="source file or recorded source_hash unavailable",
            ))
        else:
            metrics.append(_eval_exact(
                "source_file_sha256", recorded_hash, _file_sha256(src_path),
                "sha256_integrity", {"source_path": src_path}, policy_version,
            ))

    # Configuration check when both sides report configuration (locale-aware default equivalence)
    src_cfg = (src_evidence.get("document") or {}).get("configuration")
    act_cfg = act_doc.get("configuration")
    if src_cfg is not None:
        metrics.append(_eval_exact(
            "configuration_match", _normalize_config_name(src_cfg), _normalize_config_name(act_cfg),
            "configuration_binding", {"source": src_cfg, "actual": act_cfg}, policy_version,
        ))

    # 2. Topology counts
    src_geo = recipe.get("geometry") or {}
    act_geo = actual_evidence.get("geometry") or {}
    geo_ev = {"operation_id": op_ids.get("geometry")}
    for key in ("bodies", "faces", "edges", "vertices"):
        exp_val = src_geo.get(key)
        act_val = act_geo.get(key)
        if _is_finite_number(exp_val) and float(exp_val).is_integer():
            exp_val = int(exp_val)
        if _is_finite_number(act_val) and float(act_val).is_integer():
            act_val = int(act_val)
        metrics.append(_eval_exact(f"topology.{key}", exp_val, act_val, "topology_count", geo_ev, policy_version))

    # 3. Mass properties & centroid
    src_mass = recipe.get("mass_properties") or {}
    act_mass = actual_evidence.get("mass_properties") or {}
    mass_ev = {"operation_id": op_ids.get("mass_properties"), "units": "SI"}
    pure_surface_roundtrip = (
        src_geo.get("bodies") == 0
        and act_geo.get("bodies") == 0
        and (
            (_is_finite_number(src_geo.get("surface_body_count")) and src_geo["surface_body_count"] > 0)
            or (_is_finite_number(act_geo.get("surface_body_count")) and act_geo["surface_body_count"] > 0)
        )
    )
    if pure_surface_roundtrip:
        metrics.append(_make_metric(
            "mass.volume_m3", src_mass.get("volume_m3"), act_mass.get("volume_m3", act_mass.get("volume")),
            tols["volume_abs_m3"], "mass_properties", "NOT_APPLICABLE", mass_ev, policy_version,
            reason="pure surface part (0 solid bodies; volume not applicable)", required=False,
        ))
    else:
        metrics.append(_eval_numeric(
            "mass.volume_m3", src_mass.get("volume_m3"), act_mass.get("volume_m3", act_mass.get("volume")),
            tols["volume_abs_m3"], "mass_properties", mass_ev, policy_version, rel_tol=tols["volume_rel"],
        ))
    metrics.append(_eval_numeric(
        "mass.surface_area_m2", src_mass.get("surface_area_m2"), act_mass.get("surface_area_m2", act_mass.get("surface_area")),
        tols["area_abs_m2"], "mass_properties", mass_ev, policy_version, rel_tol=tols["area_rel"],
    ))
    src_cg = src_mass.get("cg") or {}
    act_cg = act_mass.get("cg") if isinstance(act_mass.get("cg"), dict) else {
        "x": act_mass.get("cx"), "y": act_mass.get("cy"), "z": act_mass.get("cz"),
    }
    for axis in ("x", "y", "z"):
        if pure_surface_roundtrip:
            metrics.append(_make_metric(
                f"mass.cg.{axis}", src_cg.get(axis), act_cg.get(axis),
                tols["cg_m"], "centroid_axis", "NOT_APPLICABLE", mass_ev, policy_version,
                reason="pure surface part (0 solid bodies; volume centroid not applicable)", required=False,
            ))
        else:
            metrics.append(_eval_numeric(
                f"mass.cg.{axis}", src_cg.get(axis), act_cg.get(axis),
                tols["cg_m"], "centroid_axis", mass_ev, policy_version,
            ))

    # 4. Per-axis bounding box (position + orientation + extents)
    src_bbox = _extract_bbox_dict(src_geo)
    act_bbox = _extract_bbox_dict(act_geo) or _extract_bbox_dict(actual_evidence)
    bbox_ev = {"operation_id": op_ids.get("geometry"), "units": "m"}
    for bkey in ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z", "dx", "dy", "dz"):
        metrics.append(_eval_numeric(
            f"bbox.{bkey}",
            src_bbox.get(bkey) if src_bbox else None,
            act_bbox.get(bkey) if act_bbox else None,
            tols["bbox_m"], "bbox_axis", bbox_ev, policy_version,
        ))

    # 5. Feature records uniqueness, modeling sequence & key feature parameters
    act_features_payload = actual_evidence.get("features")
    metrics.append(_check_duplicate_entities(act_features_payload, policy_version))

    src_feats = _modeling_features(recipe.get("features"))
    act_feats = _modeling_features(act_features_payload)
    feat_ev = {"operation_id": op_ids.get("features")}
    src_types = [f.get("type") for f in src_feats] if src_feats is not None else None
    act_types = [f.get("type") for f in act_feats] if act_feats is not None else None
    metrics.append(_eval_exact(
        "features.modeling_types_order", src_types, act_types,
        "feature_sequence", feat_ev, policy_version,
    ))
    if src_feats is not None and act_feats is not None:
        metrics.extend(_compare_feature_params(src_feats, act_feats, tols, policy_version))

    verdict = _aggregate_verdict(metrics)
    return {
        "mode": "roundtrip",
        "policy_version": policy_version,
        "verdict": verdict["status"],
        "summary": verdict,
        "metrics": metrics,
    }


def validate_against_spec(
    spec: dict[str, Any],
    actual_evidence: dict[str, Any],
    *,
    policy_version: str | None = None,
) -> dict[str, Any]:
    """Mode B: Validate independent readback against an external specification dict."""
    pv = policy_version or spec.get("policy_version") or POLICY_VERSION_SPEC
    tols = {**DEFAULT_TOLERANCES, **(spec.get("tolerances") or {})}
    expected = spec.get("expected") or {}
    metrics: list[dict[str, Any]] = []

    act_doc = actual_evidence.get("document") or {}
    act_geo = actual_evidence.get("geometry") or {}
    act_mass = actual_evidence.get("mass_properties") or {}
    act_bbox = _extract_bbox_dict(act_geo) or _extract_bbox_dict(actual_evidence)
    act_ops = actual_evidence.get("operations") or {}

    if "configuration" in expected:
        metrics.append(_eval_exact(
            "configuration_match", _normalize_config_name(expected["configuration"]), _normalize_config_name(act_doc.get("configuration")),
            "configuration_binding", {"expected": expected["configuration"], "actual": act_doc.get("configuration")}, pv,
        ))
    if "source_sha256" in expected:
        metrics.append(_eval_exact(
            "source_sha256", expected["source_sha256"], (actual_evidence.get("source") or {}).get("sha256"),
            "sha256_integrity", {"source": actual_evidence.get("source")}, pv,
        ))

    geo_ev = {"operation_id": (act_ops.get("geometry") or {}).get("operation_id")}
    for key in ("bodies", "faces", "edges", "vertices"):
        if key in expected:
            act_val = act_geo.get(key)
            if _is_finite_number(act_val) and float(act_val).is_integer():
                act_val = int(act_val)
            metrics.append(_eval_exact(f"topology.{key}", expected[key], act_val, "topology_count", geo_ev, pv))

    mass_ev = {"operation_id": (act_ops.get("mass_properties") or {}).get("operation_id"), "units": "SI"}
    pure_surface_spec = (
        expected.get("bodies") == 0
        and act_geo.get("bodies") == 0
        and (
            (_is_finite_number(expected.get("surface_body_count")) and expected["surface_body_count"] > 0)
            or (_is_finite_number(act_geo.get("surface_body_count")) and act_geo["surface_body_count"] > 0)
        )
    )
    if "volume_m3" in expected:
        if pure_surface_spec:
            metrics.append(_make_metric(
                "mass.volume_m3", expected["volume_m3"], act_mass.get("volume_m3", act_mass.get("volume")),
                tols["volume_abs_m3"], "mass_properties", "NOT_APPLICABLE", mass_ev, pv,
                reason="pure surface part (0 solid bodies; volume not applicable)", required=False,
            ))
        else:
            metrics.append(_eval_numeric(
                "mass.volume_m3", expected["volume_m3"], act_mass.get("volume_m3", act_mass.get("volume")),
                tols["volume_abs_m3"], "mass_properties", mass_ev, pv, rel_tol=tols["volume_rel"],
            ))
    if "surface_area_m2" in expected:
        metrics.append(_eval_numeric(
            "mass.surface_area_m2", expected["surface_area_m2"],
            act_mass.get("surface_area_m2", act_mass.get("surface_area")),
            tols["area_abs_m2"], "mass_properties", mass_ev, pv, rel_tol=tols["area_rel"],
        ))
    if isinstance(expected.get("cg"), dict):
        act_cg = act_mass.get("cg") if isinstance(act_mass.get("cg"), dict) else {
            "x": act_mass.get("cx"), "y": act_mass.get("cy"), "z": act_mass.get("cz"),
        }
        for axis in ("x", "y", "z"):
            if axis in expected["cg"]:
                if pure_surface_spec:
                    metrics.append(_make_metric(
                        f"mass.cg.{axis}", expected["cg"][axis], act_cg.get(axis),
                        tols["cg_m"], "centroid_axis", "NOT_APPLICABLE", mass_ev, pv,
                        reason="pure surface part (0 solid bodies; volume centroid not applicable)", required=False,
                    ))
                else:
                    metrics.append(_eval_numeric(
                        f"mass.cg.{axis}", expected["cg"][axis], act_cg.get(axis),
                        tols["cg_m"], "centroid_axis", mass_ev, pv,
                    ))

    if isinstance(expected.get("bounding_box"), dict):
        bbox_ev = {"operation_id": geo_ev.get("operation_id"), "units": "m"}
        for bkey, bval in expected["bounding_box"].items():
            metrics.append(_eval_numeric(
                f"bbox.{bkey}", bval, act_bbox.get(bkey) if act_bbox else None,
                tols["bbox_m"], "bbox_axis", bbox_ev, pv,
            ))

    if "feature_types" in expected:
        metrics.append(_check_duplicate_entities(actual_evidence.get("features"), pv))
        act_feats = _modeling_features(actual_evidence.get("features"))
        act_types = [f.get("type") for f in act_feats] if act_feats is not None else None
        metrics.append(_eval_exact(
            "features.modeling_types_order", expected["feature_types"], act_types,
            "feature_sequence", {"operation_id": (act_ops.get("features") or {}).get("operation_id")}, pv,
        ))

    if isinstance(expected.get("sketch_dimensions"), dict):
        act_dims = actual_evidence.get("sketch_dimensions") or {}
        for dname, dval in expected["sketch_dimensions"].items():
            metrics.append(_eval_numeric(
                f"sketch.dim.{dname}", dval, act_dims.get(dname),
                tols["length_m"], "sketch_dimension", {"dimension": dname}, pv,
            ))

    if not metrics:
        metrics.append(_make_metric(
            "spec_non_empty", True, False, 0, "spec_guard", "UNKNOWN", {}, pv,
            reason="specification contained no checkable expectations",
        ))

    verdict = _aggregate_verdict(metrics)
    return {
        "mode": "spec",
        "policy_version": pv,
        "verdict": verdict["status"],
        "summary": verdict,
        "metrics": metrics,
    }
