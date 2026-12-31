#!/usr/bin/env python3
"""Cross-CAD package live rebuild runner and standardized acceptance evaluator.

Strictly zero-Creo: talks only to local SolidWorks execution server via AdapterExecutionPort
and reads the read-only Out_IR package files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CLAUDE_DIR = _REPO_ROOT / "adapters" / "claude"
_COMPILER_DIR = _REPO_ROOT / "compiler" / "solidworks"
for _p in (str(_CLAUDE_DIR), str(_COMPILER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

TOLERANCES = {
    "core_strict": {
        "vol_rel": 1e-4,
        "area_rel": 1e-4,
        "bbox_abs_m": 1e-5,   # 0.01 mm
        "cg_dist_m": 1e-5,    # 0.01 mm
        "pm_rel": 1e-4,
        "axis_deg": 0.01,
    },
    "approximated": {
        "vol_rel": 2e-3,
        "area_rel": 3e-3,
        "bbox_abs_m": 5e-5,   # 0.05 mm
        "cg_dist_m": 5e-5,    # 0.05 mm
        "pm_rel": 2e-3,
        "axis_deg": 0.5,
    },
}

DEFAULT_IR_ROOT = Path(r"C:\Users\Administrator\Downloads\挖掘机履带底盘Out_IR")
DEFAULT_OUT_DIR = Path(r"D:\my\somodel\ir_rebuild_f804")


def verify_manifest_hashes(ir_root: Path) -> dict[str, Any]:
    """Verify every file listed in manifest.json matches its recorded SHA-256 digest."""
    manifest_path = ir_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    files = manifest.get("files") or {}
    items = (
        files.items()
        if isinstance(files, dict)
        else [(x["path"], x["sha256"]) for x in files if isinstance(x, dict)]
    )
    mismatches = []
    checked = 0
    for rel, exp in items:
        expected_sha = exp.get("sha256") if isinstance(exp, dict) else str(exp)
        fpath = ir_root / rel
        checked += 1
        if not fpath.is_file():
            mismatches.append({"file": rel, "error": "missing"})
            continue
        actual_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        if actual_sha.lower() != expected_sha.lower():
            mismatches.append({"file": rel, "expected": expected_sha, "actual": actual_sha})
    return {
        "ok": len(mismatches) == 0,
        "checked": checked,
        "mismatches": mismatches,
        "build_order": manifest.get("build_order") or [],
    }


def _inertia_dict_to_tensor(inertia: dict[str, float]) -> list[list[float]]:
    """Convert physics_iso inertia dict {Ixx,Iyy,Izz,Ixy,Ixz,Iyz} to symmetric 3x3 matrix.

    Both Creo baseline (inertia_product_sign='physics_iso') and SolidWorks Analyze.cs
    (pxy = -engIxy) already store tensor matrix entries directly (I_xy = -integral x*y dm),
    so no extra negation is applied here.
    """
    ixx = float(inertia["Ixx"])
    iyy = float(inertia["Iyy"])
    izz = float(inertia["Izz"])
    ixy = float(inertia.get("Ixy", 0.0))
    ixz = float(inertia.get("Ixz", 0.0))
    iyz = float(inertia.get("Iyz", 0.0))
    return [
        [ixx, ixy, ixz],
        [ixy, iyy, iyz],
        [ixz, iyz, izz],
    ]


def compute_eigen_3x3(mat: list[list[float]]) -> tuple[list[float], list[list[float]]]:
    """Deterministic Jacobi eigensolver for a real symmetric 3x3 matrix.

    Returns (sorted_eigenvalues_asc, corresponding_unit_eigenvectors).
    """
    a = [[float(mat[i][j]) for j in range(3)] for i in range(3)]
    v = [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]
    for _ in range(60):
        # Find largest off-diagonal entry
        p, q, max_off = 0, 1, abs(a[0][1])
        if abs(a[0][2]) > max_off:
            p, q, max_off = 0, 2, abs(a[0][2])
        if abs(a[1][2]) > max_off:
            p, q, max_off = 1, 2, abs(a[1][2])
        if max_off < 1e-18:
            break
        diff = a[q][q] - a[p][p]
        if abs(diff) < 1e-30:
            t = 1.0 if a[p][q] >= 0.0 else -1.0
        else:
            tau = diff / (2.0 * a[p][q])
            t = math.copysign(1.0 / (abs(tau) + math.sqrt(tau * tau + 1.0)), tau)
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = a[q][p] = 0.0
        for r in range(3):
            if r != p and r != q:
                arp, arq = a[r][p], a[r][q]
                a[r][p] = a[p][r] = c * arp - s * arq
                a[r][q] = a[q][r] = s * arp + c * arq
        for r in range(3):
            vrp, vrq = v[r][p], v[r][q]
            v[r][p] = c * vrp - s * vrq
            v[r][q] = s * vrp + c * vrq

    pairs = []
    for k in range(3):
        vec = [v[0][k], v[1][k], v[2][k]]
        nrm = math.sqrt(sum(c * c for c in vec)) or 1.0
        pairs.append((a[k][k], [c / nrm for c in vec]))
    pairs.sort(key=lambda item: item[0])
    return [p[0] for p in pairs], [p[1] for p in pairs]


def _axis_angle_deg(v1: list[float], v2: list[float]) -> float:
    dot = abs(sum(a * b for a, b in zip(v1, v2)))
    dot = max(0.0, min(1.0, dot))
    return math.degrees(math.acos(dot))


def detect_axisymmetric_degeneracy(moments: list[float], rel_tol: float = 1e-5) -> str | None:
    """Return degeneracy label when two principal moments are effectively equal."""
    if len(moments) != 3:
        return None
    scale = max(abs(m) for m in moments) or 1.0
    if abs(moments[0] - moments[1]) / scale < rel_tol and abs(moments[1] - moments[2]) / scale < rel_tol:
        return "spherical_triple_root"
    if abs(moments[0] - moments[1]) / scale < rel_tol:
        return "double_root_01"
    if abs(moments[1] - moments[2]) / scale < rel_tol:
        return "double_root_12"
    return None


def compare_principal_axes(
    base_moments: list[float],
    base_axes: list[list[float]],
    meas_moments: list[float],
    meas_axes: list[list[float]],
) -> tuple[float, str | None]:
    """Compare principal axes accounting for sign invariance and axisymmetric double roots."""
    deg = detect_axisymmetric_degeneracy(base_moments)
    if deg == "spherical_triple_root":
        return 0.0, deg
    if deg == "double_root_01":
        return _axis_angle_deg(base_axes[2], meas_axes[2]), deg
    if deg == "double_root_12":
        return _axis_angle_deg(base_axes[0], meas_axes[0]), deg
    # Non-degenerate: compare each ordered eigenvector
    angles = [_axis_angle_deg(base_axes[k], meas_axes[k]) for k in range(3)]
    return max(angles), None


def classify_tier(metrics: dict[str, float | None], *, is_assembly: bool = False) -> str:
    """Classify metrics into core_strict | approximated | fail without relaxing tolerances."""
    def _fits(tier: str) -> bool:
        t = TOLERANCES[tier]
        for key, limit in (
            ("volume_rel_error", t["vol_rel"]),
            ("area_rel_error", t["area_rel"]),
            ("bbox_max_abs_error_m", t["bbox_abs_m"]),
            ("cg_dist_m", t["cg_dist_m"]),
        ):
            val = metrics.get(key)
            if val is None or val > limit:
                return False
        if not is_assembly:
            pm = metrics.get("principal_moments_max_rel_error")
            ax = metrics.get("principal_axis_max_angle_deg")
            if pm is None or pm > t["pm_rel"]:
                return False
            if ax is None or ax > t["axis_deg"]:
                return False
        return True

    if _fits("core_strict"):
        return "core_strict"
    if _fits("approximated"):
        return "approximated"
    return "fail"


def parse_mass_properties_features(features: list[str]) -> dict[str, Any]:
    """Parse SolidWorks analyze_model('mass_properties') output into structured dict."""
    if not features:
        raise ValueError("empty mass_properties payload")
    first = features[0]
    if isinstance(first, str) and first.strip().startswith("{"):
        return json.loads(first)
    out: dict[str, Any] = {}
    for item in features:
        if isinstance(item, str) and "=" in item:
            k, v = item.split("=", 1)
            k = k.strip()
            v = v.strip()
            try:
                out[k] = json.loads(v)
            except Exception:
                try:
                    out[k] = float(v)
                except Exception:
                    out[k] = v
    return out


def _extract_bbox(obj: dict[str, Any]) -> tuple[list[float], list[float]]:
    if "bbox_min_x" in obj:
        return (
            [float(obj["bbox_min_x"]), float(obj["bbox_min_y"]), float(obj["bbox_min_z"])],
            [float(obj["bbox_max_x"]), float(obj["bbox_max_y"]), float(obj["bbox_max_z"])],
        )
    b = obj.get("tight_bbox_m") or obj.get("bounding_box") or obj.get("bbox") or {}
    if isinstance(b.get("min_m"), list) and isinstance(b.get("max_m"), list):
        return [float(x) for x in b["min_m"]], [float(x) for x in b["max_m"]]
    if isinstance(b.get("min"), list) and isinstance(b.get("max"), list):
        return [float(x) for x in b["min"]], [float(x) for x in b["max"]]
    if "min_x" in b:
        return (
            [float(b["min_x"]), float(b["min_y"]), float(b["min_z"])],
            [float(b["max_x"]), float(b["max_y"]), float(b["max_z"])],
        )
    raise ValueError(f"cannot extract bbox from keys={sorted(obj.keys())}")


def _extract_mass_values(mass_obj: dict[str, Any]) -> dict[str, Any]:
    vol = float(mass_obj.get("volume_m3", mass_obj.get("volume", 0.0)))
    area = float(mass_obj.get("surface_area_m2", mass_obj.get("surface_area", 0.0)))
    meas_density = 1.0
    explicit_rho = mass_obj.get("density_kg_m3", mass_obj.get("density"))
    if isinstance(explicit_rho, (int, float)) and not isinstance(explicit_rho, bool) and float(explicit_rho) > 0:
        meas_density = float(explicit_rho)
    else:
        raw_mass = mass_obj.get("mass_kg", mass_obj.get("mass"))
        if (
            isinstance(raw_mass, (int, float))
            and not isinstance(raw_mass, bool)
            and float(raw_mass) > 0
            and vol > 0
        ):
            meas_density = float(raw_mass) / vol
    if "center_of_mass" in mass_obj and isinstance(mass_obj["center_of_mass"], list):
        cg = [float(x) for x in mass_obj["center_of_mass"]]
    elif "center_of_mass_m" in mass_obj and isinstance(mass_obj["center_of_mass_m"], list):
        cg = [float(x) for x in mass_obj["center_of_mass_m"]]
    elif "cg_x" in mass_obj:
        cg = [float(mass_obj["cg_x"]), float(mass_obj["cg_y"]), float(mass_obj["cg_z"])]
    elif "cx" in mass_obj:
        cg = [float(mass_obj["cx"]), float(mass_obj["cy"]), float(mass_obj["cz"])]
    elif "cog" in mass_obj and isinstance(mass_obj["cog"], list):
        cg = [float(x) for x in mass_obj["cog"]]
    elif "cg" in mass_obj and isinstance(mass_obj["cg"], list):
        cg = [float(x) for x in mass_obj["cg"]]
    else:
        raise ValueError(f"cannot extract CG from keys={sorted(mass_obj.keys())}")

    pm = mass_obj.get("principal_moments")
    pa = mass_obj.get("principal_axes")
    if isinstance(pm, list) and len(pm) == 3:
        pm_vals = [float(x) for x in pm]
        if isinstance(pa, list) and len(pa) == 3 and all(isinstance(v, list) and len(v) == 3 for v in pa):
            pa_vecs = [[float(c) for c in v] for v in pa]
        else:
            pa_vecs = None
    else:
        inertia = mass_obj.get("inertia_com") or mass_obj.get("inertia_com_kg_m2")
        if isinstance(inertia, dict):
            tens = _inertia_dict_to_tensor(inertia)
            pm_vals, pa_vecs = compute_eigen_3x3(tens)
        else:
            pm_vals, pa_vecs = None, None
    return {
        "volume_m3": vol,
        "surface_area_m2": area,
        "cg_m": cg,
        "principal_moments": pm_vals,
        "principal_axes": pa_vecs,
        "degeneracy": mass_obj.get("principal_axes_degeneracy"),
        "density_kg_m3": meas_density,
    }


def evaluate_open_sheet_metrics(
    baseline: dict[str, Any],
    geom_obj: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate open-sheet geometry against an SI baseline per CrossCAD-IR PR #110 semantics."""
    t_strict = TOLERANCES["core_strict"]
    t_approx = TOLERANCES["approximated"]
    failures: list[str] = []
    unknowns: list[str] = []

    solid_count = int(geom_obj.get("bodies") or 0)
    if solid_count > 0:
        failures.append(f"open_sheet fake solid: bodies={solid_count} > 0")

    b_area = baseline.get("surface_area_m2")
    m_area = geom_obj.get("surface_area", geom_obj.get("surface_area_m2"))
    area_rel: float | None = None
    if isinstance(b_area, (int, float)) and isinstance(m_area, (int, float)) and abs(float(b_area)) > 1e-18:
        area_rel = abs(float(m_area) - float(b_area)) / abs(float(b_area))
    else:
        unknowns.append("surface_area_m2 missing")

    bbox_max_abs: float | None = None
    m_min: list[float] | None = None
    m_max: list[float] | None = None
    b_min: list[float] | None = None
    b_max: list[float] | None = None
    try:
        b_min, b_max = _extract_bbox(baseline)
        m_min, m_max = _extract_bbox(geom_obj)
        bbox_max_abs = max(
            [abs(m_min[i] - b_min[i]) for i in range(3)]
            + [abs(m_max[i] - b_max[i]) for i in range(3)]
        )
    except ValueError:
        unknowns.append("tight_bbox_m missing")

    b_cg = baseline.get("area_centroid_m") or baseline.get("center_of_mass_m") or baseline.get("cg_m")
    m_cg = geom_obj.get("area_centroid") or geom_obj.get("area_centroid_m")
    cg_dist: float | None = None
    if isinstance(b_cg, list) and len(b_cg) == 3 and isinstance(m_cg, list) and len(m_cg) == 3:
        cg_dist = math.sqrt(sum((float(m_cg[i]) - float(b_cg[i])) ** 2 for i in range(3)))
    else:
        unknowns.append("area_centroid_m missing")

    m_loops = geom_obj.get("boundary_loops")
    b_loops = baseline.get("boundary_loops")
    if b_loops is not None:
        if m_loops is None:
            unknowns.append("boundary_loops missing")
        elif int(m_loops) != int(b_loops):
            failures.append(f"boundary_loops={m_loops} != expected {b_loops}")

    m_comps = geom_obj.get("connected_components")
    if m_comps is None and geom_obj.get("surface_bodies") is not None:
        m_comps = int(geom_obj["surface_bodies"])
    b_comps = baseline.get("connected_components")
    if b_comps is not None:
        if m_comps is None:
            unknowns.append("connected_components missing")
        elif int(m_comps) != int(b_comps):
            failures.append(f"connected_components={m_comps} != expected {b_comps}")

    max_normal_deg: float | None = None
    normal_reversed = False
    signed_shift_abs_m: float | None = None
    b_norm = baseline.get("normal_dir")
    m_norm = geom_obj.get("normal_dir")
    if b_norm is not None:
        if not (isinstance(m_norm, list) and len(m_norm) == 3):
            unknowns.append("normal_dir missing")
        elif not (isinstance(b_norm, list) and len(b_norm) == 3):
            unknowns.append("expected normal_dir invalid")
        else:
            bl = math.sqrt(sum(float(c) * float(c) for c in b_norm))
            ml = math.sqrt(sum(float(c) * float(c) for c in m_norm))
            if bl <= 1e-12 or ml <= 1e-12:
                failures.append("normal_dir has zero length")
            else:
                bn = [float(c) / bl for c in b_norm]
                mn = [float(c) / ml for c in m_norm]
                dot_v = sum(bn[i] * mn[i] for i in range(3))
                cx = bn[1] * mn[2] - bn[2] * mn[1]
                cy = bn[2] * mn[0] - bn[0] * mn[2]
                cz = bn[0] * mn[1] - bn[1] * mn[0]
                cross_l = math.sqrt(cx * cx + cy * cy + cz * cz)
                max_normal_deg = math.degrees(math.atan2(cross_l, dot_v))
                if dot_v < 0.0:
                    normal_reversed = True
                    failures.append(f"normal reversed (angle={max_normal_deg:.4f} deg)")
                if "signed_shift_m" in baseline and isinstance(baseline.get("signed_shift_m"), (int, float)):
                    exp_s = float(baseline["signed_shift_m"])
                    if isinstance(m_cg, list) and len(m_cg) == 3 and isinstance(baseline.get("source_centroid_m"), list) and len(baseline["source_centroid_m"]) == 3:
                        src_c = baseline["source_centroid_m"]
                        act_s = sum((float(m_cg[i]) - float(src_c[i])) * bn[i] for i in range(3))
                        signed_shift_abs_m = abs(act_s - exp_s)
                    elif isinstance(geom_obj.get("signed_shift_m"), (int, float)):
                        signed_shift_abs_m = abs(float(geom_obj["signed_shift_m"]) - exp_s)

    open_sheet_metrics: dict[str, Any] = {"solid_count": solid_count}
    if m_loops is not None:
        open_sheet_metrics["boundary_loops"] = int(m_loops)
    if m_comps is not None:
        open_sheet_metrics["connected_components"] = int(m_comps)
    if max_normal_deg is not None:
        open_sheet_metrics["max_normal_deg"] = max_normal_deg
        open_sheet_metrics["normal_reversed"] = normal_reversed
    if signed_shift_abs_m is not None:
        open_sheet_metrics["signed_shift_abs_m"] = signed_shift_abs_m

    if failures:
        tier = "fail"
    elif unknowns:
        tier = "unknown"
    else:
        assert area_rel is not None and bbox_max_abs is not None and cg_dist is not None
        strict_ok = (
            area_rel <= t_strict["area_rel"]
            and bbox_max_abs <= t_strict["bbox_abs_m"]
            and cg_dist <= t_strict["cg_dist_m"]
            and (max_normal_deg is None or max_normal_deg <= 0.5)
            and (signed_shift_abs_m is None or signed_shift_abs_m <= t_strict["cg_dist_m"])
        )
        approx_ok = (
            area_rel <= t_approx["area_rel"]
            and bbox_max_abs <= t_approx["bbox_abs_m"]
            and cg_dist <= t_approx["cg_dist_m"]
            and (max_normal_deg is None or max_normal_deg <= 2.0)
            and (signed_shift_abs_m is None or signed_shift_abs_m <= t_approx["cg_dist_m"])
        )
        tier = "core_strict" if strict_ok else ("approximated" if approx_ok else "fail")

    return {
        "output_kind": "open_sheet",
        "surface_area_m2": float(m_area) if isinstance(m_area, (int, float)) else None,
        "baseline_surface_area_m2": float(b_area) if isinstance(b_area, (int, float)) else None,
        "area_rel_error": area_rel,
        "bbox_min_m": m_min,
        "bbox_max_m": m_max,
        "baseline_bbox_min_m": b_min,
        "baseline_bbox_max_m": b_max,
        "bbox_max_abs_error_m": bbox_max_abs,
        "area_centroid_m": [float(c) for c in m_cg] if isinstance(m_cg, list) and len(m_cg) == 3 else None,
        "baseline_area_centroid_m": [float(c) for c in b_cg] if isinstance(b_cg, list) and len(b_cg) == 3 else None,
        "cg_dist_m": cg_dist,
        "open_sheet_metrics": open_sheet_metrics,
        "failures": failures,
        "unknowns": unknowns,
        "tier": tier,
    }


def evaluate_model_metrics(
    baseline: dict[str, Any],
    mass_obj: dict[str, Any],
    geom_obj: dict[str, Any],
    *,
    is_assembly: bool = False,
    output_kind: str | None = None,
) -> dict[str, Any]:
    """Compare measured SolidWorks mass_properties + tight geometry against Creo baseline."""
    if output_kind == "open_sheet" or (output_kind is None and baseline.get("output_kind") == "open_sheet"):
        return evaluate_open_sheet_metrics(baseline, geom_obj)
    b_vol = float(baseline["volume_m3"])
    b_area = float(baseline["surface_area_m2"])
    b_cg = [float(x) for x in (baseline.get("cg_m") or baseline.get("center_of_mass_m") or baseline["cg"])]
    b_min, b_max = _extract_bbox(baseline)

    meas = _extract_mass_values(mass_obj)
    m_min, m_max = _extract_bbox(geom_obj)

    vol_rel = abs(meas["volume_m3"] - b_vol) / max(abs(b_vol), 1e-18)
    area_rel = abs(meas["surface_area_m2"] - b_area) / max(abs(b_area), 1e-18)
    cg_dist = math.sqrt(sum((meas["cg_m"][i] - b_cg[i]) ** 2 for i in range(3)))
    bbox_diffs = [abs(m_min[i] - b_min[i]) for i in range(3)] + [abs(m_max[i] - b_max[i]) for i in range(3)]
    bbox_max_abs = max(bbox_diffs)

    pm_max_rel: float | None = None
    axis_max_deg: float | None = None
    axis_deg_note: str | None = None
    if not is_assembly:
        b_inertia = baseline.get("inertia_com_kg_m2") or (baseline.get("mass_properties") or {}).get("inertia_com_kg_m2")
        b_pm_sorted = sorted(float(x) for x in (baseline.get("principal_moments_m5") or [])) if baseline.get("principal_moments_m5") else None
        b_axes = None
        if isinstance(b_inertia, dict):
            b_pm_eig, b_axes = compute_eigen_3x3(_inertia_dict_to_tensor(b_inertia))
            if not baseline.get("principal_moments_m5"):
                b_density = float(
                    baseline.get("density_kg_m3")
                    or (1000.0 if baseline.get("source_cad") else 1.0)
                )
                if b_density > 0 and b_density != 1.0:
                    b_pm_eig = [v / b_density for v in b_pm_eig]
            if b_pm_sorted is None:
                b_pm_sorted = b_pm_eig
        else:
            b_pm_eig = b_pm_sorted

        if b_pm_sorted and meas["principal_moments"]:
            m_rho = float(meas.get("density_kg_m3") or 1.0)
            m_pm_norm = (
                [v / m_rho for v in meas["principal_moments"]]
                if m_rho > 0 and m_rho != 1.0
                else list(meas["principal_moments"])
            )
            m_pm_pairs = sorted(
                zip(m_pm_norm, meas["principal_axes"] or [[1, 0, 0], [0, 1, 0], [0, 0, 1]]),
                key=lambda item: item[0],
            )
            m_pm_sorted = [p[0] for p in m_pm_pairs]
            m_axes_sorted = [p[1] for p in m_pm_pairs]
            pm_max_rel = max(
                abs(m_pm_sorted[i] - b_pm_sorted[i]) / max(abs(b_pm_sorted[i]), 1e-18)
                for i in range(3)
            )
            if b_axes and meas["principal_axes"]:
                axis_max_deg, axis_deg_note = compare_principal_axes(
                    b_pm_eig, b_axes, m_pm_sorted, m_axes_sorted
                )

    summary_metrics = {
        "volume_m3": meas["volume_m3"],
        "baseline_volume_m3": b_vol,
        "volume_rel_error": vol_rel,
        "surface_area_m2": meas["surface_area_m2"],
        "baseline_surface_area_m2": b_area,
        "area_rel_error": area_rel,
        "cg_m": meas["cg_m"],
        "baseline_cg_m": b_cg,
        "cg_dist_m": cg_dist,
        "cg_dist_mm": cg_dist * 1000.0,
        "bbox_min_m": m_min,
        "bbox_max_m": m_max,
        "baseline_bbox_min_m": b_min,
        "baseline_bbox_max_m": b_max,
        "bbox_method": geom_obj.get("bbox_method"),
        "bbox_max_abs_error_m": bbox_max_abs,
        "bbox_max_abs_error_mm": bbox_max_abs * 1000.0,
        "principal_moments_measured": meas["principal_moments"],
        "density_kg_m3": meas.get("density_kg_m3"),
        "principal_moments_max_rel_error": pm_max_rel,
        "principal_axis_max_angle_deg": axis_max_deg,
        "principal_axes_degeneracy": axis_deg_note or meas.get("degeneracy"),
    }
    summary_metrics["tier"] = classify_tier(summary_metrics, is_assembly=is_assembly)
    return summary_metrics


def _close_all_clean_docs(port) -> None:
    sv = port.get_state()
    r = port.execute("list_documents", {}, sv)
    if r.get("status") != "COMPLETED":
        return
    feats = (r.get("cadState") or {}).get("features") or []
    if not feats:
        return
    docs = json.loads(feats[0]).get("documents") or []
    for d in docs:
        title = d.get("title")
        if title:
            try:
                port.execute("close_document", {"document": title}, port.get_state())
            except Exception:
                pass


def _save_quad_screenshot(port, out_path: Path, views: str = "quad") -> dict[str, Any]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if views == "quad":
        view_list = ["isometric", "front", "top", "right"]
        stem = str(out_path.with_suffix(""))
        ext = out_path.suffix or ".png"
        saved_files = []
        ok_all = True
        for vname in view_list:
            vpath = Path(f"{stem}_{vname}{ext}")
            r = port.execute(
                "capture_view",
                {"view": vname, "file_path": str(vpath), "width": 1280, "height": 800, "zoom_to_fit": True, "hide_all_types": True},
                port.get_state(),
            )
            ok = r.get("status") == "COMPLETED" and vpath.is_file()
            ok_all = ok_all and ok
            saved_files.append({"view": vname, "path": str(vpath), "exists": vpath.is_file(), "status": r.get("status")})
        return {"status": "COMPLETED" if ok_all else "PARTIAL", "views": saved_files}
    vname = "isometric" if views == "iso" else views
    r = port.execute(
        "capture_view",
        {"view": vname, "file_path": str(out_path), "width": 1280, "height": 800, "zoom_to_fit": True, "hide_all_types": True},
        port.get_state(),
    )
    return {"status": r.get("status"), "path": str(out_path), "exists": out_path.is_file()}


def _build_one(port, ir_root: Path, out_dir: Path, key: str, is_asm: bool) -> dict[str, Any]:
    from pycompiler import apply_ir_patch, compile_and_run, resolve_package_component_paths

    logs_dir = out_dir / "logs"
    shots_dir = out_dir / "screenshots"
    patches_dir = out_dir / "patches"
    logs_dir.mkdir(parents=True, exist_ok=True)
    shots_dir.mkdir(parents=True, exist_ok=True)

    ir_file = ir_root / ("assemblies" if is_asm else "parts") / f"{key}.ir.json"
    baseline_file = ir_root / ("assemblies" if is_asm else "parts") / f"{key}.baseline.json"
    patch_file = patches_dir / f"{key}.patch.json"

    raw_graph = json.loads(ir_file.read_text(encoding="utf-8-sig"))
    baseline = json.loads(baseline_file.read_text(encoding="utf-8-sig"))
    graph_obj = raw_graph
    if is_asm:
        graph_obj = resolve_package_component_paths(
            graph_obj, base_dir=str(out_dir), graph_file=str(ir_file), pkg_root=str(ir_root), explicit_base=True
        )
        graph_obj = dict(graph_obj)
        graph_obj["defer_mate_rebuild"] = True
    else:
        graph_obj = dict(graph_obj)
        graph_obj.setdefault("sketch_mode", "frozen")

    applied_patches = []
    if patch_file.is_file():
        patch_obj = json.loads(patch_file.read_text(encoding="utf-8-sig"))
        graph_obj, applied_patches = apply_ir_patch(graph_obj, patch_obj, part_key=key)

    _close_all_clean_docs(port)
    open_tool = "open_new_assembly" if is_asm else "open_new_part"
    opened = port.execute(open_tool, {"close_previous": True}, port.get_state())
    if opened.get("status") != "COMPLETED":
        raise RuntimeError(f"{open_tool} failed for {key}: {opened.get('error')}")

    ckpt_path = logs_dir / f"{key}.ckpt.json"
    if ckpt_path.exists():
        ckpt_path.unlink()

    t0 = time.monotonic()
    res = compile_and_run(port, graph_obj, checkpoint_path=str(ckpt_path), resume=False)
    elapsed = round(time.monotonic() - t0, 3)

    log_payload = res.to_dict()
    log_payload["model"] = key
    log_payload["wall_elapsed_s"] = elapsed
    log_payload["applied_patches_count"] = len(applied_patches)
    (logs_dir / f"{key}.log.json").write_text(
        json.dumps(log_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[BUILD] {key}: {res.summary()} (wall={elapsed:.2f}s)", flush=True)
    if res.status != "COMPLETED":
        return {"model": key, "status": "FAILED", "error": res.error, "nodes_completed": res.nodes_completed, "nodes_total": res.nodes_total}

    ext = ".SLDASM" if is_asm else ".SLDPRT"
    canon_path = out_dir / f"{key}{ext}"
    ir_alias_path = out_dir / f"ir_{key}{ext}"
    saved = port.execute("save_document", {"file_path": str(canon_path)}, port.get_state())
    if saved.get("status") != "COMPLETED":
        raise RuntimeError(f"save_document failed for {key}: {saved.get('error')}")
    try:
        shutil.copy2(canon_path, ir_alias_path)
    except Exception:
        pass

    # Standardized measurements
    mass_resp = port.execute(
        "analyze_model",
        {"analysis_type": "mass_properties", "density": 1.0, "inertia_convention": "physics_iso"},
        port.get_state(),
    )
    if mass_resp.get("status") != "COMPLETED":
        raise RuntimeError(f"mass_properties failed for {key}: {mass_resp.get('error')}")
    mass_obj = parse_mass_properties_features((mass_resp.get("cadState") or {}).get("features") or [])

    if is_asm:
        geom_resp = port.execute(
            "analyze_assembly",
            {"analysis_type": "geometry", "bbox_mode": "tight", "precision": 9},
            port.get_state(),
        )
        comp_resp = port.execute(
            "analyze_assembly",
            {"analysis_type": "components"},
            port.get_state(),
        )
        comp_obj = parse_mass_properties_features((comp_resp.get("cadState") or {}).get("features") or [])
        (logs_dir / f"{key}.components.json").write_text(
            json.dumps(comp_obj, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    else:
        geom_resp = port.execute(
            "analyze_model",
            {"analysis_type": "geometry", "bbox_mode": "tight", "precision": 9},
            port.get_state(),
        )
        comp_obj = None
    if geom_resp.get("status") != "COMPLETED":
        raise RuntimeError(f"geometry failed for {key}: {geom_resp.get('error')}")
    geom_obj = parse_mass_properties_features((geom_resp.get("cadState") or {}).get("features") or [])

    (logs_dir / f"{key}.mass_properties.json").write_text(
        json.dumps(mass_obj, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (logs_dir / f"{key}.geometry.json").write_text(
        json.dumps(geom_obj, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    shot_quad = _save_quad_screenshot(port, shots_dir / f"{key}_quad.png", views="quad")
    shot_iso = None
    if is_asm:
        shot_iso = _save_quad_screenshot(port, shots_dir / f"{key}_iso.png", views="iso")

    metrics = evaluate_model_metrics(baseline, mass_obj, geom_obj, is_assembly=is_asm)
    if is_asm and isinstance(comp_obj, dict):
        comps = comp_obj.get("components") or []
        names = [c.get("name") for c in comps if c.get("name")]
        metrics["component_count"] = len(comps)
        metrics["unique_component_names"] = len(set(names))
        metrics["duplicate_components"] = len(names) - len(set(names))

    # Fillet audit summary
    fillet_outcomes: dict[str, int] = {}
    fillet_modes: dict[str, int] = {}
    for rec in res.node_log:
        if rec.get("type") == "fillet":
            st = rec.get("status") or "UNKNOWN"
            fillet_outcomes[st] = fillet_outcomes.get(st, 0) + 1
            mode = rec.get("fillet_execution_mode")
            if mode:
                fillet_modes[mode] = fillet_modes.get(mode, 0) + 1

    entry = {
        "model": key,
        "status": "COMPLETED",
        "file_path": str(canon_path),
        "nodes_total": res.nodes_total,
        "nodes_completed": res.nodes_completed,
        "wall_elapsed_s": elapsed,
        "applied_patches_count": len(applied_patches),
        "bypassed_sketch_constraints_count": len(res.bypassed_sketch_constraints),
        "fillet_outcomes": fillet_outcomes,
        "fillet_execution_modes": fillet_modes,
        "metrics": metrics,
        "screenshots": {"quad": shot_quad, "iso": shot_iso} if shot_iso else {"quad": shot_quad},
    }
    print(
        f"[ACCEPT] {key}: tier={metrics['tier']} V_rel={metrics['volume_rel_error']:.3e} "
        f"A_rel={metrics['area_rel_error']:.3e} CG={metrics['cg_dist_mm']:.5f}mm "
        f"BBox={metrics['bbox_max_abs_error_mm']:.5f}mm "
        f"PM={metrics['principal_moments_max_rel_error']} "
        f"Axis={metrics['principal_axis_max_angle_deg']}",
        flush=True,
    )
    if ckpt_path.exists():
        ckpt_path.unlink()
    return entry


def run_timeout_and_resume_verification(out_dir: Path) -> dict[str, Any]:
    """Live SW2026 verification of timeout receipt recovery, checkpoint resume & safety guards."""
    import uuid
    import execution_client
    from ir_execution_port import AdapterExecutionPort
    from pycompiler import compile_and_run, plan_safe_slices

    logs_dir = out_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "checks": {}}

    port = AdapterExecutionPort()
    _close_all_clean_docs(port)

    # 1. Timeout receipt recovery via artificially short HTTP read timeout
    port.execute("open_new_part", {"close_previous": True}, port.get_state())
    port.execute("create_sketch", {"plane": "Front", "on_face": False}, port.get_state())
    port.execute("add_sketch_entity", {"entity_type": "rectangle", "x1": -0.05, "y1": -0.05, "x2": 0.05, "y2": 0.05}, port.get_state())
    op_id = str(uuid.uuid4())
    old_to = execution_client.HTTP_TIMEOUT
    try:
        execution_client.HTTP_TIMEOUT = 0.01
        t_resp = execution_client.call_tool(
            "extrude_feature", op_id, port.get_state(), {"feature_type": "boss", "depth": 0.04}
        )
    finally:
        execution_client.HTTP_TIMEOUT = old_to
    tr_resp = port.execute("analyze_model", {"analysis_type": "features"}, port.get_state())
    feats = json.loads((tr_resp.get("cadState") or {}).get("features", ["{}"])[0]).get("features") or []
    extrude_feats = [f["name"] for f in feats if "Extrusion" in str(f.get("type", "")) or "拉伸" in str(f.get("name", ""))]
    report["checks"]["timeout_receipt_recovery"] = {
        "status": t_resp.get("status"),
        "operation_id": t_resp.get("operationId") or op_id,
        "extrude_feature_count": len(extrude_feats),
        "extrude_features": extrude_feats,
        "pass": t_resp.get("status") in ("COMPLETED", "DUPLICATE") and len(extrude_feats) == 1,
    }
    _close_all_clean_docs(port)

    # 2. Cross-slice checkpoint build + resume + safety guards
    test_graph = {
        "units": "meters",
        "nodes": [
            {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.1}]},
            {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.05},
            {"id": "n3", "type": "sketch", "ref": {"datum": "front", "offset": 0.05}, "profile": [{"kind": "circle", "diameter": 0.03}]},
            {"id": "n4", "type": "extrude", "sketch": "n3", "operation": "cut", "end": "through_all"},
        ],
    }
    slices = plan_safe_slices(test_graph, max_nodes=2)
    with tempfile.TemporaryDirectory() as td:
        ckpt = Path(td) / "live_ckpt.json"
        port.execute("open_new_part", {"close_previous": True}, port.get_state())
        r_full = compile_and_run(port, test_graph, checkpoint_path=str(ckpt), resume=False)
        part_doc = r_full.active_document

        # Guard A: modified graph rejected
        mod_graph = json.loads(json.dumps(test_graph))
        mod_graph["nodes"][1]["depth"] = 0.06
        r_mod = compile_and_run(port, mod_graph, checkpoint_path=str(ckpt), resume=True)

        # Guard B: switched active document rejected
        port.execute("open_new_part", {"close_previous": False}, port.get_state())
        r_doc = compile_and_run(port, test_graph, checkpoint_path=str(ckpt), resume=True)
        wrong_doc = port.execute("analyze_model", {"analysis_type": "geometry"}, port.get_state())["cadState"]["activeDocument"]
        port.execute("close_document", {"document": wrong_doc}, port.get_state())

        # Guard C: server_instance change reconciled against live tree
        ck_data = json.loads(ckpt.read_text(encoding="utf-8"))
        ck_data["server_instance"] = "old-restarted-instance"
        ck_data["completed_nodes"] = 3
        ck_data["pending_node"] = "n4"
        ck_data["last_completed_id"] = "n3"
        ck_data["operation_id"] = None
        last_feat = ck_data["node_features"].pop("n4", None)
        ckpt.write_text(json.dumps(ck_data, ensure_ascii=False), encoding="utf-8")
        r_rec = compile_and_run(port, test_graph, checkpoint_path=str(ckpt), resume=True)
        rec_status = next((x["status"] for x in r_rec.node_log if x.get("id") == "n4"), None)

        # Cross-slice build check
        _close_all_clean_docs(port)
        port.execute("open_new_part", {"close_previous": True}, port.get_state())
        sckpt = Path(td) / "slice_ctx.json"
        rs1 = compile_and_run(port, slices[0], checkpoint_path=str(sckpt))
        rs2 = compile_and_run(port, slices[1], checkpoint_path=str(sckpt), prior_context=str(sckpt))

        report["checks"]["checkpoint_graph_mismatch_guard"] = {
            "code": (r_mod.error or {}).get("code"),
            "pass": r_mod.status == "FAILED" and (r_mod.error or {}).get("code") == "CHECKPOINT_GRAPH_MISMATCH",
        }
        report["checks"]["checkpoint_document_mismatch_guard"] = {
            "code": (r_doc.error or {}).get("code"),
            "pass": r_doc.status == "FAILED" and (r_doc.error or {}).get("code") == "CHECKPOINT_DOCUMENT_MISMATCH",
        }
        report["checks"]["server_restart_tree_reconciliation"] = {
            "status": r_rec.status,
            "n4_status": rec_status,
            "expected_feature": last_feat,
            "pass": r_rec.status == "COMPLETED" and rec_status == "COMPLETED_RECONCILED",
        }
        report["checks"]["cross_slice_build"] = {
            "slice_count": len(slices),
            "slice0_status": rs1.status,
            "slice1_status": rs2.status,
            "pass": rs1.status == "COMPLETED" and rs2.status == "COMPLETED",
        }
    _close_all_clean_docs(port)
    report["all_passed"] = all(c.get("pass") for c in report["checks"].values())
    (logs_dir / "timeout_and_resume_verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[VERIFY] timeout_and_resume all_passed={report['all_passed']}", flush=True)
    return report


def _lf_sha256(path: Path) -> str:
    """Compute cross-platform LF-normalized SHA-256 matching crosscad_ir.evidence.sha256_file."""
    raw = path.read_bytes()
    if path.suffix.lower() in (".json", ".md", ".txt", ".yml", ".yaml", ".toml"):
        raw = raw.replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def _parse_transform(
    xform: list[float] | tuple[float, ...] | None,
    rotation_order: str = "row_major",
) -> tuple[list[list[float]], list[float]]:
    """Parse 12/13/16-element transform into (R_3x3, [tx, ty, tz]).

    SolidWorks returns 13 elements: [r00,r01,r02, r10,r11,r12, r20,r21,r22, tx,ty,tz, scale].
    """
    if not xform:
        return [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]], [0.0, 0.0, 0.0]
    vals = [float(v) for v in xform]
    if len(vals) == 16:
        r = [
            [vals[0], vals[1], vals[2]],
            [vals[4], vals[5], vals[6]],
            [vals[8], vals[9], vals[10]],
        ]
        t = [vals[3], vals[7], vals[11]]
        if rotation_order == "column_major":
            r = [[r[j][i] for j in range(3)] for i in range(3)]
            t = [vals[12], vals[13], vals[14]]
        return r, t
    if len(vals) in (12, 13):
        r = [
            [vals[0], vals[1], vals[2]],
            [vals[3], vals[4], vals[5]],
            [vals[6], vals[7], vals[8]],
        ]
        if rotation_order == "column_major":
            r = [[r[j][i] for j in range(3)] for i in range(3)]
        t = [vals[9], vals[10], vals[11]]
        return r, t
    raise ValueError(f"Unsupported transform length {len(vals)} (expected 12, 13, or 16)")


def _rotation_error_deg(r_exp: list[list[float]], r_meas: list[list[float]]) -> float:
    """Compute geodesic angle (degrees) between two 3x3 rotation matrices."""
    trace = 0.0
    for i in range(3):
        for k in range(3):
            trace += r_exp[k][i] * r_meas[k][i]
    cos_theta = max(-1.0, min(1.0, (trace - 1.0) * 0.5))
    return math.degrees(math.acos(cos_theta))


def compute_component_pose_errors(
    ir_graph: dict[str, Any],
    components_payload: dict[str, Any] | None,
    node_features: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compare expected IR component transforms against measured runtime component poses."""
    nodes = [n for n in (ir_graph.get("nodes") or []) if isinstance(n, dict)]
    comp_nodes = [n for n in nodes if n.get("type") == "component"]
    grounded_ids: set[str] = set()
    for n in comp_nodes:
        if n.get("fixed") is True and n.get("id"):
            grounded_ids.add(str(n["id"]))
    for n in nodes:
        if n.get("type") == "mate" and n.get("mate_type") == "lock":
            sides = n.get("sides") or []
            if len(sides) == 1 and isinstance(sides[0], dict) and sides[0].get("component"):
                grounded_ids.add(str(sides[0]["component"]))

    runtime_comps = list((components_payload or {}).get("components") or [])
    rt_by_name = {str(c.get("name")): c for c in runtime_comps if isinstance(c, dict) and c.get("name")}
    rt_rot_order = str((components_payload or {}).get("rotation_order") or "row_major")
    nf = node_features or {}

    entries: list[dict[str, Any]] = []
    max_trans = 0.0
    max_rot = 0.0
    matched = 0
    for idx, cnode in enumerate(comp_nodes):
        nid = str(cnode.get("id") or f"component_{idx}")
        exp_order = str(cnode.get("rotation_order") or "row_major")
        r_exp, t_exp = _parse_transform(cnode.get("transform"), exp_order)
        fixed_exp = nid in grounded_ids

        rt_name = nf.get(nid)
        rt_comp = rt_by_name.get(str(rt_name)) if rt_name else None
        if rt_comp is None and idx < len(runtime_comps):
            rt_comp = runtime_comps[idx]
            rt_name = str(rt_comp.get("name") or "")

        if rt_comp is None:
            entries.append(
                {
                    "component": nid,
                    "node_id": nid,
                    "runtime_name": rt_name,
                    "matched": False,
                    "translation_abs_m": None,
                    "rotation_deg": None,
                    "translation_error_m": None,
                    "rotation_error_deg": None,
                    "expected_origin_m": [round(float(x), 9) for x in t_exp],
                    "actual_origin_m": None,
                    "fixed_expected": fixed_exp,
                    "fixed_actual": None,
                    "suppression_state": None,
                }
            )
            continue

        matched += 1
        r_meas, t_meas = _parse_transform(rt_comp.get("transform"), rt_rot_order)
        t_err = math.sqrt(sum((t_meas[i] - t_exp[i]) ** 2 for i in range(3)))
        r_err = _rotation_error_deg(r_exp, r_meas)
        if t_err < 1e-18:
            t_err = 0.0
        if r_err < 1e-15:
            r_err = 0.0
        max_trans = max(max_trans, t_err)
        max_rot = max(max_rot, r_err)
        entries.append(
            {
                "component": nid,
                "node_id": nid,
                "runtime_name": str(rt_comp.get("name") or rt_name or ""),
                "matched": True,
                "translation_abs_m": t_err,
                "rotation_deg": r_err,
                "translation_error_m": t_err,
                "rotation_error_deg": r_err,
                "expected_origin_m": [round(float(x), 9) for x in t_exp],
                "actual_origin_m": [round(float(x), 9) for x in t_meas],
                "fixed_expected": fixed_exp,
                "fixed_actual": bool(rt_comp.get("fixed")) if rt_comp.get("fixed") is not None else None,
                "suppression_state": rt_comp.get("suppression_state"),
            }
        )

    return {
        "entries": entries,
        "max_translation_error_m": max_trans if matched else None,
        "max_rotation_error_deg": max_rot if matched else None,
        "matched_count": matched,
        "expected_count": len(comp_nodes),
    }


def compute_constraint_summary(
    ir_graph: dict[str, Any],
    node_log: list[dict[str, Any]],
    mates_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize IR mate nodes, solved/failed/gap outcomes, and optional live mate readback."""
    mate_nodes = [
        n for n in (ir_graph.get("nodes") or [])
        if isinstance(n, dict) and n.get("type") == "mate"
    ]
    log_by_id = {
        str(rec.get("id")): rec for rec in (node_log or [])
        if isinstance(rec, dict) and rec.get("id")
    }
    by_type: dict[str, int] = {}
    solved = 0
    failed = 0
    gapped = 0
    failed_ids: list[str] = []
    gap_ids: list[str] = []
    gaps: list[dict[str, Any]] = []
    for mn in mate_nodes:
        mid = str(mn.get("id") or "")
        mtype = str(mn.get("mate_type") or "unknown")
        by_type[mtype] = by_type.get(mtype, 0) + 1
        rec = log_by_id.get(mid) or {}
        st = str(rec.get("status") or "").upper()
        if st in ("COMPLETED", "COMPLETED_RECONCILED"):
            solved += 1
        elif st in ("SKIPPED", "GAP", "UNSUPPORTED"):
            gapped += 1
            gap_ids.append(mid)
            gaps.append({"id": mid, "mate_type": mtype, "reason": rec.get("note") or rec.get("error") or st})
        elif st:
            failed += 1
            failed_ids.append(mid)
            gaps.append({"id": mid, "mate_type": mtype, "reason": rec.get("error") or st})
        else:
            gapped += 1
            gap_ids.append(mid)
            gaps.append({"id": mid, "mate_type": mtype, "reason": "not_executed"})

    summary: dict[str, Any] = {
        "total": len(mate_nodes),
        "target_total": len(mate_nodes),
        "solved": solved,
        "failed": failed,
        "gapped": gapped,
        "failed_ids": failed_ids,
        "gap_ids": gap_ids,
        "mate_types": sorted(by_type.keys()),
        "gaps": gaps,
        "by_type": by_type,
    }
    if isinstance(mates_payload, dict):
        live_mates = mates_payload.get("mates")
        if isinstance(live_mates, list):
            summary["live_mate_count"] = len(live_mates)
            summary["live_errors"] = [
                {
                    "name": m.get("name"),
                    "mate_type": m.get("mate_type") or m.get("type"),
                    "error": m.get("error") or m.get("status"),
                }
                for m in live_mates
                if isinstance(m, dict) and (m.get("suppressed") or m.get("error"))
            ]
    return summary


def compute_part_sha256_map(
    pkg_dir: Path,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute LF-normalized SHA-256 map for package parts and verify against manifest entries."""
    sha_map: dict[str, str] = {}
    mismatches: list[dict[str, Any]] = []
    part_entries: list[dict[str, Any]] = []
    if isinstance(manifest, dict) and isinstance(manifest.get("parts"), list):
        part_entries = [p for p in manifest["parts"] if isinstance(p, dict) and (p.get("path") or p.get("ir_path"))]
    else:
        parts_dir = pkg_dir / "parts"
        if parts_dir.is_dir():
            for fp in sorted(parts_dir.rglob("*.ir.json")):
                part_entries.append({"path": fp.relative_to(pkg_dir).as_posix()})

    for rec in part_entries:
        rel = str(rec.get("path") or rec.get("ir_path")).replace("\\", "/")
        fp = pkg_dir / rel
        if not fp.is_file():
            mismatches.append({"path": rel, "error": "missing"})
            continue
        actual = _lf_sha256(fp)
        sha_map[rel] = actual
        exp = rec.get("sha256") or rec.get("ir_sha256")
        if exp and str(exp).lower() != actual.lower():
            mismatches.append({"path": rel, "expected": str(exp), "actual": actual})

    return {
        "part_sha256_map": sha_map,
        "verified": len(mismatches) == 0,
        "mismatches": mismatches,
    }


def build_assembly_metrics(
    pkg_dir: Path | None,
    ir_graph: dict[str, Any],
    node_log: list[dict[str, Any]],
    components_payload: dict[str, Any] | None,
    *,
    node_features: dict[str, str] | None = None,
    manifest: dict[str, Any] | None = None,
    mates_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build CrossCAD-IR v4.0 §4.1 assembly_metrics payload for crosscad-evidence/1."""
    pose = compute_component_pose_errors(ir_graph, components_payload, node_features=node_features)
    csum = compute_constraint_summary(ir_graph, node_log, mates_payload=mates_payload)
    if pkg_dir is not None and pkg_dir.is_dir():
        psha = compute_part_sha256_map(pkg_dir, manifest=manifest)
    else:
        psha = {"part_sha256_map": {}, "verified": True, "mismatches": []}
    return {
        "component_pose_errors": pose["entries"],
        "max_translation_error_m": pose["max_translation_error_m"],
        "max_rotation_error_deg": pose["max_rotation_error_deg"],
        "constraint_summary": csum,
        "part_sha256_map": psha["part_sha256_map"],
        "part_sha256_verified": psha["verified"],
        "part_sha256_mismatches": psha["mismatches"],
    }


def to_crosscad_evidence_assembly_metrics(asm_metrics: dict[str, Any]) -> dict[str, Any]:
    """Convert evaluator assembly_metrics to strict CrossCAD-IR PR #38 crosscad-evidence/1 schema."""
    poses_out: list[dict[str, Any]] = []
    for entry in asm_metrics.get("component_pose_errors") or []:
        if not isinstance(entry, dict):
            continue
        trans = entry.get("translation_abs_m")
        if trans is None:
            trans = entry.get("translation_error_m")
        rot = entry.get("rotation_deg")
        if rot is None:
            rot = entry.get("rotation_error_deg")
        if not isinstance(trans, (int, float)) or not isinstance(rot, (int, float)):
            continue
        comp_id = str(entry.get("component") or entry.get("node_id") or "")
        if not comp_id:
            continue
        rec: dict[str, Any] = {
            "component": comp_id,
            "translation_abs_m": float(trans),
            "rotation_deg": float(rot),
        }
        exp_o = entry.get("expected_origin_m")
        if isinstance(exp_o, list) and len(exp_o) == 3:
            rec["expected_origin_m"] = [float(x) for x in exp_o]
        act_o = entry.get("actual_origin_m")
        if isinstance(act_o, list) and len(act_o) == 3:
            rec["actual_origin_m"] = [float(x) for x in act_o]
        poses_out.append(rec)

    cs_in = asm_metrics.get("constraint_summary") or {}
    failed_ids = [str(x) for x in (cs_in.get("failed_ids") or [])]
    gap_ids = [str(x) for x in (cs_in.get("gap_ids") or [])]
    total = int(cs_in.get("total") if cs_in.get("total") is not None else cs_in.get("target_total") or 0)
    solved = int(cs_in.get("solved") or 0)
    failed = int(cs_in.get("failed") if cs_in.get("failed") is not None else len(failed_ids))
    gapped = int(cs_in.get("gapped") if cs_in.get("gapped") is not None else len(gap_ids))
    mate_types = list(cs_in.get("mate_types") or sorted((cs_in.get("by_type") or {}).keys()))
    cs_out: dict[str, Any] = {
        "total": total,
        "solved": solved,
        "failed": failed,
        "gapped": gapped,
        "failed_ids": failed_ids,
        "gap_ids": gap_ids,
        "mate_types": mate_types,
    }

    part_map = {
        str(k): str(v).lower()
        for k, v in (asm_metrics.get("part_sha256_map") or {}).items()
    }
    return {
        "component_pose_errors": poses_out,
        "constraint_summary": cs_out,
        "part_sha256_map": part_map,
    }


def evaluate_crosscad_package(
    port,
    pkg_dir: Path,
    out_dir: Path,
    *,
    final_reload: bool = True,
    capture_screenshots: bool = False,
) -> dict[str, Any]:
    """Build, optionally save/reload, and evaluate a crosscad-package/1 directory."""
    import server as mcp_server
    from pycompiler import compile_and_run

    pkg_dir = pkg_dir.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = pkg_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"manifest.json not found under {pkg_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    entry_rel = manifest.get("entry") or manifest.get("root") or manifest.get("ir_file")
    if not entry_rel:
        raise ValueError(f"manifest.json missing entry/root/ir_file: {manifest_path}")
    entry_path = pkg_dir / str(entry_rel)
    entry_ir = json.loads(entry_path.read_text(encoding="utf-8-sig"))
    is_asm = (
        str(manifest.get("kind") or "").lower() == "assembly"
        or str(entry_ir.get("document_type") or "").lower() == "assembly"
    )
    bl_rel = manifest.get("baseline_file") or "baseline.json"
    bl_path = pkg_dir / str(bl_rel)
    baseline = json.loads(bl_path.read_text(encoding="utf-8-sig")) if bl_path.is_file() else None

    _close_all_clean_docs(port)
    t0 = time.monotonic()
    node_log: list[dict[str, Any]] = []
    node_features: dict[str, str] = {}
    if is_asm:
        graph_obj, doc_reg, _meta, pkg_err = mcp_server._unpack_crosscad_package_manifest(
            manifest, str(manifest_path)
        )
        if pkg_err:
            raise RuntimeError(f"package unpack failed: {pkg_err}")
        port.execute("open_new_assembly", {"close_previous": True}, port.get_state())
        res = compile_and_run(port, graph_obj, doc_registry=doc_reg)
        node_log = list(res.node_log or [])
        node_features = {
            str(r.get("id")): str(r.get("feature_name"))
            for r in node_log
            if isinstance(r, dict) and r.get("id") and r.get("feature_name")
        }
        build_status = res.status
        build_err = res.error
        nodes_completed = res.nodes_completed
        nodes_total = res.nodes_total
    else:
        port.execute("open_new_part", {"close_previous": True}, port.get_state())
        res = compile_and_run(port, entry_ir)
        node_log = list(res.node_log or [])
        node_features = {
            str(r.get("id")): str(r.get("feature_name"))
            for r in node_log
            if isinstance(r, dict) and r.get("id") and r.get("feature_name")
        }
        build_status = res.status
        build_err = res.error
        nodes_completed = res.nodes_completed
        nodes_total = res.nodes_total
    elapsed = round(time.monotonic() - t0, 3)

    if build_status != "COMPLETED":
        _close_all_clean_docs(port)
        out = {
            "package": pkg_dir.name,
            "kind": "assembly" if is_asm else "part",
            "status": "FAILED",
            "error": build_err,
            "nodes_completed": nodes_completed,
            "nodes_total": nodes_total,
            "wall_elapsed_s": elapsed,
            "verify_mode": "final_reload" if final_reload else "memory",
        }
        (out_dir / "package_evaluation.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return out

    ext = ".SLDASM" if is_asm else ".SLDPRT"
    saved_path = out_dir / f"{pkg_dir.name}{ext}"
    saved = port.execute("save_document", {"file_path": str(saved_path)}, port.get_state())
    if saved.get("status") != "COMPLETED":
        raise RuntimeError(f"save_document failed: {saved.get('error')}")
    if final_reload:
        _close_all_clean_docs(port)
        op = port.execute("open_document", {"file_path": str(saved_path)}, port.get_state())
        if op.get("status") != "COMPLETED":
            raise RuntimeError(f"reopen failed: {op.get('error')}")

    mass_resp = port.execute(
        "analyze_model",
        {"analysis_type": "mass_properties", "density": 1000.0, "inertia_convention": "physics_iso"},
        port.get_state(),
    )
    if mass_resp.get("status") != "COMPLETED":
        raise RuntimeError(f"mass_properties failed: {mass_resp.get('error')}")
    mass_obj = parse_mass_properties_features((mass_resp.get("cadState") or {}).get("features") or [])

    comp_obj: dict[str, Any] | None = None
    mates_obj: dict[str, Any] | None = None
    if is_asm:
        geom_resp = port.execute(
            "analyze_assembly",
            {"analysis_type": "geometry", "bbox_mode": "tight", "precision": 9},
            port.get_state(),
        )
        comp_resp = port.execute("analyze_assembly", {"analysis_type": "components"}, port.get_state())
        if comp_resp.get("status") == "COMPLETED":
            comp_obj = parse_mass_properties_features((comp_resp.get("cadState") or {}).get("features") or [])
        mates_resp = port.execute("analyze_assembly", {"analysis_type": "mates"}, port.get_state())
        if mates_resp.get("status") == "COMPLETED":
            mates_obj = parse_mass_properties_features((mates_resp.get("cadState") or {}).get("features") or [])
    else:
        geom_resp = port.execute(
            "analyze_model",
            {"analysis_type": "geometry", "bbox_mode": "tight", "precision": 9},
            port.get_state(),
        )
    if geom_resp.get("status") != "COMPLETED":
        raise RuntimeError(f"geometry failed: {geom_resp.get('error')}")
    geom_obj = parse_mass_properties_features((geom_resp.get("cadState") or {}).get("features") or [])

    shots = None
    if capture_screenshots:
        shots = _save_quad_screenshot(port, out_dir / "screenshots" / f"{pkg_dir.name}_quad.png", views="quad")

    _close_all_clean_docs(port)

    metrics = (
        evaluate_model_metrics(baseline, mass_obj, geom_obj, is_assembly=is_asm)
        if isinstance(baseline, dict) and "volume_m3" in baseline
        else {"tier": "unknown"}
    )
    asm_metrics = (
        build_assembly_metrics(
            pkg_dir,
            entry_ir,
            node_log,
            comp_obj,
            node_features=node_features,
            manifest=manifest,
            mates_payload=mates_obj,
        )
        if is_asm
        else None
    )
    out: dict[str, Any] = {
        "package": pkg_dir.name,
        "kind": "assembly" if is_asm else "part",
        "status": "COMPLETED",
        "verify_mode": "final_reload" if final_reload else "memory",
        "fixture": str(entry_rel).replace("\\", "/"),
        "fixture_sha256": _lf_sha256(entry_path),
        "baseline_sha256": _lf_sha256(bl_path) if bl_path.is_file() else None,
        "nodes_completed": nodes_completed,
        "nodes_total": nodes_total,
        "wall_elapsed_s": elapsed,
        "metrics": metrics,
        "assembly_metrics": asm_metrics,
        "screenshots": shots,
    }
    (out_dir / "package_evaluation.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ir-root", default=str(DEFAULT_IR_ROOT))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--models", nargs="*", default=None, help="Optional subset of model keys to rebuild")
    parser.add_argument("--skip-timeout-resume", action="store_true")
    parser.add_argument("--only-timeout-resume", action="store_true")
    parser.add_argument("--evaluate-saved", action="store_true")
    parser.add_argument("--package", default=None, help="Path to a crosscad-package/1 directory to evaluate")
    parser.add_argument("--no-reload", action="store_true", help="Skip save/close/reopen when using --package")
    parser.add_argument("--screenshots", action="store_true", help="Capture quad screenshots when using --package")
    args = parser.parse_args()

    if args.package:
        from ir_execution_port import AdapterExecutionPort
        port = AdapterExecutionPort()
        pkg_dir = Path(args.package)
        out_dir = Path(args.out_dir) if args.out_dir != str(DEFAULT_OUT_DIR) else Path(tempfile.mkdtemp(prefix="crosscad_pkg_eval_"))
        rep = evaluate_crosscad_package(
            port,
            pkg_dir,
            out_dir,
            final_reload=not args.no_reload,
            capture_screenshots=args.screenshots,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2), flush=True)
        tier_ok = (rep.get("metrics") or {}).get("tier") == "core_strict"
        asm_m = rep.get("assembly_metrics")
        asm_ok = True
        if isinstance(asm_m, dict):
            asm_ok = (
                bool(asm_m.get("part_sha256_verified"))
                and int((asm_m.get("constraint_summary") or {}).get("failed", 0)) == 0
            )
        return 0 if rep.get("status") == "COMPLETED" and tier_ok and asm_ok else 1

    ir_root = Path(args.ir_root)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.evaluate_saved:
        hash_check = verify_manifest_hashes(ir_root)
        logs_dir = out_dir / "logs"
        summary_path = out_dir / "acceptance_summary.json"
        prev = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
        prev_map = {m["model"]: m for m in (prev.get("models") or [])}
        updated_models = []
        for key in hash_check["build_order"]:
            is_asm = "asm" in key.lower()
            base_path = ir_root / ("assemblies" if is_asm else "parts") / f"{key}.baseline.json"
            mass_path = logs_dir / f"{key}.mass_properties.json"
            geom_path = logs_dir / f"{key}.geometry.json"
            log_path = logs_dir / f"{key}.log.json"
            if not (base_path.is_file() and mass_path.is_file() and geom_path.is_file()):
                continue
            baseline = json.loads(base_path.read_text(encoding="utf-8-sig"))
            mass_obj = json.loads(mass_path.read_text(encoding="utf-8-sig"))
            geom_obj = json.loads(geom_path.read_text(encoding="utf-8-sig"))
            metrics = evaluate_model_metrics(baseline, mass_obj, geom_obj, is_assembly=is_asm)
            comp_path = logs_dir / f"{key}.components.json"
            if is_asm and comp_path.is_file():
                comp_obj = json.loads(comp_path.read_text(encoding="utf-8-sig"))
                comps = comp_obj.get("components") or []
                names = [c.get("name") for c in comps if c.get("name")]
                metrics["component_count"] = len(comps)
                metrics["unique_component_names"] = len(set(names))
                metrics["duplicate_components"] = len(names) - len(set(names))
            entry = dict(prev_map.get(key) or {"model": key, "status": "COMPLETED"})
            entry["metrics"] = metrics
            if log_path.is_file():
                lg = json.loads(log_path.read_text(encoding="utf-8-sig"))
                fillet_outcomes: dict[str, int] = {}
                fillet_modes: dict[str, int] = {}
                for rec in lg.get("node_log") or []:
                    if rec.get("type") == "fillet":
                        st = rec.get("status") or "UNKNOWN"
                        fillet_outcomes[st] = fillet_outcomes.get(st, 0) + 1
                        mode = rec.get("fillet_execution_mode")
                        if mode:
                            fillet_modes[mode] = fillet_modes.get(mode, 0) + 1
                entry["fillet_outcomes"] = fillet_outcomes
                entry["fillet_execution_modes"] = fillet_modes
                entry["bypassed_sketch_constraints_count"] = len(lg.get("bypassed_sketch_constraints") or [])
                entry["applied_patches_count"] = int(lg.get("applied_patches_count") or len(lg.get("applied_patches") or []))
            updated_models.append(entry)
            print(
                f"[ACCEPT] {key}: tier={metrics['tier']} V_rel={metrics['volume_rel_error']:.3e} "
                f"A_rel={metrics['area_rel_error']:.3e} CG={metrics['cg_dist_mm']:.5f}mm "
                f"BBox={metrics['bbox_max_abs_error_mm']:.5f}mm "
                f"PM={metrics['principal_moments_max_rel_error']} "
                f"Axis={metrics['principal_axis_max_angle_deg']}",
                flush=True,
            )
        prev["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        prev["hash_check_after"] = hash_check
        prev["models"] = updated_models
        to_path = logs_dir / "timeout_and_resume_verification.json"
        if to_path.is_file():
            prev["timeout_and_resume"] = json.loads(to_path.read_text(encoding="utf-8-sig"))
        summary_path.write_text(json.dumps(prev, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[DONE] re-evaluated {len(updated_models)} model(s) -> {summary_path} | hash_ok={hash_check['ok']}", flush=True)
        return 0 if hash_check["ok"] else 1

    if args.only_timeout_resume:
        timeout_report = run_timeout_and_resume_verification(out_dir)
        summary_path = out_dir / "acceptance_summary.json"
        if summary_path.is_file():
            prev = json.loads(summary_path.read_text(encoding="utf-8"))
            prev["timeout_and_resume"] = timeout_report
            summary_path.write_text(json.dumps(prev, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0 if timeout_report.get("all_passed") else 1

    hash_check = verify_manifest_hashes(ir_root)
    print(f"[HASH] before: ok={hash_check['ok']} checked={hash_check['checked']} mismatches={len(hash_check['mismatches'])}", flush=True)
    if not hash_check["ok"]:
        return 2

    from ir_execution_port import AdapterExecutionPort
    port = AdapterExecutionPort()

    build_order = args.models if args.models else list(hash_check["build_order"])
    results = []
    for key in build_order:
        is_asm = "asm" in key.lower()
        entry = _build_one(port, ir_root, out_dir, key, is_asm=is_asm)
        results.append(entry)
        if entry["status"] != "COMPLETED":
            break

    _close_all_clean_docs(port)

    timeout_report = None
    if not args.skip_timeout_resume and all(r["status"] == "COMPLETED" for r in results):
        timeout_report = run_timeout_and_resume_verification(out_dir)

    hash_after = verify_manifest_hashes(ir_root)
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ir_root": str(ir_root),
        "out_dir": str(out_dir),
        "hash_check_before": hash_check,
        "hash_check_after": hash_after,
        "models": results,
        "timeout_and_resume": timeout_report,
    }
    summary_path = out_dir / "acceptance_summary.json"
    if args.models and summary_path.is_file():
        prev = json.loads(summary_path.read_text(encoding="utf-8"))
        prev_map = {m["model"]: m for m in prev.get("models") or []}
        for r in results:
            prev_map[r["model"]] = r
        summary["models"] = [prev_map[k] for k in hash_check["build_order"] if k in prev_map]
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[DONE] summary saved to {summary_path} | hash_after_ok={hash_after['ok']}", flush=True)
    return 0 if all(r["status"] == "COMPLETED" for r in results) and hash_after["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
