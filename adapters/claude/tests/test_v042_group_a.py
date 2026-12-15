"""Offline unit tests for v0.4.2 Group A high-ROI improvements."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402
from pycompiler.resolver import resolve_face_by_anchor  # noqa: E402
import server  # noqa: E402


class _FakePort:
    def __init__(self, faces):
        self._faces = faces

    def execute(self, tool, params, state_version):
        if tool == "analyze_model" and params.get("analysis_type") == "faces":
            return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"faces": self._faces})]}}
        raise AssertionError(f"unexpected execute: {tool} {params}")


class TestV042GroupA(unittest.TestCase):
    # 1. IR up_to_surface cylindrical face anchor + non-planar face_index + candidate_face_indices
    def test_resolve_face_by_anchor_cylinder_and_nonplanar_index_and_ambiguous(self):
        faces = [
            {
                "i": 0,
                "planar": True,
                "normal": [0.0, 0.0, 1.0],
                "point": [0.0, 0.0, 0.01],
                "area": 0.001,
            },
            {
                "i": 1,
                "planar": True,
                "normal": [1.0, 0.0, 0.0],
                "point": [0.0, 0.0, 0.01],
                "area": 0.001,
            },
            {
                "i": 2,
                "planar": False,
                "kind": "cylinder",
                "axis": [0.0, 0.0, 1.0],
                "origin": [0.0, 0.0, 0.0],
                "radius": 0.015,
                "area": 0.002,
            },
            {
                "i": 3,
                "planar": False,
                "kind": "cylinder",
                "axis": [0.0, 0.0, 1.0],
                "origin": [0.05, 0.0, 0.0],
                "radius": 0.015,
                "area": 0.002,
            },
        ]
        port = _FakePort(faces)

        # Direct non-planar face_index escape hatch
        idx_direct, info_direct = resolve_face_by_anchor(port, 1, {"face_index": 2})
        self.assertEqual(idx_direct, 2)
        self.assertEqual(info_direct["kind"], "cylinder")

        # Explicit kind="cylinder" with near point on cylinder 3's surface (x=0.05+0.015=0.065)
        idx_cyl, info_cyl = resolve_face_by_anchor(
            port,
            1,
            {"kind": "cylinder", "radius": 0.015, "near": [0.065, 0.0, 0.005]},
        )
        self.assertEqual(idx_cyl, 3)
        self.assertEqual(info_cyl["method"], "near_cylinder")

        # Implicit cylinder fallback (no kind, near point on cylinder 2's surface x=0.015, y=0, z=0.005)
        idx_cyl2, _ = resolve_face_by_anchor(
            port,
            1,
            {"near": [0.015, 0.0, 0.005]},
        )
        self.assertEqual(idx_cyl2, 2)

        # Ambiguous planar faces (point [0, 0, 0.01] lies on both z=0.01 plane and x=0 plane)
        with self.assertRaises(FeatureError) as ctx:
            resolve_face_by_anchor(port, 1, {"near": [0.0, 0.0, 0.01]})
        self.assertEqual(ctx.exception.code, "REFERENCE_AMBIGUOUS")
        self.assertIn("candidate_face_indices=[0, 1]", str(ctx.exception))

    # 2. compare_parts inertia tensor line
    def test_compare_parts_reports_inertia_comparison(self):
        geom_lines = ["bodies=1", "faces=6", "edges=12", "vertices=8"]
        mass_a_lines = [
            "volume=1e-5",
            "surface_area=6e-4",
            "cx=0",
            "cy=0",
            "cz=0",
            "Ixx=1e-6",
            "Iyy=2e-6",
            "Izz=3e-6",
            "Ixy=0",
            "Ixz=0",
            "Iyz=0",
        ]
        mass_b_lines = [
            "volume=1e-5",
            "surface_area=6e-4",
            "cx=0",
            "cy=0",
            "cz=0",
            "Ixx=1.01e-6",
            "Iyy=2e-6",
            "Izz=3e-6",
            "Ixy=2.5e-9",
            "Ixz=0",
            "Iyz=0",
        ]

        calls = {"n": 0}

        def fake_call_raw(tool, params):
            if tool == "analyze_model":
                mode = params["analysis_type"]
                if mode == "geometry":
                    return {"status": "COMPLETED", "cadState": {"features": geom_lines}}
                if mode == "mass_properties":
                    calls["n"] += 1
                    m = mass_a_lines if calls["n"] == 1 else mass_b_lines
                    return {"status": "COMPLETED", "cadState": {"features": m}}
            if tool == "activate_document":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "activeDocument": params["title"],
                        "activeDocumentPath": "",
                    },
                }
            if tool == "verify_state":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "activeDocument": "PartA" if calls["n"] == 0 else "PartB",
                        "activeDocumentPath": "",
                        "documentType": "PART",
                    },
                }
            raise AssertionError(f"unexpected call {tool} {params}")

        with patch.object(server, "_call_raw", side_effect=fake_call_raw):
            out = server.compare_parts("PartA", "PartB")
        self.assertIn("inertia: max_diag=1.0000% max_prod=2.500e-09 kg*m^2", out)

    # 3. compare_assemblies mismatch_top top-5 list
    def test_compare_assemblies_reports_mismatch_top(self):
        comps_a = {
            "component_count": 2,
            "components": [
                {"name": "P1-1", "path": "C:/a/P1.SLDPRT", "suppressed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1.0]},
                {"name": "P2-1", "path": "C:/a/P2.SLDPRT", "suppressed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.0, 0.0, 1.0]},
            ],
        }
        comps_b = {
            "component_count": 2,
            "components": [
                {"name": "P1-1", "path": "C:/b/P1.SLDPRT", "suppressed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.005, 0.0, 0.0, 1.0]},
                {"name": "P2-1", "path": "C:/b/P2.SLDPRT", "suppressed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.0, 0.0, 1.0]},
            ],
        }
        mates_empty = {"mate_count": 0, "mates": []}
        mass_same = {"volume": 1.0e-5, "surface_area": 6.0e-4, "center_of_mass": [0.0, 0.0, 0.0]}

        state = {"doc": None}

        def fake_call_raw(tool, params):
            if tool == "activate_document":
                state["doc"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": params["title"], "activeDocumentPath": ""}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["doc"], "activeDocumentPath": "", "documentType": "ASSEMBLY"}}
            if tool == "analyze_assembly":
                if params["analysis_type"] == "components":
                    payload = comps_a if state["doc"] == "AsmA" else comps_b
                else:
                    payload = mates_empty
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
            if tool == "analyze_model":
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps(mass_same)]}}
            raise AssertionError(f"unexpected call {tool} {params}")

        with patch.object(server, "_call_raw", side_effect=fake_call_raw):
            out = server.compare_assemblies("AsmA", "AsmB")
        self.assertIn("mismatch_top:", out)
        self.assertIn("P1-1", out)
        self.assertIn("dpos=0.005m", out)

    # 4. delete_sketch_entity forwarding & validation
    def test_delete_sketch_entity_validation_and_forwarding(self):
        with self.assertRaises(ToolError):
            server.delete_sketch_entity(entity_index=-1, clear_all=False)

        captured = {}

        def fake_call(tool, params):
            captured["tool"] = tool
            captured["params"] = params
            return "COMPLETED | deleted=1 remaining=3"

        with patch.object(server, "_call", side_effect=fake_call):
            res = server.delete_sketch_entity(entity_index=2, clear_all=False)
        self.assertEqual(captured["tool"], "delete_sketch_entity")
        self.assertEqual(captured["params"], {"entity_index": 2})
        self.assertIn("deleted=1 remaining=3", res)

    # 5. insert_components components_file + per-index validation
    def test_insert_components_file_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            bad_path = os.path.join(td, "bad.json")
            with open(bad_path, "w", encoding="utf-8") as f:
                json.dump([{"file_path": "C:/x.SLDPRT", "transform": [1, 2, 3]}], f)
            with self.assertRaises(ToolError) as ctx:
                server.insert_components(components_file=bad_path)
            self.assertIn("components[0].transform must have 13 numbers", str(ctx.exception))

            ok_path = os.path.join(td, "ok.json")
            items = [{"file_path": "C:/x.SLDPRT", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}]
            with open(ok_path, "w", encoding="utf-8") as f:
                json.dump(items, f)

            captured = {}

            def fake_call(tool, params):
                captured["tool"] = tool
                captured["params"] = params
                return "COMPLETED | x-1"

            with patch.object(server, "_call", side_effect=fake_call):
                res = server.insert_components(components_file=ok_path)
            self.assertEqual(captured["tool"], "insert_components")
            self.assertIn("x.SLDPRT", captured["params"]["components_json"])
            self.assertIn("COMPLETED", res)

    # 6. save_analysis auto_exit_sketch parameter exists & triggers exit_sketch when activeSketch is open
    def test_save_analysis_auto_exit_sketch(self):
        with tempfile.TemporaryDirectory() as td:
            part_path = os.path.join(td, "demo.SLDPRT")
            with open(part_path, "wb") as f:
                f.write(b"fake-sldprt-bytes")

            called = []

            def fake_call_raw(tool, params):
                called.append((tool, params))
                if tool == "open_document":
                    return {
                        "status": "COMPLETED",
                        "cadState": {
                            "activeDocument": "demo",
                            "activeDocumentPath": part_path,
                            "activeSketch": "Sketch1",
                            "activeConfiguration": "Default",
                            "solidworks_version": "32.4.0",
                            "stateVersion": 1,
                        },
                    }
                if tool == "verify_state":
                    exited = any(t == "exit_sketch" for t, _ in called)
                    return {
                        "status": "COMPLETED",
                        "cadState": {
                            "activeDocument": "demo",
                            "activeDocumentPath": part_path,
                            "activeSketch": None if exited else "Sketch1",
                            "activeConfiguration": "Default",
                            "solidworks_version": "32.4.0",
                            "stateVersion": 2 if exited else 1,
                        },
                    }
                if tool == "exit_sketch":
                    return {"status": "COMPLETED", "cadState": {"activeDocument": "demo", "activeSketch": None, "stateVersion": 2}}
                if tool == "analyze_model":
                    mode = params["analysis_type"]
                    if mode == "features":
                        return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"features": []})]}}
                    if mode == "mass_properties":
                        return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"volume": 1e-5, "surface_area": 6e-4, "center_of_mass": [0, 0, 0]})]}}
                    if mode == "geometry":
                        return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"bodies": 1, "faces": 6, "edges": 12, "vertices": 8, "bounding_box": {"min": [0, 0, 0], "max": [0.01, 0.01, 0.01]}})]}}
                raise AssertionError(f"unexpected call {tool} {params}")

            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(part_path, auto_exit_sketch=True)
            tool_names = [t for t, _ in called]
            self.assertIn("exit_sketch", tool_names)
            self.assertLess(tool_names.index("exit_sketch"), tool_names.index("analyze_model"))
            self.assertIn("COMPLETED", out)


if __name__ == "__main__":
    unittest.main()
