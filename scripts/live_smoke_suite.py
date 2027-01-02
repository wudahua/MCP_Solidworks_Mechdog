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
    text = resp_text.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            if obj.get("status") == "COMPLETED" and "data" in obj:
                data = obj.get("data")
                if isinstance(data, dict):
                    return data
                if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
                    return data[0]
            return obj
    m = re.search(r"features=(\[.*?\])(?:\s*\||$)", resp_text, re.S)
    if m:
        arr = ast.literal_eval(m.group(1))
        if arr and isinstance(arr[0], str):
            return json.loads(arr[0])
    return json.loads(resp_text)


def _parse_volume(mp_text: str) -> float:
    text = mp_text.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            val = data.get("volume")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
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
    geom_raw = server.analyze_model("geometry")
    geom = _parse_json_feature(geom_raw)
    assert int(geom.get("bodies", 0)) == 2 or "bodies=2" in geom_raw, f"Expected bodies=2, got: {geom_raw}"
    return {"result": r[:160], "geometry": geom_raw[:160]}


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


def t13_target_bodies_multibody_cut() -> dict:
    """Verify v0.20.2 extrude_feature(cut, target_bodies=[body0_name]) cuts ONLY the targeted body."""
    graph_base = {
        "ir_version": "0.1",
        "units": "meters",
        "kind": "part",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "cx": -0.02, "cy": 0.0, "width": 0.02, "height": 0.02}]},
            {"id": "b1", "type": "extrude", "sketch": "s1", "operation": "boss", "end": "blind", "depth": 0.02},
            {"id": "s2", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "cx": 0.02, "cy": 0.0, "width": 0.02, "height": 0.02}]},
            {"id": "b2", "type": "extrude", "sketch": "s2", "operation": "boss", "end": "blind", "depth": 0.02, "merge_result": False},
        ],
    }
    r0 = server.submit_feature_graph(json.dumps(graph_base), fresh_document=True, close_previous=True, discard_on_failure=True)
    assert "COMPLETED" in r0, r0
    bodies_pre = _parse_json_feature(server.analyze_model("bodies")).get("bodies", [])
    assert len(bodies_pre) == 2, f"Expected 2 bodies before cut, got {len(bodies_pre)}"
    target_name = bodies_pre[0]["name"]

    # Cut rectangle spans across BOTH cubes (x in [-0.03, +0.03], y in [-0.004, +0.004], depth=0.01)
    # but target_bodies=[target_name] restricts Feature Scope to body 0 ONLY.
    graph_cut = {
        "ir_version": "0.1",
        "units": "meters",
        "kind": "part",
        "nodes": [
            {"id": "s3", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.06, "height": 0.008}]},
            {"id": "c1", "type": "extrude", "sketch": "s3", "operation": "cut", "end": "blind", "depth": 0.01, "target_bodies": [target_name]},
        ],
    }
    r1 = server.submit_feature_graph(json.dumps(graph_cut), fresh_document=False, close_previous=False, discard_on_failure=False)
    assert "COMPLETED" in r1, r1
    bodies_post = _parse_json_feature(server.analyze_model("bodies")).get("bodies", [])
    assert len(bodies_post) == 2, f"Expected 2 bodies after scoped cut, got {len(bodies_post)}"
    vols = sorted(float(b.get("volume") or 0.0) for b in bodies_post)
    # Untouched cube: 0.02^3 = 8.0e-6; scoped-cut cube: 8.0e-6 - (0.02*0.008*0.01) = 6.4e-6
    assert abs(vols[1] - 8.0e-6) < 2e-7, f"Expected untouched body ~8.0e-6, got {vols}"
    assert abs(vols[0] - 6.4e-6) < 2e-7, f"Expected cut body ~6.4e-6, got {vols}"
    try:
        server.close_document(save=False)
    except Exception:
        pass
    return {"target_body": target_name, "body_volumes": [round(v, 9) for v in vols]}


def t14_kernel_coincidence_congruence() -> dict:
    """Verify v0.21.0 compare_parts(congruence_check='coincidence_transform') across extrude vs revolve."""
    g_a = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
             "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}]},
            {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "end": "blind", "depth": 0.03},
        ],
    }
    server.submit_feature_graph(json.dumps(g_a), fresh_document=True, close_previous=True, discard_on_failure=True)
    title_a = server._call_raw("list_documents", {})["cadState"]["activeDocument"]

    g_b = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {
                "id": "s1", "type": "sketch",
                "ref": {"datum": "right"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [
                    {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": -0.03, "y2": 0.0},
                    {"kind": "line", "x1": -0.03, "y1": 0.0, "x2": -0.03, "y2": 0.01},
                    {"kind": "line", "x1": -0.03, "y1": 0.01, "x2": 0.0, "y2": 0.01},
                    {"kind": "line", "x1": 0.0, "y1": 0.01, "x2": 0.0, "y2": 0.0},
                ],
            },
            {
                "id": "r1", "type": "revolve", "sketch": "s1", "operation": "boss",
                "angle_deg": 360.0,
                "axis": {"x1": 0.0, "y1": 0.0, "x2": -0.03, "y2": 0.0},
            },
        ],
    }
    server.submit_feature_graph(json.dumps(g_b), fresh_document=True, close_previous=False, discard_on_failure=True)
    title_b = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
    try:
        cmp_out = server.compare_parts(title_a, title_b, congruence_check="coincidence_transform")
        assert "coincidence_transform=CONGRUENT(matched=1/1" in cmp_out, cmp_out
        assert "identity=true" in cmp_out, cmp_out
        return {"doc_a": title_a, "doc_b": title_b, "congruence": "CONGRUENT(1/1, identity=true)"}
    finally:
        for fn in (title_b, title_a):
            try:
                server._call_raw("close_document", {"document": fn, "save": False})
            except Exception:
                pass


def t15_step_to_sldprt_l5_roundtrip() -> dict:
    """Verify v0.22.0 step_to_sldprt achieves L5 + PASS_STRICT_EXTENDED + Gate D/E/F PASS."""
    cad_planner_dir = str(REPO_ROOT / "cad-planner")
    if cad_planner_dir not in sys.path:
        sys.path.insert(0, cad_planner_dir)
    from step_reverse.corpus import BENCHMARK_PARTS

    spec = next(p for p in BENCHMARK_PARTS if p["id"] == "s05_turned_shaft_bore")
    with tempfile.TemporaryDirectory(prefix="mechdog_smoke_step_", ignore_cleanup_errors=True) as tmp:
        ref_prt = str(Path(tmp) / "smoke_s05_ref.SLDPRT")
        src_stp = str(Path(tmp) / "smoke_s05.STEP")
        out_prt = str(Path(tmp) / "smoke_s05_rebuilt.SLDPRT")
        try:
            server.submit_feature_graph(json.dumps(spec["ir"]), fresh_document=True, close_previous=True, discard_on_failure=True)
            server.save_document(ref_prt)
            server.export_document("STEP", src_stp)
            server._call_raw("close_document", {"document": Path(ref_prt).name, "save": False})

            out = server.step_to_sldprt(
                src_stp,
                out_sldprt=out_prt,
                sketch_mode="fully_defined",
                verify_gates=True,
                reference_sldprt=ref_prt,
            )
            rep = json.loads(out[out.index("{"):])
            assert rep.get("achieved_level") == "L5", rep
            assert rep.get("geometry", {}).get("verdict") == "PASS_STRICT_EXTENDED", rep.get("geometry")
            assert rep.get("native_tree", {}).get("imported_body_count") == 0, rep.get("native_tree")
            assert rep.get("editability", {}).get("status") == "PASS", rep.get("editability")
            assert rep.get("reload", {}).get("status") == "PASS", rep.get("reload")
            return {
                "level": rep["achieved_level"],
                "verdict": rep["geometry"]["verdict"],
                "dV": rep["geometry"].get("dV"),
                "native_features": rep["native_tree"].get("native_feature_count"),
            }
        finally:
            for fn in (Path(out_prt).name, Path(ref_prt).name):
                try:
                    server._call_raw("close_document", {"document": fn, "save": False})
                except Exception:
                    pass


def t16_batched_assembly_and_quad_view() -> dict:
    """Verify v0.23.0 consecutive component batching (exec_calls=1) + quad capture_view(return_image=True)."""
    with tempfile.TemporaryDirectory(prefix="mechdog_smoke_batch_", ignore_cleanup_errors=True) as tmp:
        cube_path = str(Path(tmp) / "smoke_batch_cube.SLDPRT")
        g_part = {
            "ir_version": "0.1", "units": "meters", "kind": "part",
            "nodes": [
                {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.02, "height": 0.02}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "end": "blind", "depth": 0.02},
            ],
        }
        asm_title = ""
        try:
            server.submit_feature_graph(json.dumps(g_part), fresh_document=True, close_previous=True, discard_on_failure=True)
            server.save_document(cube_path)
            server._call_raw("close_document", {"document": Path(cube_path).name, "save": False})

            g_asm = {
                "ir_version": "0.1", "units": "meters", "kind": "assembly",
                "nodes": [
                    {"id": f"c{i}", "type": "component", "source": {"path": cube_path},
                     "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.04 * (i - 1), 0.0, 0.0, 1.0], "fixed": True}
                    for i in range(1, 5)
                ],
            }
            asm_out = server.submit_feature_graph(json.dumps(g_asm), fresh_document=True, close_previous=True, discard_on_failure=True)
            assert "exec_calls=1" in asm_out, asm_out
            asm_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]

            quad_base = str(Path(tmp) / "quad_smoke.png")
            qv = server.capture_view(quad_base, views="quad", width=320, height=240, return_image=True)
            assert isinstance(qv, list) and len(qv) == 5, f"Expected 5 MCP blocks, got {type(qv)}"
            return {"batched_exec_calls": 1, "quad_images": len(qv) - 1}
        finally:
            for fn in (asm_title, Path(cube_path).name):
                if fn:
                    try:
                        server._call_raw("close_document", {"document": fn, "save": False})
                    except Exception:
                        pass


def t17_tilted_plane_conic_boundary_surface() -> dict:
    """Verify v0.26.1/v0.26.3 tilted RefPlane (CreatePlaneFixed2 + support_kind='ref_plane') + NURBS surface_boundary."""
    g = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {
                "id": "n1", "type": "sketch", "ref": {"datum": "right"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{
                    "kind": "spline",
                    "control_points": [0.0, 0.0, 0.02, 0.008, 0.04, 0.0],
                    "order": 3,
                    "knots": [0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
                }],
            },
            {
                "id": "n2", "type": "sketch",
                "ref": {
                    "plane": {
                        "origin": [-0.025, 0.0, 0.005],
                        "xdir": [-0.211053, 0.0, -0.977475],
                        "ydir": [0.0, 1.0, 0.0],
                    }
                },
                "frame": {
                    "origin": [-0.025, 0.0, 0.005],
                    "xdir": [-0.211053, 0.0, -0.977475],
                    "ydir": [0.0, 1.0, 0.0],
                },
                "profile": [{
                    "kind": "spline",
                    "control_points": [0.0, 0.0, 0.02, 0.006, 0.04, 0.0],
                    "order": 3,
                    "knots": [0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
                }],
            },
            {
                "id": "n3", "type": "surface_boundary",
                "profiles": ["n1", "n2"],
                "merge_result": True,
            },
        ],
    }
    doc_title = ""
    try:
        out = server.submit_feature_graph(json.dumps(g), fresh_document=True, close_previous=True, discard_on_failure=True)
        assert "COMPLETED | IR built 3/3" in out, out
        doc_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
        nf_m = re.search(r"node_features=(\{[^\n|]+\})", out)
        assert nf_m, out
        nf = json.loads(nf_m.group(1))
        sk2 = _parse_json_feature(server.analyze_model("sketch", name=nf["n2"]))
        assert sk2.get("plane", {}).get("support_kind") == "ref_plane", sk2.get("plane")
        bodies = _parse_json_feature(server.analyze_model("bodies"))
        sheet_bodies = bodies.get("surface_bodies") or []
        assert len(sheet_bodies) == 1, bodies
        return {"support_kind": "ref_plane", "sheet_bodies": len(sheet_bodies), "boundary_feat": nf["n3"]}
    finally:
        if doc_title:
            try:
                server._call_raw("close_document", {"document": doc_title, "save": False})
            except Exception:
                pass


def t18_circular_surface_sweep_and_extend_edge_anchor() -> dict:
    """Verify v0.26.2/v0.26.4 3D-sketch surface_extrude + surface_extend(edge_anchors) + circular_profile surface_sweep."""
    g = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {
                "id": "n1", "type": "sketch_3d",
                "profile": [{
                    "kind": "spline",
                    "points": [0.0, 0.0, 0.0, 0.02, 0.005, 0.01, 0.04, 0.0, 0.02],
                }],
            },
            {
                "id": "n2", "type": "surface_extrude",
                "sketch": "n1", "depth": 0.01,
                "direction_plane": "top",
                "draft_angle_deg": 2.0, "draft_outward": True,
            },
            {
                "id": "n3", "type": "surface_extend",
                "surface": "n2", "distance": 0.005, "extend_linear": True,
                "edge_anchors": [{"near": [0.0, 0.005, 0.0]}],
            },
            {
                "id": "n4", "type": "surface_sweep",
                "path": "n1", "circular_profile": True, "circular_diameter": 0.008,
            },
        ],
    }
    doc_title = ""
    try:
        out = server.submit_feature_graph(json.dumps(g), fresh_document=True, close_previous=True, discard_on_failure=True)
        assert "COMPLETED | IR built 4/4" in out, out
        doc_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
        bodies = _parse_json_feature(server.analyze_model("bodies"))
        sheet_bodies = bodies.get("surface_bodies") or []
        assert len(sheet_bodies) == 2, bodies
        return {"nodes_built": 4, "sheet_bodies": len(sheet_bodies)}
    finally:
        if doc_title:
            try:
                server._call_raw("close_document", {"document": doc_title, "save": False})
            except Exception:
                pass


def t19_intersection_split_delete_face_and_chained_knit() -> dict:
    """v0.26.5: Intersection split_line (Mark=32/16) + non-planar delete_face + chained knit (GetFeatures) + delete_body."""
    g = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {
                "id": "n1", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "spline", "points": [0.0, 0.0, 0.03, 0.015, 0.06, 0.0]}],
            },
            {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.04},
            {
                "id": "n3", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "spline", "points": [0.06, 0.0, 0.08, -0.008, 0.10, 0.0]}],
            },
            {"id": "n4", "type": "surface_extrude", "sketch": "n3", "depth": 0.04},
            {"id": "n5", "type": "knit_surface", "surfaces": ["n2", "n4"]},
            {
                "id": "n6", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "spline", "points": [0.03, -0.01, 0.032, 0.004, 0.03, 0.015, 0.032, 0.03]}],
            },
            {"id": "n7", "type": "surface_extrude", "sketch": "n6", "depth": 0.05},
            {
                "id": "n8", "type": "split_line", "split_type": "intersection",
                "split_tools": ["n7"],
                "faces": [{"near": [0.03, 0.015, 0.02]}],
            },
            {
                "id": "n9", "type": "delete_face", "option": "delete",
                "faces": [{"near": [0.015, 0.01125, 0.02]}],
            },
            {
                "id": "n10", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.03, "y2": 0.015}],
            },
            {"id": "n11", "type": "surface_extrude", "sketch": "n10", "depth": 0.04},
            {"id": "n12", "type": "knit_surface", "surfaces": ["n5", "n11"]},
            {"id": "n13", "type": "delete_body", "bodies": ["n7"]},
        ],
    }
    doc_title = ""
    try:
        out = server.submit_feature_graph(json.dumps(g), fresh_document=True, close_previous=True, discard_on_failure=True)
        assert "COMPLETED | IR built 13/13" in out, out
        doc_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
        bodies = _parse_json_feature(server.analyze_model("bodies"))
        sheet_bodies = bodies.get("surface_bodies") or []
        assert len(sheet_bodies) == 1, bodies
        assert sheet_bodies[0].get("face_count") == 3, sheet_bodies[0]
        return {"nodes_built": 13, "sheet_bodies": len(sheet_bodies), "faces": sheet_bodies[0]["face_count"]}
    finally:
        if doc_title:
            try:
                server._call_raw("close_document", {"document": doc_title, "save": False})
            except Exception:
                pass


def t20_native_trim_surface_polarity_keep_and_remove() -> dict:
    """v0.27.0: Native PostTrimSurface (IBody2.Select2 Mark=2) for both keep and remove polarity."""
    results = {}
    for mode, expected_area in (("keep", 0.0030), ("remove", 0.0070)):
        g = {
            "ir_version": "0.1", "units": "meters", "kind": "part",
            "nodes": [
                {
                    "id": "n1", "type": "sketch", "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.10, "y2": 0.0}],
                },
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.10},
                {
                    "id": "n3", "type": "sketch", "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "line", "x1": 0.03, "y1": -0.02, "x2": 0.03, "y2": 0.02}],
                },
                {"id": "n4", "type": "surface_extrude", "sketch": "n3", "depth": 0.10},
                {
                    "id": "n5", "type": "trim_surface", "mutual": False,
                    "trim_tool": "n4", "keep_or_remove": mode,
                    "pick_points": [[0.015, 0.0, 0.05]],
                },
                {"id": "n6", "type": "delete_body", "bodies": ["n4"]},
            ],
        }
        doc_title = ""
        try:
            out = server.submit_feature_graph(json.dumps(g), fresh_document=True, close_previous=True, discard_on_failure=True)
            assert "COMPLETED | IR built 6/6" in out, out
            doc_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
            nf_m = re.search(r"node_features=(\{[^\n|]+\})", out)
            assert nf_m, out
            nf = json.loads(nf_m.group(1))
            trim_feat = nf.get("n5", "")
            assert ("剪裁" in trim_feat or "Trim" in trim_feat) and ("删除面" not in trim_feat and "DeleteFace" not in trim_feat), (
                f"Expected native trim feature for mode={mode}, got {trim_feat!r}"
            )
            bodies = _parse_json_feature(server.analyze_model("bodies"))
            sheet_bodies = bodies.get("surface_bodies") or []
            assert len(sheet_bodies) == 1, bodies
            area = float(sheet_bodies[0]["area"])
            assert abs(area - expected_area) < 1e-4, f"mode={mode}: expected area={expected_area}, got {area}"
            results[mode] = {"feature": trim_feat, "area_cm2": round(area * 1e4, 2)}
        finally:
            if doc_title:
                try:
                    server._call_raw("close_document", {"document": doc_title, "save": False})
                except Exception:
                    pass
    return results


def t21_hybrid_solid_sheet_index_parity_and_offset() -> dict:
    """v0.27.0: Hybrid solid+sheet ReadFaces/ReadEdges index parity and sheet-body surface_offset."""
    g = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {
                "id": "n1", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "rectangle", "cx": 0.01, "cy": 0.01, "width": 0.02, "height": 0.02}],
            },
            {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.02},
            {
                "id": "n3", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "line", "x1": 0.05, "y1": 0.0, "x2": 0.10, "y2": 0.0}],
            },
            {"id": "n4", "type": "surface_extrude", "sketch": "n3", "depth": 0.05},
            {
                "id": "n5", "type": "surface_offset", "distance": 0.005,
                "face_anchors": [{"near": [0.075, 0.0, 0.025]}],
            },
        ],
    }
    doc_title = ""
    try:
        out = server.submit_feature_graph(json.dumps(g), fresh_document=True, close_previous=True, discard_on_failure=True)
        assert "COMPLETED | IR built 5/5" in out, out
        doc_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
        faces = _parse_json_feature(server.analyze_model("faces")).get("faces") or []
        edges = _parse_json_feature(server.analyze_model("edges")).get("edges") or []
        bodies = _parse_json_feature(server.analyze_model("bodies"))
        solids = bodies.get("bodies") or []
        sheets = bodies.get("surface_bodies") or []
        assert len(faces) == 8, f"Expected 8 faces (6 solid + 2 sheet), got {len(faces)}"
        assert len(edges) >= 20, f"Expected >=20 edges (12 solid + 8 sheet), got {len(edges)}"
        assert len(solids) == 1 and len(sheets) == 2, bodies
        for sb in sheets:
            assert abs(float(sb["area"]) - 0.0025) < 1e-4, sb
        return {"faces": len(faces), "edges": len(edges), "solids": len(solids), "sheets": len(sheets)}
    finally:
        if doc_title:
            try:
                server._call_raw("close_document", {"document": doc_title, "save": False})
            except Exception:
                pass


def t22_move_copy_rot_deg_and_mirror_sheet_body() -> dict:
    """v0.27.0: move_copy_body rot_deg rotational copies (4 quadrants) and sheet mirror_body."""
    g = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {
                "id": "n1", "type": "sketch", "ref": {"datum": "top"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
                "profile": [{"kind": "rectangle", "cx": 0.019, "cy": 0.0, "width": 0.008, "height": 0.008}],
            },
            {
                "id": "n2", "type": "extrude", "sketch": "n1",
                "operation": "boss", "end": "blind", "depth": 0.006, "merge_result": False,
            },
            {
                "id": "n3", "type": "move_copy_body", "bodies": ["n2"],
                "copy": True, "num_copies": 3,
                "rot_origin": [0.0, 0.0, 0.0], "rot_deg": [0.0, 90.0, 0.0],
            },
            {
                "id": "n4", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "line", "x1": 0.03, "y1": 0.01, "x2": 0.05, "y2": 0.02}],
            },
            {"id": "n5", "type": "surface_extrude", "sketch": "n4", "depth": 0.02},
            {
                "id": "n6", "type": "mirror_body", "bodies": ["n5"],
                "plane": {"datum": "right"}, "knit_surfaces": False,
            },
        ],
    }
    doc_title = ""
    try:
        out = server.submit_feature_graph(json.dumps(g), fresh_document=True, close_previous=True, discard_on_failure=True)
        assert "COMPLETED | IR built 6/6" in out, out
        doc_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
        bodies = _parse_json_feature(server.analyze_model("bodies"))
        solids = bodies.get("bodies") or []
        sheets = bodies.get("surface_bodies") or []
        assert len(solids) == 4, f"Expected 4 solid bodies, got {len(solids)}: {solids}"
        xs = [float(b["centroid"][0]) for b in solids]
        zs = [float(b["centroid"][2]) for b in solids]
        assert max(xs) > 0.01 and min(xs) < -0.01 and max(zs) > 0.01 and min(zs) < -0.01, (
            f"Copies did not distribute across X/Z quadrants: xs={xs}, zs={zs}"
        )
        assert len(sheets) == 2, f"Expected 2 sheet bodies, got {len(sheets)}: {sheets}"
        assert abs(float(sheets[0]["area"]) - float(sheets[1]["area"])) < 1e-5, sheets
        return {"solids": len(solids), "x_range_mm": [round(min(xs) * 1000, 1), round(max(xs) * 1000, 1)], "sheets": len(sheets)}
    finally:
        if doc_title:
            try:
                server._call_raw("close_document", {"document": doc_title, "save": False})
            except Exception:
                pass


def t23_hide_sketches_and_planes_and_clean_capture() -> dict:
    """v0.27.0: set_body_appearance(hide_sketches_and_planes=True) idempotency + clean capture_view."""
    g = {
        "ir_version": "0.1", "units": "meters", "kind": "part",
        "nodes": [
            {
                "id": "n1", "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "rectangle", "cx": 0.02, "cy": 0.02, "width": 0.04, "height": 0.04}],
            },
            {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.02},
            {
                "id": "n3", "type": "sketch", "ref": {"datum": "top"},
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
                "profile": [{"kind": "circle", "cx": 0.02, "cy": 0.02, "diameter": 0.016}],
            },
            {
                "id": "n4", "type": "sketch_3d",
                "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "z1": 0.0, "x2": 0.04, "y2": 0.04, "z2": 0.04}],
            },
        ],
    }
    doc_title = ""
    tmp_png = Path(tempfile.gettempdir()) / "_smoke_t23_clean.png"
    try:
        out = server.submit_feature_graph(json.dumps(g), fresh_document=True, close_previous=True, discard_on_failure=True)
        assert "COMPLETED | IR built 4/4" in out, out
        doc_title = server._call_raw("list_documents", {})["cadState"]["activeDocument"]
        r1 = _parse_json_feature(server.set_body_appearance(hide_all_types=True, hide_sketches_and_planes=True))
        assert r1.get("hide_sketches_and_planes") is True, r1
        assert int(r1.get("hidden_sketches", 0)) >= 2, r1
        r2 = _parse_json_feature(server.set_body_appearance(hide_sketches_and_planes=True))
        assert int(r2.get("hidden_sketches", -1)) == 0, r2
        cap = server.capture_view(str(tmp_png), view="isometric", width=640, height=400, hide_all_types=False)
        assert "COMPLETED" in cap, cap
        assert tmp_png.is_file() and tmp_png.stat().st_size > 1000, f"Missing or tiny PNG: {tmp_png}"
        return {"first_hidden_sketches": r1.get("hidden_sketches"), "second_hidden_sketches": r2.get("hidden_sketches"), "png_bytes": tmp_png.stat().st_size}
    finally:
        if tmp_png.exists():
            try:
                tmp_png.unlink()
            except Exception:
                pass
        if doc_title:
            try:
                server._call_raw("close_document", {"document": doc_title, "save": False})
            except Exception:
                pass


def t24_crosscad_directions() -> dict:
    """Verify measured geometry and both end conditions, using disposable parts only."""
    from ir_execution_port import AdapterExecutionPort, compile_and_run

    port = AdapterExecutionPort()

    def execute(tool, **params):
        response = port.execute(tool, params, port.get_state())
        assert response["status"] == "COMPLETED", response
        return response["cadState"]

    def check(nodes, expected_volume, coordinate, expected_center, check_ends=False):
        title = execute("open_new_part", close_previous=False)["activeDocument"]
        assert title
        try:
            result = compile_and_run(port, {"schema_version": "crosscad-ir/1.0", "nodes": nodes})
            assert result.status == "COMPLETED", result.to_dict()
            mass = execute("analyze_model", analysis_type="mass_properties")["features"]
            values = dict(item.split("=", 1) for item in mass if "=" in item)
            assert math.isclose(float(values["volume"]), expected_volume, rel_tol=1e-7), values
            assert abs(float(values[coordinate]) - expected_center) < 1e-8, values
            if check_ends:
                raw = execute("analyze_model", analysis_type="features")["features"][0]
                ends = [f["extrude"] for f in json.loads(raw)["features"] if f.get("extrude")]
                assert ends[0]["depth2"] == 0.01, ends
                assert ends[1]["end"] == "through_all_both" and ends[1]["end2"] == "through_all", ends
            return float(values[coordinate])
        finally:
            execute("close_document", document=title, save=False)

    def circle(sid, x, diameter):
        return {"id": sid, "type": "sketch", "ref": {"datum": "front"},
                "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, -1, 0]},
                "profile": [{"kind": "circle", "cx": x, "cy": 0, "diameter": diameter}]}

    # Two construction lines. The requested span differs from the actual line endpoints.
    sketch = circle("s", 0.05, 0.01)
    for x in (0, 0.03):
        sketch["profile"].append({"kind": "line", "construction": True,
                                  "x1": x, "y1": -0.08, "x2": x, "y2": 0.08})
    cx = check([sketch, {"id": "r", "type": "revolve", "operation": "boss", "sketch": "s",
                          "angle": math.tau, "axis": {"x1": 0.03, "y1": 0.02, "x2": 0.03, "y2": -0.02}}],
               math.tau * 0.02 * math.pi * 0.005**2, "cx", 0.03)
    cz = check([circle("s1", 0, 0.04),
                {"id": "b", "type": "extrude", "operation": "boss", "sketch": "s1",
                 "depth": 0.03, "depth2": 0.01},
                circle("s2", 0, 0.01),
                {"id": "c", "type": "extrude", "operation": "cut", "sketch": "s2",
                 "end": "through_all_both"}],
               math.pi * (0.02**2 - 0.005**2) * 0.04, "cz", -0.01, check_ends=True)
    return {"revolve_cx": cx, "extrude_cz": cz}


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
    ("T13", "target_bodies_multibody_cut", t13_target_bodies_multibody_cut),
    ("T14", "kernel_coincidence_congruence", t14_kernel_coincidence_congruence),
    ("T15", "step_to_sldprt_l5_roundtrip", t15_step_to_sldprt_l5_roundtrip),
    ("T16", "batched_assembly_and_quad_view", t16_batched_assembly_and_quad_view),
    ("T17", "tilted_plane_conic_boundary_surface", t17_tilted_plane_conic_boundary_surface),
    ("T18", "circular_surface_sweep_and_extend_edge_anchor", t18_circular_surface_sweep_and_extend_edge_anchor),
    ("T19", "intersection_split_delete_face_and_chained_knit", t19_intersection_split_delete_face_and_chained_knit),
    ("T20", "native_trim_surface_polarity_keep_and_remove", t20_native_trim_surface_polarity_keep_and_remove),
    ("T21", "hybrid_solid_sheet_index_parity_and_offset", t21_hybrid_solid_sheet_index_parity_and_offset),
    ("T22", "move_copy_rot_deg_and_mirror_sheet_body", t22_move_copy_rot_deg_and_mirror_sheet_body),
    ("T23", "hide_sketches_and_planes_and_clean_capture", t23_hide_sketches_and_planes_and_clean_capture),
    ("T24", "crosscad_directions", t24_crosscad_directions),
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
