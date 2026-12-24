"""v0.26.4 regression tests: circular-profile surface_sweep, surface_extend edge_anchors + fallback_surface_body, trim pick_points."""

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


class TestV0264TrimExtendCircularSweep(unittest.TestCase):
    def test_circular_profile_surface_sweep_with_instanced_3d_path_and_extend_anchors(self):
        features = [
            {"name": "3DSketch2-sidePartLine", "type": "3DProfileFeature", "sketch": {"is_3d": True, "counts": {"spline": 1}}},
            {
                "name": "Surface-Extrude1",
                "type": "ExtruRefSurface",
                "parent_sketch": "3DSketch2-sidePartLine",
                "surface_extrude": {"depth": 0.003, "end": "blind", "reversed": False, "direction_plane": "Front Plane"},
            },
            {
                "name": "Surface-Extend2",
                "type": "ExtendRefSurface",
                "surface_extend": {
                    "distance": 0.003,
                    "extend_linear": False,
                    "parent_surface": "Surface-Extrude1",
                    "edge_anchors": [{"mid": [-0.062753, -0.025049, -0.04383], "kind": "spline"}],
                },
            },
            {
                "name": "Surface-Sweep2",
                "type": "SweepRefSurface",
                "sweep": {
                    "is_surface": True,
                    "circular_profile": True,
                    "circular_diameter": 0.03,
                    "path_sketch": "3DSketch2-sidePartLine<5>",
                },
            },
        ]
        sketches = {
            "3DSketch2-sidePartLine": {
                "sketch": {
                    "is_3d": True,
                    "segments": [{"kind": "spline", "points": [0, 0, 0, 0.01, 0.01, 0.01, 0.02, 0, 0.02]}],
                }
            }
        }
        ir = thin_ir_mapper.map_thin_graph({"features": features}, lambda name: sketches[name])
        self.assertEqual(ir_schema.validate(ir), [])
        n_ext = ir["nodes"][2]
        n_sw = ir["nodes"][3]
        self.assertEqual(n_ext["type"], "surface_extend")
        self.assertEqual(n_ext["edge_anchors"], [{"near": [-0.062753, -0.025049, -0.04383], "kind": "spline"}])
        self.assertEqual(n_sw["type"], "surface_sweep")
        self.assertTrue(n_sw["circular_profile"])
        self.assertAlmostEqual(n_sw["circular_diameter"], 0.03, places=6)
        self.assertEqual(n_sw["path"], "n1")

        ext_ops = lowering.lower_surface_extend(
            n_ext,
            surface_body_name="直纹曲面1",
            fallback_surface_body="曲面-拉伸1",
            edge_indices=[4],
        )
        self.assertEqual(ext_ops[0].params["fallback_surface_body"], "曲面-拉伸1")
        self.assertEqual(json.loads(ext_ops[0].params["edge_indices"]), [4])

        sw_ops = lowering.lower_surface_sweep(n_sw, None, "3D草图1")
        self.assertTrue(sw_ops[0].params["circular_profile"])
        self.assertAlmostEqual(sw_ops[0].params["circular_diameter"], 0.03, places=6)
        self.assertEqual(sw_ops[0].params["path_sketch"], "3D草图1")
        self.assertNotIn("sketch_name", sw_ops[0].params)

    def test_csharp_v0264_hooks_present(self):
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
        self.assertIn("InsertSweepSurface3", surface_cs)
        self.assertIn("fallback_surface_body", surface_cs)
        self.assertIn("extDef.Items", analyze_cs)
        self.assertIn("parent_fallback_pick_points", analyze_cs)


if __name__ == "__main__":
    unittest.main()
