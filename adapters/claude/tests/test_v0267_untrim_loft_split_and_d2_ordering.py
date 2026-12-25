"""v0.26.7 unit tests: absorbed 3D sketch mapping, sketch-over-trim_plane priority,
disconnected multi-line surface loft splitting, D2 monotonic ordering & colocated 3D sketch
preference, and C# invariants for untrim history & D2-as-D1 loft fallback.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "adapters" / "claude") not in sys.path:
    sys.path.insert(0, str(ROOT / "adapters" / "claude"))

from adapters.claude import thin_ir_mapper
from compiler.solidworks.pycompiler import ir_schema


class TestV0267UntrimLoftSplitAndD2Ordering(unittest.TestCase):
    def test_absorbed_profile_feature_with_is_3d_maps_to_sketch_3d(self):
        feats = [
            {
                "name": "3DSketch18<8>",
                "type": "ProfileFeature",
                "sketch": {"is_3d": True, "counts": {"spline": 1}},
            },
            {
                "name": "3DSketch19",
                "type": "3DProfileFeature",
                "sketch": {"is_3d": True, "counts": {"spline": 1}},
            },
            {
                "name": "Boundary-Surface11",
                "type": "NetBlend",
                "surface_boundary": {
                    "d1_curves": ["3DSketch18<8>", "3DSketch19"],
                },
            },
        ]
        sketches = {
            "3DSketch18<8>": {
                "name": "3DSketch18<8>",
                "sketch": {
                    "is_3d": True,
                    "counts": {"spline": 1},
                    "segments": [{"kind": "spline", "points": [0, 0, 0, 0.01, 0, 0.01, 0.02, 0, 0.02], "construction": False}],
                },
            },
            "3DSketch19": {
                "name": "3DSketch19",
                "sketch": {
                    "is_3d": True,
                    "counts": {"spline": 1},
                    "segments": [{"kind": "spline", "points": [0, 0.02, 0, 0.01, 0.02, 0.01, 0.02, 0.02, 0.02], "construction": False}],
                },
            },
        }
        res = thin_ir_mapper.build_auto_ir({"features": feats}, lambda nm: sketches.get(nm), ir_schema.validate)
        self.assertIsNotNone(res)
        nodes = (res.get("graph") or {}).get("nodes") or []
        self.assertEqual(len(nodes), 3)
        self.assertEqual(nodes[0]["type"], "sketch_3d")
        self.assertEqual(nodes[1]["type"], "sketch_3d")
        self.assertEqual(nodes[2]["type"], "surface_boundary")

    def test_trim_surface_prefers_sketch_tool_over_trim_plane(self):
        feat = {
            "name": "Surface-Trim9",
            "type": "TrimRefSurface",
            "trim_surface": {
                "trim_type": "standard",
                "trim_tools": ["Sketch167-outerTrim"],
                "trim_plane": {
                    "origin": [0.0, 0.0, 0.0],
                    "xdir": [0.0, 0.0, 1.0],
                    "ydir": [-0.7071, -0.7071, 0.0],
                },
                "pick_points": [[-0.058, -0.06, 0.009]],
            },
        }
        node = thin_ir_mapper._trim_surface_node(
            feat,
            feat["trim_surface"],
            {},
            lambda nm: "n122" if nm == "Sketch167-outerTrim" else None,
        )
        self.assertEqual(node["trim_tool"], "n122")
        self.assertNotIn("trim_plane", node)

    def test_surface_loft_splits_disconnected_multiline_3d_sketch(self):
        nodes = [
            {
                "id": "n1",
                "type": "sketch_3d",
                "profile": [
                    {"kind": "line", "x1": 0.0, "y1": 0.0, "z1": 0.0, "x2": 0.0, "y2": 0.002, "z2": 0.0},
                    {"kind": "line", "x1": 0.01, "y1": 0.0, "z1": 0.0, "x2": 0.01, "y2": 0.002, "z2": 0.0},
                    {"kind": "line", "x1": 0.02, "y1": 0.0, "z1": 0.0, "x2": 0.02, "y2": 0.002, "z2": 0.0},
                ],
            },
            {
                "id": "n2",
                "type": "sketch_3d",
                "profile": [
                    {"kind": "spline", "points": [0.0, 0.0, 0.0, 0.01, 0.0, 0.0, 0.02, 0.0, 0.0]},
                ],
            },
        ]
        feat = {"name": "Surface-Loft20-helper", "type": "BlendRefSurface"}
        block = {"is_surface": True, "parent_curves": ["3DSketch97", "3DSketch25"]}
        lookup = {"3DSketch97": "n1", "3DSketch25": "n2"}
        loft_node = thin_ir_mapper._surface_loft_node(feat, block, lambda nm: lookup.get(nm), nodes=nodes)
        self.assertEqual(loft_node["type"], "surface_boundary")
        self.assertEqual(loft_node["profiles"], ["n3", "n4", "n5"])
        self.assertEqual(loft_node["direction2_curves"], ["n2"])
        self.assertEqual(len(nodes), 5)

    def test_compiler_and_csharp_v0267_invariants(self):
        compiler_py = (ROOT / "compiler/solidworks/pycompiler/compiler.py").read_text(encoding="utf-8")
        surface_cs = (
            ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")

        self.assertIn("_d2_centroid_3d", compiler_py)
        self.assertIn("sk3_direct", compiler_py)
        self.assertIn("selectSwappedD2AsD1", surface_cs)
        self.assertIn("InsertLoftRefSurface2(false, true, false, 1.0, 0, 0)", surface_cs)
        self.assertIn("body renamed in-place by Trim/Split/Extend/Knit", surface_cs)


if __name__ == "__main__":
    unittest.main()
