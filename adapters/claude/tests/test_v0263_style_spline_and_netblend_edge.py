"""v0.26.3 regression tests: Style Spline on-curve sampling & NetBlend null-slot edge recovery + profile_edges_first."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "compiler" / "solidworks"))

import thin_ir_mapper
from pycompiler import ir_schema, lowering


class TestV0263StyleSplineAndNetBlendEdge(unittest.TestCase):
    def test_surface_boundary_profile_edges_first_maps_and_lowers(self):
        features = [
            {"name": "3DSketch6", "type": "3DProfileFeature", "sketch": {"is_3d": True, "counts": {"spline": 1}}},
            {"name": "3DSketch1-insideEdge", "type": "3DProfileFeature", "sketch": {"is_3d": True, "counts": {"spline": 1}}},
            {
                "name": "Boundary-Surface1",
                "type": "NetBlend",
                "surface_boundary": {
                    "merge_result": True,
                    "merge_tangent_faces": True,
                    "d1_curves_count": 3,
                    "d1_curves": ["3DSketch6", "3DSketch1-insideEdge"],
                    "profile_edges": [
                        {"i": -1, "mid": [-0.077645, -0.034172, 0.00042], "kind": "spline"}
                    ],
                    "profile_edges_first": True,
                },
            },
        ]
        sketches = {
            "3DSketch6": {
                "sketch": {"is_3d": True, "segments": [{"kind": "spline", "points": [0, 0, 0, 0.01, 0.01, 0.01, 0.02, 0, 0.02]}]}
            },
            "3DSketch1-insideEdge": {
                "sketch": {"is_3d": True, "segments": [{"kind": "spline", "points": [0, 0.02, 0, 0.01, 0.03, 0.01, 0.02, 0.02, 0.02]}]}
            },
        }
        ir = thin_ir_mapper.map_thin_graph({"features": features}, lambda name: sketches[name])
        self.assertEqual(ir_schema.validate(ir), [])
        bn = ir["nodes"][2]
        self.assertEqual(bn["type"], "surface_boundary")
        self.assertTrue(bn.get("profile_edges_first"))
        self.assertEqual(bn["profiles"], ["n1", "n2"])
        self.assertEqual(len(bn["profile_edges"]), 1)

        ops = lowering.lower_surface_boundary(
            bn,
            profile_names=["3D草图2", "3D草图3"],
            profile_edge_indices=[16],
        )
        self.assertEqual(len(ops), 1)
        self.assertTrue(ops[0].params.get("profile_edges_first"))
        self.assertEqual(json.loads(ops[0].params["profile_edge_indices"]), [16])

    def test_csharp_style_spline_and_netblend_null_slot_recovery(self):
        analyze_cs = (
            ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        surface_cs = (
            ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("needsCurveSampling", analyze_cs)
        self.assertIn("chkCurve.GetClosestPointOn", analyze_cs)
        self.assertIn("recoverNullEdges", analyze_cs)
        self.assertIn('bj["profile_edges_first"] = true', analyze_cs)
        self.assertIn("profileEdgesFirst", surface_cs)


if __name__ == "__main__":
    unittest.main()
