"""Official live SolidWorks smoke test suite for MCP_Solidworks_Mechdog.

Runs directly against a live SolidWorks instance (SW2024 / SW2025 / SW2026) via the
adapter + execution layer on localhost:5001 to catch real COM/API regressions that
offline mock tests cannot detect.

Usage:
    python scripts/live_smoke_suite.py
    python scripts/live_smoke_suite.py --only T1,T3,T4
    python scripts/live_smoke_suite.py --json-out live_smoke_report.json
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import re
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER_DIR = REPO_ROOT / "adapters" / "claude"
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

import server


def _parse_json_feature(resp_text: str) -> dict:
    m = re.search(r"features=(\[.*?\])(?:\s*\||$)", resp_text, re.S)
    if m:
        arr = ast.literal_eval(m.group(1))
        if arr and isinstance(arr[0], str):
            return json.loads(arr[0])
    return json.loads(resp_text)


def _parse_volume(mp_text: str) -> float:
    m = re.search(r"volume=([0-9eE.+-]+)", mp_text)
    if not m:
        raise AssertionError(f"Could not parse volume from: {mp_text}")
    return float(m.group(1))


def t1_split_body() -> dict:
    """Split a 40x40x20 box in half with Right Plane -> 2 bodies, 12 faces."""
    server.open_new_part(close_previous=True)
    server.create_sketch("Top Plane", on_face=False)
    server.add_sketch_entity("rectangle", x1=-0.02, y1=-0.02, x2=0.02, y2=0.02)
    server.extrude_feature(depth=0.02, feature_type="boss")
    r = server.surface_finish_feature(
        operation="split_body",
        tool_names=json.dumps(["Right Plane"]),
        consume_cut_bodies=False,
    )
    geom = server.analyze_model("geometry")
    assert "bodies=2" in geom, f"Expected bodies=2, got: {geom}"
    return {"result": r[:160], "geometry": geom[:160]}


def t2_convert_to_sheet_metal() -> dict:
    """Convert a 40x40x20 solid box to sheet metal."""
    server.open_new_part(close_previous=True)
    server.create_sketch("Top Plane", on_face=False)
    server.add_sketch_entity("rectangle", x1=-0.02, y1=-0.02, x2=0.02, y2=0.02)
    server.extrude_feature(depth=0.02, feature_type="boss")
    edges = _parse_json_feature(server.analyze_model("edges"))
    bend_edges = [
        idx for idx, e in enumerate(edges.get("edges", []))
        if abs((e.get("mid") or [0, 1, 0])[1]) < 1e-4
    ]
    r = server.sheet_metal_feature(
        feature_type="convert_to_sheet_metal",
        thickness=0.002,
        bend_radius=0.002,
        fixed_face_index=0,
        bend_edge_indices=json.dumps(bend_edges),
    )
    assert "COMPLETED" in r, f"convert_to_sheet_metal failed: {r}"
    return {"bend_edges": bend_edges, "result": r[:160]}


def t3_miter_flange() -> dict:
    """Create a 60x40x2 base flange + perpendicular open L-profile sketch -> miter_flange."""
    server.open_new_part(close_previous=True)
    server.create_sketch("Top Plane", on_face=False)
    server.add_sketch_entity("rectangle", x1=-0.03, y1=-0.02, x2=0.03, y2=0.02)
    server.sheet_metal_feature(feature_type="base_flange", thickness=0.002, bend_radius=0.002)
    vol_before = _parse_volume(server.analyze_model("mass_properties"))

    # Find the +X end thickness face (normal [1,0,0], x=+0.03)
    faces = _parse_json_feature(server.analyze_model("faces"))
    end_face_idx = None
    for idx, f in enumerate(faces.get("faces", [])):
        n = f.get("normal") or [0, 0, 0]
        if f.get("planar") and n[0] > 0.99:
            end_face_idx = idx
            break
    assert end_face_idx is not None, f"Could not find +X thickness face in {faces}"

    # Create a sketch on the +X thickness face; project exact 3D points (0.03, 0.0, 0.02) -> (0.03, 0.015, 0.02)
    # into the returned sketch frame so the open line starts ON the propagation edge vertex.
    sk_resp = server.create_sketch("", on_face=True, face_index=end_face_idx)
    m_rg = re.search(r"result_geometry=(\{.*\})", sk_resp)
    assert m_rg, f"No result_geometry frame in create_sketch: {sk_resp}"
    frame = json.loads(m_rg.group(1))["frame"]
    orig, xd, yd = frame["origin"], frame["xdir"], frame["ydir"]

    def _to_uv(pt: list[float]) -> tuple[float, float]:
        d = [pt[i] - orig[i] for i in range(3)]
        return (sum(d[i] * xd[i] for i in range(3)), sum(d[i] * yd[i] for i in range(3)))

    u0, v0 = _to_uv([0.03, 0.0, 0.02])
    u1, v1 = _to_uv([0.03, 0.015, 0.02])
    server.add_sketch_entity("line", x1=u0, y1=v0, x2=u1, y2=v1)

    # Pick the long top edge along z=+0.02 at y=0.0 (base_flange extrudes y in [-0.002, 0.0])
    edges = _parse_json_feature(server.analyze_model("edges"))
    prop_edges = []
    for idx, e in enumerate(edges.get("edges", [])):
        mid = e.get("mid") or [0, 0, 0]
        sp = e.get("start") or [0, 0, 0]
        ep = e.get("end") or [0, 0, 0]
        length = math.dist(sp, ep)
        if length > 0.05 and abs(mid[1]) < 1e-4 and mid[2] > 0.01:
            prop_edges.append(idx)
            break
    assert prop_edges, f"No long top edge found for miter_flange in {edges}"

    r = server.sheet_metal_feature(
        feature_type="miter_flange",
        edge_indices=json.dumps(prop_edges),
        bend_radius=0.002,
        gap_distance=0.0005,
    )
    assert "COMPLETED" in r, f"miter_flange failed: {r}"
    vol_after = _parse_volume(server.analyze_model("mass_properties"))
    assert vol_after > vol_before, f"Expected volume increase: before={vol_before} after={vol_after}"
    return {"vol_before": vol_before, "vol_after": vol_after, "result": r[:160]}


def t4_closed_corner() -> dict:
    """Create a 60x40x2 base flange + 2 adjacent 90-deg edge flanges -> closed_corner."""
    server.open_new_part(close_previous=True)
    server.create_sketch("Top Plane", on_face=False)
    server.add_sketch_entity("rectangle", x1=-0.03, y1=-0.02, x2=0.03, y2=0.02)
    server.sheet_metal_feature(feature_type="base_flange", thickness=0.002, bend_radius=0.002)

    edges = _parse_json_feature(server.analyze_model("edges"))
    # Select two adjacent top edges meeting at (+0.03, 0.0, +0.02)
    e_plus_x = None
    e_plus_z = None
    for idx, e in enumerate(edges.get("edges", [])):
        mid = e.get("mid") or [0, 0, 0]
        if abs(mid[1]) < 1e-4:
            if abs(mid[0] - 0.03) < 1e-4:
                e_plus_x = idx
            elif abs(mid[2] - 0.02) < 1e-4:
                e_plus_z = idx
    assert e_plus_x is not None and e_plus_z is not None, f"Adjacent top edges not found: {edges}"

    server.sheet_metal_feature(
        feature_type="edge_flange",
        edge_indices=json.dumps([e_plus_x, e_plus_z]),
        flange_length=0.020,
        angle=90.0,
        bend_radius=0.002,
    )
    vol_before = _parse_volume(server.analyze_model("mass_properties"))

    # Find BOTH planar thickness end faces meeting at the open corner (+0.03, +0.011, +0.02)
    faces = _parse_json_feature(server.analyze_model("faces"))
    face_ext = None
    face_match = None
    for idx, f in enumerate(faces.get("faces", [])):
        if not f.get("planar"):
            continue
        area = f.get("area") or 1.0
        pt = f.get("point") or [0, 0, 0]
        n = f.get("normal") or [0, 0, 0]
        if area < 1e-4 and pt[1] > 0.004 and pt[0] > 0.02 and pt[2] > 0.01:
            if n[2] > 0.9:
                face_ext = idx
            elif n[0] > 0.9:
                face_match = idx
    assert face_ext is not None and face_match is not None, f"Could not find corner face pair in {faces}"

    r = server.sheet_metal_feature(
        feature_type="closed_corner",
        face_indices=json.dumps([face_ext, face_match]),
        corner_type="butt",
        gap_distance=0.0005,
    )
    assert "COMPLETED" in r, f"closed_corner failed: {r}"
    vol_after = _parse_volume(server.analyze_model("mass_properties"))
    return {"faces": [face_ext, face_match], "vol_before": vol_before, "vol_after": vol_after, "result": r[:160]}


def t5_arc_mid_and_hint() -> dict:
    """Verify curved arc selected_edges[].mid == analyze_model(edges).mid and dynamic failure hint."""
    server.open_new_part(close_previous=True)
    server.create_sketch("Top Plane", on_face=False)
    server.add_sketch_entity("line", x1=-0.01, y1=0.0, x2=0.01, y2=0.0)
    server.add_sketch_entity("arc_3point", x1=0.01, y1=0.0, x2=-0.01, y2=0.0, xm=0.0, ym=0.01)
    server.extrude_feature(depth=0.005, feature_type="boss")

    edges = _parse_json_feature(server.analyze_model("edges"))
    arc_idx, arc_mid = next(
        (i, e["mid"]) for i, e in enumerate(edges.get("edges", []))
        if e.get("kind") in ("circle", "arc")
    )
    err_msg = ""
    try:
        server.add_edge_feature("fillet", 0.05, edge_indices=json.dumps([arc_idx]), propagate_tangent=False)
    except Exception as exc:
        err_msg = str(exc)
    assert "propagate_tangent is already false" in err_msg, err_msg
    assert "try propagate_tangent=false" not in err_msg, err_msg
    assert "min_adjacent_face_width_est=" in err_msg, err_msg
    m = re.search(r'"mid":\[([^\]]+)\]', err_msg)
    assert m, err_msg
    diag_mid = [float(x) for x in m.group(1).split(",")]
    dist = math.dist(arc_mid, diag_mid)
    assert dist < 1e-5, f"arc mid mismatch: {arc_mid} vs {diag_mid}"
    return {"arc_idx": arc_idx, "dist_m": dist}


def t6_rectangle_cx_cy_revolve() -> dict:
    """Verify IR rectangle(cx,cy) + revolve(axis_ref='Y') produces exact theoretical torus-ring volume."""
    graph = {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [
            {
                "id": "n1",
                "type": "sketch",
                "ref": {"datum": "front"},
                "profile": [{"kind": "rectangle", "width": 0.01, "height": 0.01, "cx": 0.015, "cy": 0.005}],
            },
            {"id": "n2", "type": "revolve", "sketch": "n1", "axis_ref": "Y", "angle": 2.0 * math.pi},
        ],
    }
    r = server.submit_feature_graph(json.dumps(graph), fresh_document=True, close_previous=True, discard_on_failure=True)
    assert "COMPLETED" in r, r
    vol = _parse_volume(server.analyze_model("mass_properties"))
    expected = 2.0 * math.pi * 0.015 * 0.01 * 0.01
    err_pct = abs(vol - expected) / expected * 100.0
    assert err_pct < 0.05, f"vol={vol} expected={expected}"
    return {"volume": vol, "expected": expected, "err_pct": round(err_pct, 5)}


def t7_front_offset_auto_compensation() -> dict:
    """Verify front offset snapping to -Z face (xdir=[-1,0,0]) auto-compensates 2D coords."""
    graph = {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [
            {
                "id": "n1",
                "type": "sketch",
                "ref": {"datum": "right"},
                "profile": [{"kind": "rectangle", "width": 0.020, "height": 0.020, "cx": -0.010, "cy": 0.010}],
            },
            {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "depth": 0.015},
            {
                "id": "n3",
                "type": "sketch",
                "ref": {"datum": "front", "offset": -0.000005},
                "profile": [{"kind": "rectangle", "width": 0.006, "height": 0.006, "cx": 0.0075, "cy": 0.010}],
            },
            {"id": "n4", "type": "extrude", "sketch": "n3", "operation": "cut", "end": "mid_plane", "depth": 0.014},
        ],
    }
    r = server.submit_feature_graph(json.dumps(graph), fresh_document=True, close_previous=True, discard_on_failure=True)
    assert "COMPLETED" in r and "SKETCH_AXIS_FLIPPED_COMPENSATED" in r, r
    vol = _parse_volume(server.analyze_model("mass_properties"))
    expected = 5.748e-6
    err_pct = abs(vol - expected) / expected * 100.0
    assert err_pct < 0.05, f"vol={vol} expected={expected}"
    return {"volume": vol, "expected": expected, "err_pct": round(err_pct, 5)}


def t8_chunked_analyze_and_discard() -> dict:
    """Verify analyze_model(faces, offset/limit) pagination and discard_on_failure cleanup."""
    faces_page = _parse_json_feature(server.analyze_model("faces", offset=0, limit=2))
    assert faces_page.get("has_more") is True and len(faces_page.get("faces", [])) == 2, faces_page

    bad_graph = {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [
            {"id": "n1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.01},
            {"id": "n2", "type": "fillet", "radius": 0.001, "edges": [{"near": [9.9, 9.9, 9.9]}]},
        ],
    }
    err = ""
    try:
        server.submit_feature_graph(json.dumps(bad_graph), fresh_document=True, close_previous=True, discard_on_failure=True)
    except Exception as exc:
        err = str(exc)
    assert "discarded_failed_document=" in err, f"Expected discard_on_failure cleanup: {err}"
    return {"total_faces": faces_page.get("total_face_count"), "discarded": True}


def t9_assembly_gram_schmidt_and_pattern() -> dict:
    """Verify 4-decimal rotation Gram-Schmidt normalization + linear component pattern."""
    with tempfile.TemporaryDirectory(prefix="mechdog_smoke_", ignore_cleanup_errors=True) as tmp:
        part_path = str(Path(tmp) / "smoke_block.SLDPRT")
        server.open_new_part(close_previous=True)
        server.create_sketch("Top Plane", on_face=False)
        server.add_sketch_entity("rectangle", x1=-0.005, y1=-0.005, x2=0.005, y2=0.005)
        server.extrude_feature(depth=0.010, feature_type="boss")
        server.save_document(part_path)

        open_asm = server.open_new_assembly(close_previous=True)
        m_doc = re.search(r"document=([^|\s]+)", open_asm)
        asm_doc = m_doc.group(1) if m_doc else ""
        # 4-decimal rounded rotation matrix (same class as SW2026 gripper feedback)
        transform_4dec = [
            0.0, -0.9327, -0.3607,
            -1.0, 0.0, 0.0,
            0.0, 0.3607, -0.9327,
            0.02, 0.0, 0.0, 1.0,
        ]
        ins = server.insert_component(part_path, transform_json=json.dumps(transform_4dec), fixed=True)
        assert "COMPLETED" in ins, ins
        # v0.5.10: Assert active document remains the assembly after insert_component (guards SW2026 AddComponents3 doc drift).
        vs = server.verify_state()
        assert asm_doc and f"document={asm_doc}" in vs, (
            f"Active document drifted away from assembly '{asm_doc}' after insert_component: {vs}"
        )
        comps = _parse_json_feature(server.analyze_assembly("components"))
        comp_name = comps["components"][0]["name"]
        pat = server.create_component_pattern(
            pattern_type="linear",
            component_names=json.dumps([comp_name]),
            direction="x",
            count=2,
            spacing=0.025,
        )
        assert "COMPLETED" in pat, pat
        comps_after = _parse_json_feature(server.analyze_assembly("components"))
        count_after = len(comps_after.get("components", []))
        assert count_after == 2, comps_after
        # Close assembly and part cleanly before temp dir cleanup
        try:
            server.close_document(save=False)
            server.close_document(document="smoke_block.SLDPRT", save=False)
        except Exception:
            pass
        return {"component_count_after_pattern": count_after}


def t10_ir_face_loop_outer_fillet() -> dict:
    """Verify v0.6.0 IR fillet.edge_conditions with face anchor + loop='outer' leaves inner hole untouched."""
    graph = {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [
            {"id": "n1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.04},
            {
                "id": "n2",
                "type": "hole",
                "ref": {"node_face": {"node": "n1", "selector": "top"}, "position": "center"},
                "diameter": 0.02,
                "depth": "through_all",
            },
            {
                "id": "n3",
                "type": "fillet",
                "radius": 0.003,
                "propagate_tangent": False,
                "edge_conditions": {"face": {"near": [0.0, 0.04, 0.0]}, "loop": "outer"},
            },
        ],
    }
    r = server.submit_feature_graph(json.dumps(graph), fresh_document=True, close_previous=True, discard_on_failure=True)
    assert "COMPLETED" in r, r
    edges_data = _parse_json_feature(server.analyze_model("edges"))
    edges = edges_data.get("edges", [])
    circles = [e for e in edges if e.get("kind") == "circle"]
    assert len(circles) == 2, f"Expected 2 intact hole circles, got {len(circles)}"
    return {"edge_count": len(edges), "intact_hole_circles": len(circles)}


def t11_edges_length_zero_com() -> dict:
    """Verify v0.5.13/v0.6.0 analyze_model(edges) reports positive length on all lines and circles."""
    edges_data = _parse_json_feature(server.analyze_model("edges"))
    edges = edges_data.get("edges", [])
    lines = [e for e in edges if e.get("kind") == "line"]
    lines_with_len = [e for e in lines if isinstance(e.get("length"), (int, float)) and e["length"] > 0]
    circles = [e for e in edges if e.get("kind") == "circle"]
    circles_with_len = [e for e in circles if isinstance(e.get("length"), (int, float)) and e["length"] > 0]
    assert len(lines) > 0 and len(lines) == len(lines_with_len), f"Missing line lengths: {len(lines_with_len)}/{len(lines)}"
    assert len(circles) > 0 and len(circles) == len(circles_with_len), f"Missing circle lengths: {len(circles_with_len)}/{len(circles)}"
    return {"lines_with_len": len(lines_with_len), "circles_with_len": len(circles_with_len)}


def t12_feature_map_pagination() -> dict:
    """Verify v0.6.0 analyze_model(feature_map, offset/limit) pagination and clean document close."""
    fm1 = _parse_json_feature(server.analyze_model("feature_map", offset=0, limit=2))
    assert fm1.get("feature_count") == 2 and fm1.get("has_more") is True, fm1
    total = fm1.get("total_features", 0)
    assert total >= 3, fm1
    fm2 = _parse_json_feature(server.analyze_model("feature_map", offset=2, limit=2))
    assert fm2.get("feature_count", 0) >= 1 and fm2.get("offset") == 2, fm2
    # v0.8.9 / v0.9.0: Also read the solid-creating slice (offset=4) and verify created_faces has point/planar/area.
    fm3 = _parse_json_feature(server.analyze_model("feature_map", offset=4, limit=5))
    all_entries = (fm1.get("map") or []) + (fm2.get("map") or []) + (fm3.get("map") or [])
    cf_checked = 0
    for ent in all_entries:
        for cf in (ent.get("created_faces") or []):
            assert "point" in cf and "planar" in cf and "area" in cf, f"Missing created_faces key: {cf}"
            cf_checked += 1
    assert cf_checked >= 1, f"Expected at least 1 created_faces entry in offset=0..8, got 0"
    try:
        server.close_document(save=False)
    except Exception:
        pass
    return {"total_features": total, "page1_count": fm1.get("feature_count"), "page2_count": fm2.get("feature_count"), "created_faces_checked": cf_checked}


TESTS = [
    ("T1", "split_body", t1_split_body),
    ("T2", "convert_to_sheet_metal", t2_convert_to_sheet_metal),
    ("T3", "miter_flange", t3_miter_flange),
    ("T4", "closed_corner", t4_closed_corner),
    ("T5", "arc_mid_and_hint", t5_arc_mid_and_hint),
    ("T6", "rectangle_cx_cy_revolve", t6_rectangle_cx_cy_revolve),
    ("T7", "front_offset_auto_compensation", t7_front_offset_auto_compensation),
    ("T8", "chunked_analyze_and_discard", t8_chunked_analyze_and_discard),
    ("T9", "assembly_gram_schmidt_and_pattern", t9_assembly_gram_schmidt_and_pattern),
    ("T10", "ir_face_loop_outer_fillet", t10_ir_face_loop_outer_fillet),
    ("T11", "edges_length_zero_com", t11_edges_length_zero_com),
    ("T12", "feature_map_pagination", t12_feature_map_pagination),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Live SolidWorks smoke test suite for MCP_Solidworks_Mechdog.")
    parser.add_argument("--only", default="", help="Comma-separated test IDs to run (e.g. T1,T3,T4).")
    parser.add_argument("--json-out", default="", help="Optional path to write JSON summary report.")
    args = parser.parse_args()

    selected = {s.strip().upper() for s in args.only.split(",") if s.strip()} if args.only else None

    ready = server.ensure_ready()
    print("ensure_ready:", ready)
    if "READY" not in ready or "com_attached=True" not in ready:
        print("ERROR: SolidWorks is not attached/ready.", file=sys.stderr)
        return 2

    report: dict[str, dict] = {}
    passed = 0
    failed = 0
    for tid, name, fn in TESTS:
        if selected and tid not in selected:
            continue
        t0 = time.monotonic()
        print(f"\n=== {tid}: {name} ===")
        try:
            detail = fn()
            elapsed = round(time.monotonic() - t0, 2)
            print(f"[PASS] {tid} ({elapsed}s): {detail}")
            report[f"{tid}_{name}"] = {"status": "PASS", "elapsed_s": elapsed, "detail": detail}
            passed += 1
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 2)
            print(f"[FAIL] {tid} ({elapsed}s): {exc}")
            report[f"{tid}_{name}"] = {"status": "FAIL", "elapsed_s": elapsed, "error": str(exc)}
            failed += 1

    print(f"\nLIVE_SMOKE_SUMMARY: passed={passed} failed={failed} total={passed + failed}")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Wrote {args.json_out}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
