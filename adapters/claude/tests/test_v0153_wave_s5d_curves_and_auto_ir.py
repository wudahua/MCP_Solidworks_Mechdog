"""Offline unit & contract tests for v0.15.3 Wave S5-D:
- projected_curve (sketch-on-sketch & sketch-on-face) IR schema + lowering
- intersection_curve IR schema + lowering
- surface_boundary G1/G2 tangency params + lowering
- thin_ir_mapper exact B-Spline control_points_2d + pure-surface auto-IR mapping
"""
from __future__ import annotations

import os
import sys
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "compiler", "solidworks"))
sys.path.insert(0, os.path.join(REPO, "adapters", "claude"))

from pycompiler import ir_schema, lowering  # noqa: E402
import thin_ir_mapper  # noqa: E402


class TestWaveS5DCurvesAndAutoIR(unittest.TestCase):
    def test_projected_curve_and_intersection_curve_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk_front", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [{"kind": "spline", "points": [0.0, 0.0, 0.03, 0.01, 0.06, 0.0]}],
                },
                {"id": "se1", "type": "surface_extrude", "sketch": "sk_front", "depth": 0.04},
                {
                    "id": "sk_top", "type": "sketch", "ref": {"datum": "top"},
                    "profile": [{"kind": "spline", "points": [0.0, 0.0, 0.03, -0.015, 0.06, 0.0]}],
                },
                {"id": "pc1", "type": "projected_curve", "sketches": ["sk_front", "sk_top"]},
                {"id": "ic1", "type": "intersection_curve", "surfaces": ["se1"], "planes": ["top"]},
                {
                    "id": "sb1", "type": "surface_boundary",
                    "profiles": ["pc1", "ic1"],
                    "start_tangency": "g1",
                    "end_tangency": "g2",
                    "start_tangent_length": 1.2,
                },
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"Unexpected IR errors: {errs}")

        op_pc = lowering.lower_projected_curve(graph["nodes"][3], sketch_names=["Sketch1", "Sketch2"])[0]
        self.assertEqual(op_pc.tool, "surface_feature")
        self.assertEqual(op_pc.params["feature_type"], "projected_curve")

        op_ic = lowering.lower_intersection_curve(graph["nodes"][4], surface_body_names=["Surface-Extrude1"], plane_names=["Top Plane"])[0]
        self.assertEqual(op_ic.tool, "surface_feature")
        self.assertEqual(op_ic.params["feature_type"], "intersection_curve")

        op_sb = lowering.lower_surface_boundary(graph["nodes"][5], ["Curve1", "3DSketch1"])[0]
        self.assertEqual(op_sb.params["start_tangency"], "g1")
        self.assertEqual(op_sb.params["end_tangency"], "g2")
        self.assertAlmostEqual(op_sb.params["start_tangent_length"], 1.2)

    def test_thin_ir_mapper_pure_surface_and_bspline_control_points(self):
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"counts": {"spline": 1}}},
                {
                    "name": "Surface-Extrude1", "type": "RefSurfExtrude", "parent_sketch": "Sketch1",
                    "surface_extrude": {"depth": 0.04, "end": "blind", "reversed": False, "mid_plane": False},
                },
                {
                    "name": "Surface-Offset1", "type": "OffsetSurface",
                    "surface_offset": {"distance": 0.005, "flip": False, "parent_surface": "Surface-Extrude1"},
                },
                {
                    "name": "Surface-Extend1", "type": "ExtendSurface",
                    "surface_extend": {"distance": 0.008, "extend_linear": True, "parent_surface": "Surface-Offset1"},
                },
            ]
        }

        def _fake_read_sketch(_name):
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {
                    "segments": [{
                        "kind": "spline",
                        "points": [0.0, 0.0, 0.03, 0.012, 0.06, 0.0],
                        "order": 4,
                        "periodic": False,
                        "control_points_2d": [0.0, 0.0, 0.01, 0.006, 0.03, 0.018, 0.05, 0.006, 0.06, 0.0],
                        "knots": [0.0, 0.0, 0.0, 0.0, 0.5, 1.0, 1.0, 1.0, 1.0],
                    }]
                },
            }

        res = thin_ir_mapper.build_auto_ir(features, _fake_read_sketch, ir_schema.validate)
        self.assertIsNotNone(res)
        self.assertIsNotNone(res.get("graph"), res)
        nodes = res["graph"]["nodes"]
        self.assertEqual([n["type"] for n in nodes], ["sketch", "surface_extrude", "surface_offset", "surface_extend"])
        sp = nodes[0]["profile"][0]
        self.assertIn("control_points", sp)
        self.assertNotIn("points", sp)
        self.assertEqual(sp["order"], 4)
        self.assertEqual(len(sp["control_points"]), 10)
        self.assertEqual(nodes[2]["surface"], "n2")
        self.assertEqual(nodes[3]["surface"], "n3")

    def test_refsurface_classified_as_imported_surface_not_loft(self):
        analyze_cs = os.path.join(
            REPO, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
        )
        with open(analyze_cs, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('string.Equals(type, "RefSurface", StringComparison.OrdinalIgnoreCase)', src)
        self.assertIn('fj["imported_surface"] = true;', src)


if __name__ == "__main__":
    unittest.main()
