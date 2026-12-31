"""SW-09: L3 real-machine `crosscad-evidence/1` generator for SolidWorks.

Runs CrossCAD-IR conformance fixtures on live SolidWorks with Gate F `final_reload`
(build -> save temp .SLDPRT -> close -> reopen -> mass_properties(precision=12) + geometry),
compares against exact SI analytic baselines (or cross-verified Creo/CATIA baselines for
variable-radius fillet parts) via `crosscad_ir.baseline.compare()`, writes `crosscad-evidence/1`
JSON files, and verifies every output file via `crosscad_ir.evidence.verify_file()`.

Usage:
    .venv\\Scripts\\python.exe scripts\\crosscad_evidence.py \\
        --repo-root D:\\CrossCAD-IR\\CrossCAD-IR \\
        --out-dir build\\sw_l3_evidence \\
        --fixtures all
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import pathlib
import sys
import tempfile
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "adapters" / "claude") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "adapters" / "claude"))

import crosscad_ir  # noqa: E402
from crosscad_ir import baseline as cc_baseline  # noqa: E402
from crosscad_ir import evidence as cc_evidence  # noqa: E402

_FIXTURE_SPECS: list[tuple[str, str, str]] = [
    ("F1", "conformance/valid/frame/F1_creo_sketchframe_flipped_revFalse.ir.json", "creo"),
    ("F2", "conformance/valid/frame/F2_creo_sketchframe_flipped_revTrue.ir.json", "creo"),
    ("F3", "conformance/valid/frame/F3_sw_canonical_flipped_revFalse.ir.json", "hand_authored"),
    ("F4", "conformance/valid/frame/F4_control_normal_revFalse.ir.json", "creo"),
    ("F5", "conformance/valid/frame/F5_backface_creo_sketchframe_revFalse.ir.json", "creo"),
    ("F6", "conformance/valid/frame/F6_backface_sw_canonical_revTrue.ir.json", "hand_authored"),
    ("N1", "conformance/valid/frame/N1_sketchframe_aligned_revTrue.ir.json", "hand_authored"),
    ("N2", "conformance/valid/frame/N2_canonical_aligned_revFalse.ir.json", "hand_authored"),
    ("N3", "conformance/valid/frame/N3_canonical_aligned_revTrue.ir.json", "hand_authored"),
    ("N4", "conformance/valid/frame/N4_canonical_flipped_revTrue.ir.json", "hand_authored"),
    ("dual_verified_plate", "conformance/valid/core/dual_verified_plate.json", "hand_authored"),
    ("surface_cut_var_fillet", "conformance/valid/core/surface_cut_var_fillet.json", "hand_authored"),
    ("sweep_non_adjacent_sketch", "conformance/valid/core/sweep_non_adjacent_sketch.json", "hand_authored"),
]


def _box_baseline(
    dx: float, dy: float, dz: float, cx: float, cy: float, cz: float, density: float = 1000.0
) -> dict[str, Any]:
    vol = dx * dy * dz
    area = 2.0 * (dx * dy + dx * dz + dy * dz)
    mass = vol * density
    return {
        "volume_m3": vol,
        "surface_area_m2": area,
        "tight_bbox_m": {
            "min": [cx - dx / 2.0, cy - dy / 2.0, cz - dz / 2.0],
            "max": [cx + dx / 2.0, cy + dy / 2.0, cz + dz / 2.0],
        },
        "center_of_mass_m": [cx, cy, cz],
        "inertia_com_kg_m2": {
            "Ixx": mass * (dy * dy + dz * dz) / 12.0,
            "Iyy": mass * (dx * dx + dz * dz) / 12.0,
            "Izz": mass * (dx * dx + dy * dy) / 12.0,
            "Ixy": 0.0,
            "Ixz": 0.0,
            "Iyz": 0.0,
            "inertia_product_sign": "physics",
        },
    }


def _f5_protruding_baseline(density: float = 1000.0) -> dict[str, Any]:
    # Base 0.08 x 0.06 x 0.02 centered at (0, 0, 0) + boss 0.02 x 0.02 x 0.015 centered at (0, 0, -0.0175)
    b1 = (0.08, 0.06, 0.02, 0.0)
    b2 = (0.02, 0.02, 0.015, -0.0175)
    v1 = b1[0] * b1[1] * b1[2]
    v2 = b2[0] * b2[1] * b2[2]
    m1, m2 = v1 * density, v2 * density
    mt = m1 + m2
    cz = (m1 * b1[3] + m2 * b2[3]) / mt
    ixx = (
        m1 * (b1[1] ** 2 + b1[2] ** 2) / 12.0 + m1 * (b1[3] - cz) ** 2
        + m2 * (b2[1] ** 2 + b2[2] ** 2) / 12.0 + m2 * (b2[3] - cz) ** 2
    )
    iyy = (
        m1 * (b1[0] ** 2 + b1[2] ** 2) / 12.0 + m1 * (b1[3] - cz) ** 2
        + m2 * (b2[0] ** 2 + b2[2] ** 2) / 12.0 + m2 * (b2[3] - cz) ** 2
    )
    izz = m1 * (b1[0] ** 2 + b1[1] ** 2) / 12.0 + m2 * (b2[0] ** 2 + b2[1] ** 2) / 12.0
    area = 2.0 * (b1[0] * b1[1] + b1[0] * b1[2] + b1[1] * b1[2]) + 4.0 * b2[0] * b2[2]
    return {
        "volume_m3": v1 + v2,
        "surface_area_m2": area,
        "tight_bbox_m": {"min": [-0.04, -0.03, -0.025], "max": [0.04, 0.03, 0.01]},
        "center_of_mass_m": [0.0, 0.0, cz],
        "inertia_com_kg_m2": {
            "Ixx": ixx, "Iyy": iyy, "Izz": izz,
            "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0,
            "inertia_product_sign": "physics",
        },
    }


def _dual_verified_plate_baseline(density: float = 1000.0) -> dict[str, Any]:
    # 0.08 x 0.06 x 0.02 (z in [0, 0.02]), through hole d=0.01 at (0.02, 0), fillet r=0.003 at (0.04, 0.03)
    w, d, h = 0.08, 0.06, 0.02
    rh = 0.005
    xh = 0.02
    rf = 0.003
    v_box = w * d * h
    v_hole = math.pi * rh * rh * h
    a_fillet = (1.0 - math.pi / 4.0) * rf * rf
    v_fil = a_fillet * h
    v_tot = v_box - v_hole - v_fil
    # Fillet 2D cutout centroid offset from corner (w/2, d/2):
    # integral over square [0,r]^2 minus quarter circle centered at (0,0) -> c_from_corner
    c_off = rf * (1.0 - 2.0 / 3.0) / (4.0 - math.pi)
    xf = w / 2.0 - c_off
    yf = d / 2.0 - c_off
    cx = (-v_hole * xh - v_fil * xf) / v_tot
    cy = (-v_fil * yf) / v_tot
    cz = h / 2.0
    area_top_bot = 2.0 * (w * d - math.pi * rh * rh - a_fillet)
    area_sides = 2.0 * (w + d) * h - 2.0 * rf * h + (math.pi / 2.0) * rf * h + 2.0 * math.pi * rh * h
    return {
        "volume_m3": v_tot,
        "surface_area_m2": area_top_bot + area_sides,
        "tight_bbox_m": {"min": [-0.04, -0.03, 0.0], "max": [0.04, 0.03, 0.02]},
        "center_of_mass_m": [cx, cy, cz],
        # Leave inertia optional (analytic quarter-fillet corner product inertia omitted)
        "inertia_com_kg_m2": None,
    }


def _surface_cut_var_fillet_baseline() -> dict[str, Any]:
    # Cross-verified Creo 10 (v0.127.0) reference baseline from CrossCAD-IR PR #14
    return {
        "volume_m3": 7.19924988e-05,
        "surface_area_m2": 0.013789285,
        "tight_bbox_m": {"min": [-0.04, -0.03, 0.0], "max": [0.04, 0.03, 0.015]},
        "center_of_mass_m": [-4.130e-6, -3.088e-6, 0.00749983],
        "inertia_com_kg_m2": None,
    }


def _cylinder_z_baseline(radius: float, height: float, density: float = 1000.0) -> dict[str, Any]:
    vol = math.pi * radius * radius * height
    area = 2.0 * math.pi * radius * height + 2.0 * math.pi * radius * radius
    mass = vol * density
    ixx = mass * (3.0 * radius * radius + height * height) / 12.0
    izz = mass * radius * radius / 2.0
    return {
        "volume_m3": vol,
        "surface_area_m2": area,
        "tight_bbox_m": {"min": [-radius, -radius, 0.0], "max": [radius, radius, height]},
        "center_of_mass_m": [0.0, 0.0, height / 2.0],
        "inertia_com_kg_m2": {
            "Ixx": ixx, "Iyy": ixx, "Izz": izz,
            "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0,
            "inertia_product_sign": "physics",
        },
    }


def expected_baseline_for(label: str, density: float = 1000.0) -> dict[str, Any]:
    # F1..F4: 0.06 x 0.04 x 0.02 with cx=0.01, cy=0.0 (frame flips ydir, keeps +xdir)
    if label == "F1":
        return _box_baseline(0.06, 0.04, 0.02, 0.01, 0.0, -0.01, density=density)
    if label in ("F2", "F3", "F4"):
        return _box_baseline(0.06, 0.04, 0.02, 0.01, 0.0, 0.01, density=density)
    if label == "F5":
        return _f5_protruding_baseline(density=density)
    if label == "F6":
        return _box_baseline(0.08, 0.06, 0.02, 0.0, 0.0, 0.0, density=density)
    # N1..N4: 0.06 x 0.04 x 0.02 with cx=0.01, cy=0.005 (check y sign for flipped frame in N4)
    if label == "N1":
        return _box_baseline(0.06, 0.04, 0.02, 0.01, 0.005, -0.01, density=density)
    if label == "N2":
        return _box_baseline(0.06, 0.04, 0.02, 0.01, 0.005, 0.01, density=density)
    if label == "N3":
        return _box_baseline(0.06, 0.04, 0.02, 0.01, 0.005, -0.01, density=density)
    if label == "N4":
        return _box_baseline(0.06, 0.04, 0.02, 0.01, -0.005, -0.01, density=density)
    if label == "dual_verified_plate":
        return _dual_verified_plate_baseline(density=density)
    if label == "surface_cut_var_fillet":
        return _surface_cut_var_fillet_baseline()
    if label == "sweep_non_adjacent_sketch":
        return _cylinder_z_baseline(0.005, 0.05, density=density)
    raise KeyError(f"No reference baseline defined for fixture {label!r}")


def build_evidence_payload(
    *,
    repo_root: pathlib.Path,
    fixture_rel: str,
    source_cad: str,
    target_cad_version: str,
    server_version: str,
    crosscad_ir_version: str,
    verify_mode: str,
    cmp_result: dict[str, Any],
    warnings: list[str],
    gaps: list[str],
    operator: str,
    notes: str = "",
    baseline_sha256: str | None = None,
    assembly_metrics: dict[str, Any] | None = None,
    output_kind: str | None = None,
    open_sheet_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fpath = repo_root / fixture_rel
    fsha = cc_evidence.sha256_file(fpath)
    verdict = str(cmp_result.get("verdict") or "UNKNOWN")
    if verdict == "PASS_CORE_STRICT":
        ev_res = "PASS_CORE_STRICT"
    elif verdict == "PASS_APPROXIMATED":
        ev_res = "PASS_APPROXIMATED"
    elif gaps:
        ev_res = "GAP"
    elif verdict.startswith("FAIL"):
        ev_res = "FAIL"
    else:
        ev_res = "UNKNOWN"
    payload = {
        "evidence_schema": "crosscad-evidence/1",
        "fixture": fixture_rel.replace("\\", "/"),
        "fixture_sha256": fsha,
        "link": {"source_cad": source_cad, "target_cad": "solidworks"},
        "target": {
            "cad_version": target_cad_version,
            "server": f"MCP_Solidworks_Mechdog {server_version}",
            "crosscad_ir_package": crosscad_ir_version,
        },
        "level": "L3",
        "verify_mode": verify_mode,
        "transfer_tier": "feature",
        "result": ev_res,
        "metrics": dict(cmp_result.get("metrics") or {}),
        "baseline_sha256": baseline_sha256,
        "gaps": list(gaps),
        "warnings": list(warnings),
        "notes": notes,
        "run_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "operator": operator,
    }
    if output_kind is not None:
        payload["output_kind"] = output_kind
    if isinstance(open_sheet_metrics, dict):
        payload["open_sheet_metrics"] = open_sheet_metrics
    if isinstance(assembly_metrics, dict):
        payload["assembly_metrics"] = assembly_metrics
    return payload


def _parse_kv_items(resp: Any, server_mod: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for it in server_mod._analysis_items(resp) if isinstance(resp, dict) else []:
        if "=" in it:
            k, v = it.split("=", 1)
            vs = v.strip()
            if (vs.startswith("[") and vs.endswith("]")) or (vs.startswith("{") and vs.endswith("}")):
                try:
                    out[k] = json.loads(vs)
                    continue
                except Exception:
                    pass
            try:
                out[k] = float(vs)
            except ValueError:
                out[k] = vs
    return out


def _actual_baseline_from_sw(
    mp: dict[str, Any],
    gm: dict[str, Any],
    include_inertia: bool,
    *,
    output_kind: str = "solid",
) -> dict[str, Any]:
    if output_kind == "open_sheet":
        actual_os: dict[str, Any] = {
            "output_kind": "open_sheet",
            "solid_count": int(gm.get("bodies") or 0),
            "volume_m3": 0.0,
            "surface_area_m2": gm.get("surface_area"),
            "tight_bbox_m": {
                "min": [gm.get("bbox_min_x"), gm.get("bbox_min_y"), gm.get("bbox_min_z")],
                "max": [gm.get("bbox_max_x"), gm.get("bbox_max_y"), gm.get("bbox_max_z")],
            },
        }
        acg = gm.get("area_centroid")
        if isinstance(acg, list) and len(acg) == 3:
            actual_os["area_centroid_m"] = [float(c) for c in acg]
        if gm.get("boundary_loops") is not None:
            actual_os["boundary_loops"] = int(gm["boundary_loops"])
        comps = gm.get("connected_components")
        if comps is None and gm.get("surface_bodies") is not None:
            comps = gm["surface_bodies"]
        if comps is not None:
            actual_os["connected_components"] = int(comps)
        if isinstance(gm.get("normal_dir"), list) and len(gm["normal_dir"]) == 3:
            actual_os["normal_dir"] = [float(c) for c in gm["normal_dir"]]
        return actual_os
    actual: dict[str, Any] = {
        "volume_m3": mp.get("volume"),
        "surface_area_m2": mp.get("surface_area"),
        "tight_bbox_m": {
            "min": [gm.get("bbox_min_x"), gm.get("bbox_min_y"), gm.get("bbox_min_z")],
            "max": [gm.get("bbox_max_x"), gm.get("bbox_max_y"), gm.get("bbox_max_z")],
        },
        "center_of_mass_m": [mp.get("cx"), mp.get("cy"), mp.get("cz")],
    }
    if include_inertia and all(isinstance(mp.get(k), (int, float)) for k in ("Ixx", "Iyy", "Izz")):
        actual["inertia_com_kg_m2"] = {
            "Ixx": float(mp["Ixx"]),
            "Iyy": float(mp["Iyy"]),
            "Izz": float(mp["Izz"]),
            "Ixy": float(mp.get("Ixy") or 0.0),
            "Ixz": float(mp.get("Ixz") or 0.0),
            "Iyz": float(mp.get("Iyz") or 0.0),
            "inertia_product_sign": "solidworks_engineering",
        }
    return actual


def _discover_tasks(repo_root: pathlib.Path, args: argparse.Namespace) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    if args.handoff_packages:
        src_dir = repo_root / "handoff" / args.handoff_source
        if not src_dir.is_dir():
            raise FileNotFoundError(f"Handoff source dir not found: {src_dir}")
        wanted = (
            None
            if args.handoff_packages == "all"
            else {s.strip() for s in args.handoff_packages.split(",") if s.strip()}
        )
        for pkg_dir in sorted(p for p in src_dir.iterdir() if p.is_dir()):
            if wanted is not None and pkg_dir.name not in wanted:
                continue
            man_path = pkg_dir / "manifest.json"
            ir_path = pkg_dir / "model.ir.json"
            bl_path = pkg_dir / "baseline.json"
            if not (man_path.is_file() and ir_path.is_file() and bl_path.is_file()):
                continue
            man = json.loads(man_path.read_text(encoding="utf-8-sig"))
            ir_file = man.get("ir_file") or "model.ir.json"
            bl_file = man.get("baseline_file") or "baseline.json"
            tasks.append({
                "label": pkg_dir.name,
                "rel": (pkg_dir / ir_file).relative_to(repo_root).as_posix(),
                "src_cad": man.get("source_cad") or args.handoff_source,
                "baseline_path": pkg_dir / bl_file,
                "is_handoff": True,
            })
        return tasks

    wanted = None if args.fixtures == "all" else {s.strip() for s in args.fixtures.split(",") if s.strip()}
    for label, rel, src_cad in _FIXTURE_SPECS:
        if wanted is None or label in wanted:
            tasks.append({
                "label": label,
                "rel": rel,
                "src_cad": src_cad,
                "baseline_path": None,
                "is_handoff": False,
            })
    return tasks


def run_live(args: argparse.Namespace) -> int:
    import server  # noqa: E402

    repo_root = pathlib.Path(args.repo_root).resolve()
    out_dir = pathlib.Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    tasks = _discover_tasks(repo_root, args)
    if not tasks:
        print(f"No fixtures/packages matched (fixtures={args.fixtures!r}, handoff={args.handoff_packages!r})")
        return 1

    server.ensure_ready()
    sinfo = json.loads(server.server_info())
    sw_ver = sinfo.get("sw_version") or "unknown"
    mcp_ver = sinfo.get("version") or "unknown"
    cc_ver = getattr(crosscad_ir, "__version__", "unknown")
    cad_label = f"SolidWorks {sw_ver}"
    today = datetime.datetime.now().strftime("%Y%m%d")

    server.close_document(close_all_unsaved=True)
    failures = 0

    with tempfile.TemporaryDirectory() as td:
        td_real = server._norm_long_path(td)
        for task in tasks:
            label = task["label"]
            rel = task["rel"]
            src_cad = task["src_cad"]
            bl_path: pathlib.Path | None = task["baseline_path"]
            fpath = repo_root / rel
            bl_sha: str | None = None
            print(f"=== {label}: {rel} ===")
            warnings: list[str] = []
            gaps: list[str] = []
            out_kind: str | None = None
            os_metrics: dict[str, Any] | None = None
            saved_path = os.path.join(td_real, f"ev_{label}.SLDPRT")
            try:
                receipt = server.submit_feature_graph(
                    graph_file=str(fpath),
                    sketch_mode="frozen",
                    discard_on_failure=True,
                )
                if "warnings=" in receipt:
                    warnings.append(receipt.split("warnings=", 1)[1].split(" | ", 1)[0])
                if args.verify_mode == "final_reload":
                    server.save_document(file_path=saved_path)
                    server.close_document(close_all=True)
                    server.open_document(file_path=saved_path)
                gm = _parse_kv_items(server._call_raw("analyze_model", {"analysis_type": "geometry"}), server)
                is_open_sheet = (int(gm.get("bodies") or 0) == 0 and int(gm.get("surface_bodies") or 0) > 0)
                if is_open_sheet:
                    out_kind = "open_sheet"
                    mp = {}
                    density = 1000.0
                else:
                    mp = _parse_kv_items(server._call_raw("analyze_model", {"analysis_type": "mass_properties", "precision": 12}), server)
                    density = float(mp.get("density") or 1000.0)
                if bl_path is not None:
                    exp_bl = json.loads(bl_path.read_text(encoding="utf-8-sig"))
                    bl_sha = cc_evidence.sha256_file(bl_path)
                else:
                    exp_bl = expected_baseline_for(label, density=density)
                if is_open_sheet:
                    act_bl = _actual_baseline_from_sw(mp, gm, include_inertia=False, output_kind="open_sheet")
                    print(
                        f"  RAW [open_sheet] area={gm.get('surface_area')} "
                        f"area_centroid={gm.get('area_centroid')} loops={gm.get('boundary_loops')} "
                        f"comps={gm.get('connected_components')} normal={gm.get('normal_dir')}"
                    )
                    cmp_res = cc_baseline.compare(exp_bl, act_bl, tier="core_strict", output_kind="open_sheet")
                    os_metrics = {"solid_count": int(gm.get("bodies") or 0)}
                    if gm.get("boundary_loops") is not None:
                        os_metrics["boundary_loops"] = int(gm["boundary_loops"])
                    if gm.get("connected_components") is not None:
                        os_metrics["connected_components"] = int(gm["connected_components"])
                    if isinstance(exp_bl.get("normal_dir"), list) and isinstance(gm.get("normal_dir"), list):
                        en = exp_bl["normal_dir"]
                        an = gm["normal_dir"]
                        el = math.sqrt(sum(float(c) ** 2 for c in en))
                        al = math.sqrt(sum(float(c) ** 2 for c in an))
                        if el > 1e-12 and al > 1e-12:
                            enn = [float(c) / el for c in en]
                            ann = [float(c) / al for c in an]
                            dot_v = sum(enn[i] * ann[i] for i in range(3))
                            cx = enn[1] * ann[2] - enn[2] * ann[1]
                            cy = enn[2] * ann[0] - enn[0] * ann[2]
                            cz = enn[0] * ann[1] - enn[1] * ann[0]
                            cl = math.sqrt(cx * cx + cy * cy + cz * cz)
                            os_metrics["max_normal_deg"] = math.degrees(math.atan2(cl, dot_v))
                            os_metrics["normal_reversed"] = bool(dot_v < 0.0)
                else:
                    act_bl = _actual_baseline_from_sw(mp, gm, include_inertia=(exp_bl.get("inertia_com_kg_m2") is not None))
                    print(
                        f"  RAW vol={mp.get('volume')} area={mp.get('surface_area')} "
                        f"COG_z={mp.get('cz')} bbox_z=[{gm.get('bbox_min_z')}, {gm.get('bbox_max_z')}]"
                    )
                    cmp_res = cc_baseline.compare(exp_bl, act_bl, tier="core_strict")
                if task["is_handoff"]:
                    notes = f"Cross-CAD handoff package replay vs {src_cad} baseline.json; {args.verify_mode} verified on {cad_label}."
                else:
                    notes = (
                        f"Analytic SI baseline (density={density}); {args.verify_mode} verified on {cad_label}."
                        if label != "surface_cut_var_fillet"
                        else f"Cross-verified vs Creo 10 (v0.127.0) baseline; {args.verify_mode} verified on {cad_label}."
                    )
            except Exception as ex:  # noqa: BLE001
                cmp_res = {"verdict": "FAIL", "metrics": {
                    "volume_rel": None, "surface_area_rel": None, "bbox_abs_m": None,
                    "cg_dist_m": None, "principal_inertia_rel": None, "principal_axis_deg": None,
                }}
                notes = f"Execution error: {type(ex).__name__}: {ex}"
                failures += 1
            finally:
                try:
                    server.close_document(close_all=True)
                except Exception:
                    pass

            ev = build_evidence_payload(
                repo_root=repo_root,
                fixture_rel=rel,
                source_cad=src_cad,
                target_cad_version=cad_label,
                server_version=mcp_ver,
                crosscad_ir_version=cc_ver,
                verify_mode=args.verify_mode,
                cmp_result=cmp_res,
                warnings=warnings,
                gaps=gaps,
                operator=args.operator,
                notes=notes,
                baseline_sha256=bl_sha,
                output_kind=out_kind,
                open_sheet_metrics=os_metrics,
            )
            stem = label if task["is_handoff"] else pathlib.Path(rel).stem
            ev_name = f"{today}-{stem}-{src_cad}_to_sw.json"
            ev_path = out_dir / ev_name
            ev_path.write_text(json.dumps(ev, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
            ver_errs = cc_evidence.verify_file(ev_path, repo_root=repo_root)
            print(f"  result={ev['result']}  metrics={ev['metrics']}  baseline_sha256={ev['baseline_sha256']}  verify_errors={ver_errs}")
            if ver_errs or ev["result"] != "PASS_CORE_STRICT":
                failures += 1

    print(f"\nDOCS AFTER: {server.list_documents()}")
    cnt, all_errs = cc_evidence.verify_dir(out_dir, repo_root=repo_root)
    print(f"VERIFY DIR: files={cnt} errors={len(all_errs)}")
    for e in all_errs:
        print("  ERR:", e)
    return 1 if (failures or all_errs) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate and verify CrossCAD-IR L3 SW evidence JSONs.")
    ap.add_argument("--repo-root", default=r"D:\CrossCAD-IR\CrossCAD-IR")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--fixtures", default="all")
    ap.add_argument("--handoff-source", default="catia")
    ap.add_argument("--handoff-packages", default=None)
    ap.add_argument("--operator", default="agent:antigravity@sw2024-sp4")
    ap.add_argument("--verify-mode", default="final_reload", choices=["final_reload", "memory", "every_step_reload"])
    return run_live(ap.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
