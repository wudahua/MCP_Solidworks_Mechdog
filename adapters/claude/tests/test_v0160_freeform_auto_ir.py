"""Offline unit & contract tests for v0.16.0 Freeform Auto-IR Engine:
- surface_boundary surface-edge anchors (profile_edges / profile_edge_indices) schema + lowering
- thin_ir_mapper 3DProfileFeature -> sketch_3d, projected_curve, surface_boundary, surface_fill,
  knit_surface, thicken, ruled_surface, delete_body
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


class TestV0160FreeformAutoIR(unittest.TestCase):
    def test_surface_boundary_edge_anchors_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0}],
                },
                {"id": "se1", "type": "surface_extrude", "sketch": "sk1", "depth": 0.03},
                {
                    "id": "sb_edge", "type": "surface_boundary",
                    "profile_edges": [{"near": [0.025, 0.0, 0.0]}, {"near": [0.025, 0.0, 0.03]}],
                },
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"Unexpected IR errors: {errs}")

        op = lowering.lower_surface_boundary(graph["nodes"][2], [], profile_edge_indices=[0, 2])[0]
        self.assertEqual(op.tool, "surface_feature")
        self.assertEqual(op.params["feature_type"], "boundary")
        self.assertEqual(op.params["profile_edge_indices"], "[0, 2]")

    def test_thin_ir_mapper_3d_sketch_projected_curve_boundary_thicken(self):
        features = {
            "features": [
                {"name": "Blueprint1", "type": "SketchBitmap"},
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"counts": {"spline": 1}}},
                {"name": "Sketch2", "type": "ProfileFeature", "sketch": {"counts": {"spline": 1}}},
                {"name": "Curve1", "type": "RefCurve", "projected_curve": {"reverse": False, "parent_features": ["Sketch1", "Sketch2"]}},
                {"name": "3DSketch1", "type": "3DProfileFeature"},
                {
                    "name": "Boundary-Surface1", "type": "NetBlend",
                    "surface_boundary": {"d1_curves_count": 2, "d2_curves_count": 0, "parent_curves": ["Curve1", "3DSketch1"]},
                },
                {
                    "name": "Thicken1", "type": "Thicken",
                    "thicken": {"thickness": 0.002, "side": "side1", "parent_features": ["Boundary-Surface1"]},
                },
            ]
        }

        def _fake_read_sketch(name):
            if name == "3DSketch1":
                return {
                    "sketch": {
                        "is_3d": True,
                        "segments": [
                            {"kind": "spline", "points": [0.0, -0.02, 0.0, 0.03, -0.015, 0.01, 0.06, -0.02, 0.0]},
                        ],
                    }
                }
            return {
                "plane": {"ref": "Front Plane" if name == "Sketch1" else "Top Plane",
                          "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {
                    "segments": [{"kind": "spline", "points": [0.0, 0.0, 0.03, 0.01, 0.06, 0.0]}]
                },
            }

        res = thin_ir_mapper.build_auto_ir(features, _fake_read_sketch, ir_schema.validate)
        self.assertIsNotNone(res)
        self.assertIsNotNone(res.get("graph"), res)
        ntypes = [n["type"] for n in res["graph"]["nodes"]]
        self.assertEqual(ntypes, ["sketch", "sketch", "projected_curve", "sketch_3d", "surface_boundary", "thicken"])


if __name__ == "__main__":
    unittest.main()
