"""Offline unit tests for v0.9.2 fixes:
1. thin_ir_mapper _extrude_node forwards region_indices
2. thin_ir_mapper _apply_extrude_from_condition shifts sketch plane for offset, parallel surface, and vertex
   (and rejects non-parallel surface honestly with RESOLVER_GAP)
3. C# static checks: TryReadFillet unions Edges/GetFaces(0)/Loops/Features (no if/else-if/else),
   ReadExtrude reads FromType/FromOffsetDistance/FromOffsetReverse/GetFromEntity/Contours/region_indices
"""

import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))

import thin_ir_mapper  # noqa: E402


class TestV092ThinIrMapper(unittest.TestCase):
    def _sketch_detail(self, offset=0.0, ref="Front Plane", xdir=None, ydir=None):
        xdir = xdir or [1.0, 0.0, 0.0]
        ydir = ydir or [0.0, 1.0, 0.0]
        return {
            "plane": {
                "ref": ref,
                "offset": offset,
                "frame": {"origin": [0.0, 0.0, offset], "xdir": xdir, "ydir": ydir},
            },
            "sketch": {
                "segments": [{"kind": "arc/circle", "cx": 0.0, "cy": 0.0, "radius": 0.02}]
            },
        }

    def test_region_indices_forwarded(self):
        feat = {"name": "Cut-Extrude4", "type": "ICE"}
        blk = {"operation": "cut", "end": "blind", "depth": 0.01, "region_indices": [5]}
        nd = thin_ir_mapper._extrude_node(feat, blk)
        self.assertEqual(nd["region_indices"], [5])

    def test_from_offset_shifts_sketch_plane_and_respects_reverse(self):
        # Forward offset (+0.02 along +Z)
        features = {"features": [
            {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segment_count": 1}},
            {"name": "Cut1", "type": "ICE", "parent_sketch": "Sketch1", "extrude": {
                "operation": "cut", "end": "blind", "depth": 0.01,
                "from_type": "offset", "from_offset": 0.02, "from_offset_reverse": False,
            }},
        ]}
        g = thin_ir_mapper.map_thin_graph(features, lambda _: self._sketch_detail(offset=0.0))
        sk = g["nodes"][0]
        self.assertAlmostEqual(sk["ref"]["offset"], 0.02)
        self.assertEqual(sk["frame"]["origin"], [0.0, 0.0, 0.02])

        # Reversed offset (-0.02 along -Z)
        features["features"][1]["extrude"]["from_offset_reverse"] = True
        g2 = thin_ir_mapper.map_thin_graph(features, lambda _: self._sketch_detail(offset=0.05))
        sk2 = g2["nodes"][0]
        self.assertAlmostEqual(sk2["ref"]["offset"], 0.03)
        self.assertEqual(sk2["frame"]["origin"], [0.0, 0.0, 0.03])

    def test_from_surface_parallel_shifts_like_wheel_cut2(self):
        # Simulates Wheel Sketch2<2> at z=0.334 starting From back face z=0.0
        features = {"features": [
            {"name": "Sketch2", "type": "ProfileFeature", "sketch": {"segment_count": 1}},
            {"name": "Cut-Extrude2", "type": "ICE", "parent_sketch": "Sketch2", "extrude": {
                "operation": "cut", "end": "blind", "depth": 0.1915, "reversed": False,
                "from_type": "surface",
                "from_plane_point": [0.0, 0.0, 0.0],
                "from_plane_normal": [0.0, 0.0, -1.0],
            }},
        ]}
        g = thin_ir_mapper.map_thin_graph(features, lambda _: self._sketch_detail(offset=0.334))
        sk = g["nodes"][0]
        self.assertAlmostEqual(sk["ref"]["offset"], 0.0)
        self.assertEqual(sk["frame"]["origin"], [0.0, 0.0, 0.0])

    def test_from_surface_non_parallel_rejected(self):
        features = {"features": [
            {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segment_count": 1}},
            {"name": "Cut1", "type": "ICE", "parent_sketch": "Sketch1", "extrude": {
                "operation": "cut", "end": "blind", "depth": 0.01,
                "from_type": "surface",
                "from_plane_point": [0.05, 0.0, 0.0],
                "from_plane_normal": [1.0, 0.0, 0.0],
            }},
        ]}
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper.map_thin_graph(features, lambda _: self._sketch_detail(offset=0.0))
        self.assertIn("non-parallel", str(ctx.exception))

    def test_from_vertex_shifts_sketch_plane(self):
        features = {"features": [
            {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segment_count": 1}},
            {"name": "Cut1", "type": "ICE", "parent_sketch": "Sketch1", "extrude": {
                "operation": "cut", "end": "blind", "depth": 0.01,
                "from_type": "vertex", "from_point": [0.1, 0.2, -0.1705],
            }},
        ]}
        g = thin_ir_mapper.map_thin_graph(features, lambda _: self._sketch_detail(offset=0.1705))
        sk = g["nodes"][0]
        self.assertAlmostEqual(sk["ref"]["offset"], -0.1705)
        self.assertEqual(sk["frame"]["origin"], [0.0, 0.0, -0.1705])


class TestV092CSharpStaticChecks(unittest.TestCase):
    def test_analyze_cs_contains_v092_extractors(self):
        path = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution",
            "Services", "SolidWorksService.Analyze.cs")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("maxFilletEdges = 512", src)
        self.assertIn("def.Features as object[]", src)
        self.assertIn("source_counts", src)
        self.assertIn("ed2.FromType", src)
        self.assertIn("ed2.FromOffsetDistance", src)
        self.assertIn("ed2.FromOffsetReverse", src)
        self.assertIn("ed2.GetFromEntity(out fe", src)
        self.assertIn("ed2.Contours as object[]", src)
        self.assertIn("sketch_region_count", src)
        self.assertIn('ej["region_indices"]', src)


if __name__ == "__main__":
    unittest.main()
