"""v0.26.1 regression tests: conic/style-spline ICurve NURBS export & tilted RefPlane IR mapping."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "compiler" / "solidworks"))

import thin_ir_mapper
from pycompiler import ir_schema, lowering


class TestV0261ConicAndTiltedPlane(unittest.TestCase):
    def test_tilted_ref_plane_emits_ref_plane_for_create_plane_fixed2(self):
        features = [
            {"name": "Sketch5-centreLine", "type": "ProfileFeature", "sketch": {"counts": {"spline": 1}}},
            {"name": "Sketch8-middlePanelSide", "type": "ProfileFeature", "sketch": {"counts": {"spline": 1}}},
            {
                "name": "Boundary-Surface2-middlePanel",
                "type": "NetBlend",
                "surface_boundary": {
                    "d1_curves": ["Sketch5-centreLine", "Sketch8-middlePanelSide"],
                    "merge_result": True,
                },
            },
        ]

        sketches = {
            "Sketch5-centreLine": {
                "plane": {
                    "ref": "Right Plane",
                    "support_kind": "ref_plane",
                    "frame": {"origin": [0, 0, 0], "xdir": [0, 0, -1], "ydir": [0, 1, 0]},
                },
                "sketch": {
                    "segments": [
                        {
                            "kind": "spline",
                            "construction": False,
                            "order": 3,
                            "knots": [0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
                            "control_points_2d": [0.0, 0.0, 0.01, 0.005, 0.02, 0.0],
                            "points": [[0.0, 0.0], [0.01, 0.0025], [0.02, 0.0]],
                        }
                    ]
                },
            },
            "Sketch8-middlePanelSide": {
                "plane": {
                    "origin": [-0.021438, 0.0, 0.004629],
                    "normal": [-0.977475, 0.0, 0.211053],
                    "support_kind": "ref_plane",
                    "frame": {
                        "origin": [-0.021438, 0.0, 0.004629],
                        "xdir": [-0.211053, 0.0, -0.977475],
                        "ydir": [0.0, 1.0, 0.0],
                    },
                },
                "sketch": {
                    "segments": [
                        {
                            "kind": "spline",
                            "construction": False,
                            "order": 3,
                            "knots": [0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
                            "control_points_2d": [0.0, 0.0, 0.01, 0.004, 0.02, 0.0],
                            "points": [[0.0, 0.0], [0.01, 0.002], [0.02, 0.0]],
                        }
                    ]
                },
            },
        }

        ir = thin_ir_mapper.map_thin_graph({"features": features}, lambda name: sketches[name])
        self.assertEqual(ir_schema.validate(ir), [])
        n1, n2, n3 = ir["nodes"]
        self.assertEqual(n1["ref"], {"datum": "right"})
        self.assertEqual(
            n2["ref"],
            {
                "plane": {
                    "origin": [-0.021438, 0.0, 0.004629],
                    "xdir": [-0.211053, 0.0, -0.977475],
                    "ydir": [0.0, 1.0, 0.0],
                }
            },
        )
        self.assertEqual(n3["type"], "surface_boundary")

        ops = lowering.lower_sketch(n2)
        self.assertEqual(ops[0].tool, "add_reference_geometry")
        self.assertIn("origin_json", ops[0].params)
        self.assertIn("xdir_json", ops[0].params)
        self.assertIn("ydir_json", ops[0].params)

    def test_planar_face_sketch_preserves_ref_face(self):
        sk = {
            "plane": {
                "origin": [0.01, 0.02, 0.03],
                "normal": [0.707107, 0.707107, 0.0],
                "support_kind": "face",
                "frame": {"origin": [0.01, 0.02, 0.03], "xdir": [0, 0, 1], "ydir": [-0.707107, 0.707107, 0]},
            },
            "sketch": {"segments": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.01, "y2": 0}]},
        }
        node = thin_ir_mapper._sketch_node({"name": "SketchOnFace"}, "n1", lambda _n: sk)
        self.assertEqual(node["ref"], {"face": {"near": [0.01, 0.02, 0.03]}})

    def test_from_offset_shifts_ref_plane_origin(self):
        sk_node = {
            "id": "n1",
            "type": "sketch",
            "ref": {"plane": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}},
            "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
            "profile": [],
        }
        thin_ir_mapper._apply_extrude_from_condition(
            sk_node,
            {
                "from_type": "surface",
                "from_plane_point": [0.0, 0.0, 0.005],
                "from_plane_normal": [0.0, 0.0, 1.0],
            },
            "Boss-Extrude1",
        )
        self.assertAlmostEqual(sk_node["ref"]["plane"]["origin"][2], 0.005, places=6)

    def test_csharp_analyze_exports_conic_and_support_kind(self):
        cs = (
            ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("sketch.GetReferenceEntity(ref refEntType)", cs)
        self.assertIn('pj["support_kind"] = "ref_plane"', cs)
        self.assertIn("GetBCurveParams5", cs)
        self.assertIn("control_points_2d", cs)


if __name__ == "__main__":
    unittest.main()
