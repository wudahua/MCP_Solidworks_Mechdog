"""v0.26.2 regression tests: 3D-sketch surface_extrude (direction_plane + draft + sketch_name) & allow_unconsumed_sketches."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "compiler" / "solidworks"))

import thin_ir_mapper
from pycompiler import ir_schema, lowering


class TestV0262ThreeDSurfaceExtrude(unittest.TestCase):
    def test_3d_sketch_surface_extrude_maps_validates_and_lowers(self):
        features = [
            {"name": "LayoutSketch", "type": "ProfileFeature", "sketch": {"counts": {"line": 1}}},
            {"name": "3DSketch2-sidePartLine", "type": "3DProfileFeature", "sketch": {"is_3d": True, "counts": {"spline": 1}}},
            {
                "name": "Surface-Extrude1-sideDraftControl",
                "type": "ExtruRefSurface",
                "parent_sketch": "3DSketch2-sidePartLine",
                "surface_extrude": {
                    "depth": 0.003,
                    "end": "blind",
                    "reversed": False,
                    "mid_plane": False,
                    "cap_end": False,
                    "draft_angle_deg": 2.0,
                    "draft_outward": True,
                    "direction_plane": "Front Plane",
                },
            },
        ]

        sketches = {
            "3DSketch2-sidePartLine": {
                "sketch": {
                    "is_3d": True,
                    "segments": [
                        {
                            "kind": "spline",
                            "construction": False,
                            "points": [-0.0628, -0.02355, -0.043854, -0.076623, -0.024526, -0.009519, -0.0771, -0.0513, 0.03075],
                        }
                    ],
                }
            }
        }

        # Default strict mode rejects unconsumed LayoutSketch
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError):
            thin_ir_mapper.map_thin_graph({"features": features}, lambda name: sketches[name])

        # allow_unconsumed_sketches=True succeeds and preserves 3D sketch + direction_plane + draft
        ir = thin_ir_mapper.map_thin_graph(
            {"features": features},
            lambda name: sketches[name],
            allow_unconsumed_sketches=True,
        )
        self.assertEqual(ir_schema.validate(ir), [])
        n1, n2 = ir["nodes"]
        self.assertEqual(n1["type"], "sketch_3d")
        self.assertEqual(n2["type"], "surface_extrude")
        self.assertEqual(n2["sketch"], "n1")
        self.assertEqual(n2["direction_plane"], "front")
        self.assertEqual(n2["draft_angle_deg"], 2.0)
        self.assertTrue(n2["draft_outward"])

        ops = lowering.lower_surface_extrude(n2, sketch_name="3D草图1")
        self.assertEqual(len(ops), 1)
        p = ops[0].params
        self.assertEqual(p["sketch_name"], "3D草图1")
        self.assertEqual(p["direction_plane"], "Front Plane")
        self.assertEqual(p["draft_angle_deg"], 2.0)
        self.assertTrue(p["draft_outward"])

    def test_csharp_surface_extrude_supports_direction_plane_and_draft(self):
        cs = (
            ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("direction_plane", cs)
        self.assertIn("SelectPlaneFlexible(modelDoc, directionPlane, true, 16)", cs)
        self.assertIn("draft_angle_deg", cs)
        self.assertIn("draft_outward", cs)


if __name__ == "__main__":
    unittest.main()
