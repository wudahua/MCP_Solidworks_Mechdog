"""Gate D/E/F verification helpers for STEP reverse engineering (native tree, editability, reload)."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Optional


def _parse_mass_volume(mass_out: str) -> Optional[float]:
    if not isinstance(mass_out, str) or not mass_out.strip():
        return None
    text = mass_out.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            candidates = []
            if isinstance(obj.get("data"), dict):
                candidates.append(obj["data"].get("volume"))
            candidates.append(obj.get("volume"))
            if isinstance(obj.get("result_geometry"), dict):
                candidates.append(obj["result_geometry"].get("volume"))
            for val in candidates:
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    fv = float(val)
                    if fv == fv and abs(fv) != float("inf"):
                        return fv
    m = re.search(r"volume=([0-9eE.+\-]+)", text)
    return float(m.group(1)) if m else None


def audit_native_tree(server_mod: Any, document: str = "") -> Dict[str, Any]:
    """Gate D: inspect FeatureManager features and count native vs imported vs error features."""
    raw = server_mod._call_raw("analyze_model", {"analysis_type": "features", **({"document": document} if document else {})})
    if raw.get("status") != "COMPLETED":
        return {"native_feature_count": 0, "imported_body_count": 0, "error_feature_count": 1, "raw_error": raw.get("error")}
    items = server_mod._analysis_items(raw)
    data = json.loads(items[0]) if items else {}
    feats = data.get("features") or []
    native_count = 0
    imported_count = 0
    first_extrude_dim: Optional[Dict[str, Any]] = None
    first_sketch_dim: Optional[Dict[str, Any]] = None
    for f in feats:
        ftype = str(f.get("type") or "")
        fname = str(f.get("name") or "")
        if "Imported" in ftype or "SavedExtBody" in ftype:
            imported_count += 1
        elif ftype == "ProfileFeature":
            if first_sketch_dim is None:
                for d in f.get("dimensions") or []:
                    val = d.get("value_si")
                    dname = d.get("name")
                    if not (isinstance(val, (int, float)) and 1e-4 < float(val) < 1.0 and dname):
                        continue
                    fv = float(val)
                    if abs(fv - 6.283185307179586) < 0.05 or abs(fv - 3.141592653589793) < 0.05 or abs(fv - 1.5707963267948966) < 0.02:
                        continue
                    first_sketch_dim = {"feature": fname, "dim_name": dname, "value_si": fv}
                    break
        elif ftype not in ("3DProfileFeature", "RefPlane", "RefAxis", "RefPoint"):
            native_count += 1
            if first_extrude_dim is None:
                dims = f.get("dimensions") or []
                for d in dims:
                    val = d.get("value_si")
                    dname = d.get("name")
                    if isinstance(val, (int, float)) and val > 1e-4 and dname:
                        first_extrude_dim = {"feature": fname, "dim_name": dname, "value_si": float(val)}
                        break
    if (
        native_count > 1
        and first_extrude_dim is not None
        and abs(float(first_extrude_dim["value_si"]) - 6.283185307179586) < 0.05
        and first_sketch_dim is not None
    ):
        first_extrude_dim = first_sketch_dim
    return {
        "native_feature_count": native_count,
        "imported_body_count": imported_count,
        "error_feature_count": 0,
        "first_editable_dim": first_extrude_dim,
    }


def verify_gate_e_editability(server_mod: Any, dim_info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Gate E: perturb one driving dimension by ±10%, rebuild, verify volume changes, then restore.

    For full-circle revolve angles (~2*pi rad), perturbs by -10% (324 deg) instead of +10% (396 deg),
    which SolidWorks rejects as > 360 deg.
    """
    if not dim_info:
        return {"status": "UNVERIFIED", "tested_dimensions": 0, "passed": 0, "reason": "no_driving_dimension_found"}
    dname = dim_info["dim_name"]
    orig_val = float(dim_info["value_si"])
    is_full_revolve_angle = (abs(orig_val - 6.283185307179586) < 0.05)
    new_val = round(orig_val * (0.90 if is_full_revolve_angle else 1.10), 6)
    try:
        v0 = _parse_mass_volume(server_mod.analyze_model(analysis_type="mass_properties"))
        server_mod.modify_dimension(name=dname, value=new_val)
        v1 = _parse_mass_volume(server_mod.analyze_model(analysis_type="mass_properties"))
        server_mod.modify_dimension(name=dname, value=orig_val)
        v2 = _parse_mass_volume(server_mod.analyze_model(analysis_type="mass_properties"))
        changed = (v0 is not None and v1 is not None and abs(v1 - v0) > 1e-10)
        restored = (v0 is not None and v2 is not None and abs(v2 - v0) / max(abs(v0), 1e-12) < 1e-4)
        ok = changed and restored
        return {
            "status": "PASS" if ok else "FAIL",
            "tested_dimensions": 1,
            "passed": 1 if ok else 0,
            "dimension": dname,
            "orig_value": orig_val,
            "perturbed_value": new_val,
            "volume_before": v0,
            "volume_perturbed": v1,
            "volume_restored": v2,
        }
    except Exception as ex:
        try:
            server_mod.modify_dimension(name=dname, value=orig_val)
        except Exception:
            pass
        return {"status": "FAIL", "tested_dimensions": 1, "passed": 0, "dimension": dname, "error": str(ex)}


def verify_gate_f_reload(server_mod: Any, sldprt_path: str) -> Dict[str, Any]:
    """Gate F: save -> close -> reopen -> force rebuild -> verify volume unchanged."""
    try:
        v_before = _parse_mass_volume(server_mod.analyze_model(analysis_type="mass_properties"))
        server_mod.save_document(file_path=sldprt_path)
        doc_title = os.path.basename(sldprt_path)
        server_mod.close_document(document=doc_title)
        server_mod.open_document(file_path=sldprt_path)
        v_after = _parse_mass_volume(server_mod.analyze_model(analysis_type="mass_properties"))
        ok = (v_before is not None and v_after is not None and abs(v_after - v_before) / max(abs(v_before), 1e-12) < 1e-5)
        return {
            "status": "PASS" if ok else "FAIL",
            "path": sldprt_path,
            "volume_before": v_before,
            "volume_after": v_after,
        }
    except Exception as ex:
        return {"status": "FAIL", "path": sldprt_path, "error": str(ex)}
