"""Live SolidWorks 2024 SP4 empirical calibration probes for CrossCAD-IR P2-B (Profile 1.3 RFC)."""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
import tempfile

_REPO = pathlib.Path(__file__).resolve().parents[1]
for p in (_REPO / "adapters/claude", _REPO / "compiler/solidworks", _REPO / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import evaluate_crosscad_rebuild as ecr
from ir_execution_port import AdapterExecutionPort
from pycompiler import compile_and_run

DEFAULT_OUT_JSON = pathlib.Path(tempfile.gettempdir()) / "p2b_sw_calibration_results.json"


def _measure(port: AdapterExecutionPort, tmp_dir: pathlib.Path, tag: str, *, is_surface: bool = False) -> dict:
    ext = ".SLDPRT"
    fp = tmp_dir / f"{tag}{ext}"
    sv = port.execute("save_document", {"file_path": str(fp)}, port.get_state())
    if sv.get("status") != "COMPLETED":
        raise RuntimeError(f"save_document failed for {tag}: {sv}")
    ecr._close_all_clean_docs(port)
    op = port.execute("open_document", {"file_path": str(fp)}, port.get_state())
    if op.get("status") != "COMPLETED":
        raise RuntimeError(f"open_document failed for {tag}: {op}")

    gr = port.execute(
        "analyze_model",
        {"analysis_type": "geometry", "bbox_mode": "tight", "precision": 9},
        port.get_state(),
    )
    geom = ecr.parse_mass_properties_features((gr.get("cadState") or {}).get("features") or []) if gr.get("status") == "COMPLETED" else {}
    out: dict = {"geom": geom}
    if not is_surface:
        mr = port.execute(
            "analyze_model",
            {"analysis_type": "mass_properties", "density": 1000.0, "inertia_convention": "physics_iso"},
            port.get_state(),
        )
        if mr.get("status") == "COMPLETED":
            mass = ecr.parse_mass_properties_features((mr.get("cadState") or {}).get("features") or [])
            m_vals = ecr._extract_mass_values(mass)
            out["volume_m3"] = m_vals["volume_m3"]
            out["surface_area_m2"] = m_vals["surface_area_m2"]
            out["cg_m"] = m_vals["cg_m"]
    else:
        # Read face areas directly
        fr = port.execute("analyze_model", {"analysis_type": "faces"}, port.get_state())
        if fr.get("status") == "COMPLETED":
            fobj = ecr.parse_mass_properties_features((fr.get("cadState") or {}).get("features") or [])
            faces = fobj.get("faces") or []
            out["face_count"] = len(faces)
            out["total_face_area_m2"] = sum(float(f.get("area") or 0.0) for f in faces)
    try:
        bmin, bmax = ecr._extract_bbox(geom)
        out["bbox_min"] = bmin
        out["bbox_max"] = bmax
    except Exception:
        pass
    ecr._close_all_clean_docs(port)
    return out


def _run_graph(port: AdapterExecutionPort, graph: dict, tmp_dir: pathlib.Path, tag: str, *, is_surface: bool = False) -> dict:
    ecr._close_all_clean_docs(port)
    port.execute("open_new_part", {"close_previous": True}, port.get_state())
    res = compile_and_run(port, graph)
    row = {
        "tag": tag,
        "status": res.status,
        "nodes": f"{res.nodes_completed}/{res.nodes_total}",
        "error": res.error,
        "warnings": res.warnings,
    }
    if res.status == "COMPLETED":
        row["measured"] = _measure(port, tmp_dir, tag, is_surface=is_surface)
    else:
        ecr._close_all_clean_docs(port)
    return row


def probe_draft(port: AdapterExecutionPort, tmp_dir: pathlib.Path) -> dict:
    print("=== PROBE A: draft truth table (3 datums x 2 reverse) ===", flush=True)
    ang = 5.0
    h = 0.03
    w = 0.04
    tan_a = math.tan(math.radians(ang))
    w_in = w - 2.0 * h * tan_a
    w_out = w + 2.0 * h * tan_a
    v_box = w * w * h
    v_in = (h / 3.0) * (w * w + w_in * w_in + w * w_in)
    v_out = (h / 3.0) * (w * w + w_out * w_out + w * w_out)
    print(f"  analytic: V_box={v_box:.8e}, V_in={v_in:.8e}, V_out={v_out:.8e}", flush=True)

    configs = {
        "front": {
            "normal": [0.0, 0.0, 1.0],
            "side_anchors": [
                {"kind": "plane", "near": [0.02, 0.0, 0.015], "dir": [1.0, 0.0, 0.0]},
                {"kind": "plane", "near": [-0.02, 0.0, 0.015], "dir": [-1.0, 0.0, 0.0]},
                {"kind": "plane", "near": [0.0, 0.02, 0.015], "dir": [0.0, 1.0, 0.0]},
                {"kind": "plane", "near": [0.0, -0.02, 0.015], "dir": [0.0, -1.0, 0.0]},
            ],
        },
        "top": {
            "normal": [0.0, 1.0, 0.0],
            "side_anchors": [
                {"kind": "plane", "near": [0.02, 0.015, 0.0], "dir": [1.0, 0.0, 0.0]},
                {"kind": "plane", "near": [-0.02, 0.015, 0.0], "dir": [-1.0, 0.0, 0.0]},
                {"kind": "plane", "near": [0.0, 0.015, 0.02], "dir": [0.0, 0.0, 1.0]},
                {"kind": "plane", "near": [0.0, 0.015, -0.02], "dir": [0.0, 0.0, -1.0]},
            ],
        },
        "right": {
            "normal": [1.0, 0.0, 0.0],
            "side_anchors": [
                {"kind": "plane", "near": [0.015, 0.02, 0.0], "dir": [0.0, 1.0, 0.0]},
                {"kind": "plane", "near": [0.015, -0.02, 0.0], "dir": [0.0, -1.0, 0.0]},
                {"kind": "plane", "near": [0.015, 0.0, 0.02], "dir": [0.0, 0.0, 1.0]},
                {"kind": "plane", "near": [0.015, 0.0, -0.02], "dir": [0.0, 0.0, -1.0]},
            ],
        },
    }
    runs = []
    for datum, cfg in configs.items():
        for rev in (False, True):
            g = {
                "units": "meters",
                "nodes": [
                    {"id": "sk1", "type": "sketch", "ref": {"datum": datum}, "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": w, "height": w}]},
                    {"id": "pad1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "blind", "depth": h, "reversed": False},
                    {"id": "d1", "type": "draft", "plane": datum, "faces": cfg["side_anchors"], "angle_deg": ang, "reverse": rev},
                ],
            }
            tag = f"draft_{datum}_rev{rev}"
            r = _run_graph(port, g, tmp_dir, tag)
            if r["status"] == "COMPLETED":
                mv = r["measured"]["volume_m3"]
                err_in = abs(mv - v_in) / v_in
                err_out = abs(mv - v_out) / v_out
                taper = "inward_shrink_away_from_neutral" if err_in < 1e-4 else ("outward_flare_away_from_neutral" if err_out < 1e-4 else "other")
                r["taper"] = taper
                r["err_in"] = err_in
                r["err_out"] = err_out
                print(f"  {tag}: V={mv:.8e} taper={taper} err_in={err_in:.2e} err_out={err_out:.2e} cg={r['measured']['cg_m']}", flush=True)
            else:
                print(f"  {tag}: FAILED err={r['error']}", flush=True)
            runs.append(r)
    return {"analytic": {"v_box": v_box, "v_in": v_in, "v_out": v_out, "angle_deg": ang}, "runs": runs}


def probe_rib(port: AdapterExecutionPort, tmp_dir: pathlib.Path) -> dict:
    print("=== PROBE B: rib direction & thickness_side truth table ===", flush=True)
    runs = []

    # B1: Open-top U-cup, normal_to_sketch rib: thickness_side (both vs side1 vs side2)
    for label, two_sided, rev_t in (
        ("b1_both", True, False),
        ("b1_side1_revF", False, False),
        ("b1_side2_revT", False, True),
    ):
        g = {
            "units": "meters",
            "nodes": [
                {"id": "sk_box", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.06, "height": 0.04}]},
                {"id": "pad1", "type": "extrude", "sketch": "sk_box", "operation": "boss", "end": "blind", "depth": 0.025},
                {"id": "sh1", "type": "shell", "thickness": 0.003, "faces": [{"kind": "plane", "near": [0.0, 0.0, 0.025], "dir": [0.0, 0.0, 1.0]}]},
                {"id": "sk_rib", "type": "sketch", "ref": {"datum": "front", "offset": 0.018}, "profile": [{"kind": "line", "x1": -0.027, "y1": 0.0, "x2": 0.027, "y2": 0.0}]},
                {"id": "r1", "type": "rib", "sketch": "sk_rib", "thickness": 0.004, "two_sided": two_sided, "reverse_thickness_dir": rev_t, "is_norm_to_sketch": True},
            ],
        }
        r = _run_graph(port, g, tmp_dir, f"rib_{label}")
        if r["status"] == "COMPLETED":
            print(f"  rib_{label}: V={r['measured']['volume_m3']:.8e} cg={r['measured']['cg_m']}", flush=True)
        else:
            print(f"  rib_{label}: FAILED err={r['error']}", flush=True)
        runs.append(r)

    # B2: Closed asymmetric cavity for normal_to_sketch reverse_material_dir (z floor=0.005, ceiling=0.025, rib at z=0.012)
    # Build floor + 4 walls + ceiling bridge via extrude+pocket+roof
    for label, rev_m in (("b2_mat_revF", False), ("b2_mat_revT", True)):
        g = {
            "units": "meters",
            "nodes": [
                {"id": "sk_base", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.06, "height": 0.04}]},
                {"id": "pad_base", "type": "extrude", "sketch": "sk_base", "operation": "boss", "end": "blind", "depth": 0.005},
                {"id": "sk_walls", "type": "sketch", "ref": {"datum": "front", "offset": 0.005}, "profile": [
                    {"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.06, "height": 0.04},
                    {"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.05, "height": 0.03},
                ]},
                {"id": "pad_walls", "type": "extrude", "sketch": "sk_walls", "operation": "boss", "end": "blind", "depth": 0.020},
                {"id": "sk_roof", "type": "sketch", "ref": {"datum": "front", "offset": 0.025}, "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.06, "height": 0.04}]},
                {"id": "pad_roof", "type": "extrude", "sketch": "sk_roof", "operation": "boss", "end": "blind", "depth": 0.005},
                {"id": "sk_rib", "type": "sketch", "ref": {"datum": "front", "offset": 0.012}, "profile": [{"kind": "line", "x1": -0.025, "y1": 0.0, "x2": 0.025, "y2": 0.0}]},
                {"id": "r1", "type": "rib", "sketch": "sk_rib", "thickness": 0.004, "two_sided": True, "reverse_material_dir": rev_m, "is_norm_to_sketch": True},
            ],
        }
        r = _run_graph(port, g, tmp_dir, f"rib_{label}")
        if r["status"] == "COMPLETED":
            print(f"  rib_{label}: V={r['measured']['volume_m3']:.8e} cg={r['measured']['cg_m']}", flush=True)
        else:
            print(f"  rib_{label}: FAILED err={r['error']}", flush=True)
        runs.append(r)

    # B3: L-bracket parallel_to_sketch diagonal rib
    # Base on Front: x in [-0.02, 0.02], y in [-0.02, 0.02], z in [0, 0.006]
    # Vertical wall on Front offset 0.006: x in [-0.02, -0.014], y in [-0.02, 0.02], z in [0.006, 0.036]
    # Diagonal line on Top (y=0, sketch x=+X, y=-Z in SW Top? Wait use explicit sketch_frame!)
    g_l_base = {
        "units": "meters",
        "nodes": [
            {"id": "sk_b", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.04, "height": 0.04}]},
            {"id": "pad_b", "type": "extrude", "sketch": "sk_b", "operation": "boss", "end": "blind", "depth": 0.006},
            {"id": "sk_w", "type": "sketch", "ref": {"datum": "front", "offset": 0.006}, "profile": [{"kind": "rectangle", "cx": -0.017, "cy": 0.0, "width": 0.006, "height": 0.04}]},
            {"id": "pad_w", "type": "extrude", "sketch": "sk_w", "operation": "boss", "end": "blind", "depth": 0.030},
        ],
    }
    r_l0 = _run_graph(port, g_l_base, tmp_dir, "rib_b3_lbracket_base")
    if r_l0["status"] == "COMPLETED":
        print(f"  rib_b3_lbracket_base: V={r_l0['measured']['volume_m3']:.8e}", flush=True)
    runs.append(r_l0)

    g_l_rib = {
        "units": "meters",
        "nodes": list(g_l_base["nodes"]) + [
            {"id": "sk_rib", "type": "sketch", "ref": {"datum": "top"}, "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}, "profile": [{"kind": "line", "x1": -0.014, "y1": -0.030, "x2": 0.014, "y2": -0.006}]},
            {"id": "r1", "type": "rib", "sketch": "sk_rib", "thickness": 0.004, "two_sided": True, "is_norm_to_sketch": False},
        ],
    }
    r_l1 = _run_graph(port, g_l_rib, tmp_dir, "rib_b3_parallel_diag")
    if r_l1["status"] == "COMPLETED":
        dv = r_l1["measured"]["volume_m3"] - r_l0["measured"]["volume_m3"]
        v_tri = 0.5 * 0.028 * 0.024 * 0.004
        r_l1["delta_v"] = dv
        r_l1["analytic_tri_v"] = v_tri
        print(f"  rib_b3_parallel_diag: V={r_l1['measured']['volume_m3']:.8e} dV={dv:.8e} analytic_tri={v_tri:.8e} err={abs(dv-v_tri)/v_tri:.2e}", flush=True)
    else:
        print(f"  rib_b3_parallel_diag: FAILED err={r_l1['error']}", flush=True)
    runs.append(r_l1)

    return {"runs": runs}


def probe_c1_features(port: AdapterExecutionPort, tmp_dir: pathlib.Path) -> dict:
    print("=== PROBE C: C1 sheet-metal & surface baselines ===", flush=True)
    out = {}

    # C1-1: sheet_metal base flange + edge_flange
    g_ef = {
        "units": "meters",
        "nodes": [
            {"id": "sk_sm", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.08, "height": 0.05}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "sk_sm", "thickness": 0.002, "bend_radius": 0.002},
            {"id": "ef1", "type": "edge_flange", "edge": {"near": [0.04, 0.0, 0.0], "kind": "line"}, "angle": math.pi / 2.0, "length": 0.025, "bend_radius": 0.002},
        ],
    }
    r_ef = _run_graph(port, g_ef, tmp_dir, "c1_edge_flange")
    print(f"  c1_edge_flange: status={r_ef['status']} err={r_ef['error']} m={r_ef.get('measured', {}).get('volume_m3')}", flush=True)
    out["edge_flange"] = r_ef

    # C1-2: sheet_metal base flange + sketched_bend
    g_sb = {
        "units": "meters",
        "nodes": [
            {"id": "sk_sm", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.08, "height": 0.04}]},
            {"id": "sm1", "type": "sheet_metal", "sketch": "sk_sm", "thickness": 0.002, "bend_radius": 0.002},
            {"id": "sk_bl", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "line", "x1": 0.0, "y1": -0.02, "x2": 0.0, "y2": 0.02}]},
            {"id": "sb1", "type": "sketched_bend", "sketch": "sk_bl", "angle": math.pi / 2.0, "bend_radius": 0.002, "fixed": {"near": [-0.02, 0.0, 0.0]}},
        ],
    }
    r_sb = _run_graph(port, g_sb, tmp_dir, "c1_sketched_bend")
    print(f"  c1_sketched_bend: status={r_sb['status']} err={r_sb['error']} m={r_sb.get('measured', {}).get('volume_m3')}", flush=True)
    out["sketched_bend"] = r_sb

    # C1-3: surface_extrude + surface_offset + trim_surface (keep vs remove)
    for mode in ("keep", "remove"):
        g_sf = {
            "units": "meters",
            "nodes": [
                {"id": "sk_ln", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "line", "x1": -0.03, "y1": 0.0, "x2": 0.03, "y2": 0.0}]},
                {"id": "se1", "type": "surface_extrude", "sketch": "sk_ln", "depth": 0.04, "end": "blind"},
                {"id": "so1", "type": "surface_offset", "surface": "se1", "distance": 0.005},
                {"id": "sk_tr", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "line", "x1": 0.01, "y1": -0.01, "x2": 0.01, "y2": 0.05}]},
                {"id": "tr_tool", "type": "surface_extrude", "sketch": "sk_tr", "depth": 0.04, "end": "mid_plane"},
                {"id": "trim1", "type": "trim_surface", "surface": "so1", "trim_tool": "tr_tool", "mode": mode, "pick_points": [[-0.01, 0.005, 0.02]]},
            ],
        }
        r_sf = _run_graph(port, g_sf, tmp_dir, f"c1_surface_offset_trim_{mode}", is_surface=True)
        print(f"  c1_surface_offset_trim_{mode}: status={r_sf['status']} err={r_sf['error']} area={r_sf.get('measured', {}).get('total_face_area_m2')}", flush=True)
        out[f"surface_offset_trim_{mode}"] = r_sf

    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Live SolidWorks empirical calibration probes for CrossCAD-IR P2-B (Profile 1.3 RFC).")
    parser.add_argument("--out-json", type=pathlib.Path, default=DEFAULT_OUT_JSON, help="Output JSON path.")
    args = parser.parse_args()

    out_json: pathlib.Path = args.out_json
    out_json.parent.mkdir(parents=True, exist_ok=True)
    port = AdapterExecutionPort()
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = pathlib.Path(td)
        res = {
            "environment": {"sw_version": "32.4.0", "mcp_version": "0.33.1", "crosscad_ir": "1.2.1"},
            "probe_a_draft": probe_draft(port, tmp_dir),
            "probe_b_rib": probe_rib(port, tmp_dir),
            "probe_c_c1": probe_c1_features(port, tmp_dir),
        }
        ecr._close_all_clean_docs(port)
    out_json.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"SAVED -> {out_json}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
