"""Offline tests for v0.5.6: SW2026 feedback fixes (SheetMetal whitelist, split_body, arc mid, inertia density norm, rectangle cx/cy, sweep thin schema, auto_exit_sketch default, upgrade version guard)."""

from __future__ import annotations

import inspect
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
ADAPTER_DIR = ROOT / "adapters" / "claude"
PYCOMPILER_DIR = ROOT / "compiler" / "solidworks"
for p in (str(ADAPTER_DIR), str(PYCOMPILER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import server
from pycompiler import ir_schema, lowering


class V056Sw2026FixesTest(unittest.TestCase):
    def test_sheet_metal_whitelist_includes_phase6_primitives(self) -> None:
        cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.SheetMetal.cs").read_text(encoding="utf-8")
        # Entry guard must allow all three Phase 6 sheet-metal primitives
        self.assertIn('featureType != "miter_flange"', cs)
        self.assertIn('featureType != "closed_corner"', cs)
        self.assertIn('featureType != "convert_to_sheet_metal"', cs)

    def test_split_body_passes_dispatch_wrapped_bodies_not_bool_array(self) -> None:
        cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        self.assertIn("PostSplitBody2(wrappedBodies, consumeCut, wrappedOrigins, savePaths", cs)
        self.assertNotIn("new bool[splitBodies.Length]", cs)
        schemas = json.loads((ROOT / "execution" / "solidworks" / "contracts" / "tool-schemas.json").read_text(encoding="utf-8"))
        self.assertIn("split_body", schemas["surface_finish_feature"]["input"]["params"]["operation"])

    def test_describe_edge_compact_uses_edge_evaluate2_and_dynamic_hint(self) -> None:
        cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs").read_text(encoding="utf-8")
        self.assertIn("edge.GetCurveParams3()", cs)
        self.assertIn("edge.Evaluate2(uMid, 0)", cs)
        self.assertIn("propagate_tangent is already false", cs)
        self.assertIn("min_adjacent_face_width_est", cs)

    def test_rectangle_cx_cy_validation_and_lowering(self) -> None:
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [
                        {"kind": "rectangle", "width": 0.01, "height": 0.01, "cx": 0.015, "cy": 0.005}
                    ],
                },
                {"id": "n2", "type": "revolve", "sketch": "n1", "axis_ref": "Y", "angle": 6.283185},
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [])
        ops = lowering.lower_sketch(graph["nodes"][0])
        rect_op = [o for o in ops if o.tool == "add_sketch_entity"][0]
        self.assertAlmostEqual(rect_op.params["x1"], 0.010, places=9)
        self.assertAlmostEqual(rect_op.params["y1"], 0.000, places=9)
        self.assertAlmostEqual(rect_op.params["x2"], 0.020, places=9)
        self.assertAlmostEqual(rect_op.params["y2"], 0.010, places=9)

        # Invalid cx rejected
        bad = json.loads(json.dumps(graph))
        bad["nodes"][0]["profile"][0]["cx"] = "bad"
        self.assertTrue(any("cx" in e for e in ir_schema.validate(bad)))

    def test_sweep_thin_documented_in_feature_graph_schema(self) -> None:
        schema = json.loads((ROOT / "cad-planner" / "contracts" / "feature-graph.schema.json").read_text(encoding="utf-8"))
        sweep = schema["feature_types"]["sweep"]
        for k in ("thin", "thin_type", "thin_thickness", "thin_thickness2"):
            self.assertIn(k, sweep)
        rect = schema["feature_types"]["sketch"]["profile_primitives"]["rectangle"]
        self.assertIn("cx", rect)
        self.assertIn("cy", rect)

    def test_save_analysis_auto_exit_sketch_default_is_true(self) -> None:
        sig = inspect.signature(server.save_analysis)
        self.assertIs(sig.parameters["auto_exit_sketch"].default, True)

    def test_compare_parts_inertia_density_normalization_and_ice_hint(self) -> None:
        # Simulate identical geometry with different density (1300 vs 1000) and a near-zero area face split
        mass_a_lines = [
            "volume=1e-05", "surface_area=0.01", "center_of_mass=[0.0, 0.0, 0.0]",
            "density=1300.0", "Ixx=1.3e-6", "Iyy=1.3e-6", "Izz=1.3e-6", "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
        ]
        mass_b_lines = [
            "volume=1e-05", "surface_area=0.01", "center_of_mass=[0.0, 0.0, 0.0]",
            "density=1000.0", "Ixx=1.0e-6", "Iyy=1.0e-6", "Izz=1.0e-6", "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
        ]
        geom_a_lines = ["solid_bodies=1", "face_count=2", "edge_count=4", "vertex_count=4"]
        geom_b_lines = ["solid_bodies=1", "face_count=1", "edge_count=4", "vertex_count=4"]
        faces_a_json = json.dumps({
            "faces": [
                {"kind": "plane", "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.01},
                {"kind": "plane", "normal": [0, 0, 1], "point": [0, 0, 0.006], "area": 0.0},
            ]
        })
        faces_b_json = json.dumps({
            "faces": [
                {"kind": "plane", "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.01},
            ]
        })
        state = {"doc": "PartA"}

        def fake_call_raw(tool, params):
            if tool == "activate_document":
                state["doc"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["doc"], "activeDocumentPath": ""}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["doc"], "activeDocumentPath": "", "documentType": "PART"}}
            if tool == "analyze_model":
                at = params["analysis_type"]
                is_a = state["doc"] == "PartA"
                if at == "mass_properties":
                    return {"status": "COMPLETED", "cadState": {"features": mass_a_lines if is_a else mass_b_lines}}
                if at == "geometry":
                    return {"status": "COMPLETED", "cadState": {"features": geom_a_lines if is_a else geom_b_lines}}
                if at == "faces":
                    return {"status": "COMPLETED", "cadState": {"features": [faces_a_json if is_a else faces_b_json]}}
            raise AssertionError(f"unexpected call {tool} {params}")

        with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw):
            out = server.compare_parts("PartA", "PartB", detail="faces")
        self.assertIn("inertia: max_diag=", out)
        self.assertIn("[informational]", out)
        self.assertIn("density A=1300 B=1000", out)
        self.assertIn("norm_max_diag=0.0000%", out)
        self.assertIn("density_ratio=1.3000", out)
        self.assertIn("near_zero_area_faces=1", out)
        self.assertIn("geometry_equivalent=true(face_segmentation_only)", out)
        # Strict verified_criteria remains FAIL because topology differs
        self.assertIn("verified_criteria=FAIL", out)

    def test_upgrade_script_checks_version_consistency(self) -> None:
        ps1 = (ROOT / "scripts" / "upgrade_mechdog.ps1").read_text(encoding="utf-8")
        self.assertIn("AllowVersionMismatch", ps1)
        self.assertIn("VERSION MISMATCH", ps1)


if __name__ == "__main__":
    unittest.main()
