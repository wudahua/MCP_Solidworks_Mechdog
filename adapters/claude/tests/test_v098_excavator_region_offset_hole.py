"""v0.9.8 unit tests: region_anchors, offset_reverse/translate_surface, and HoleWzd auto-IR mapping."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.lowering import lower_extrude  # noqa: E402
import thin_ir_mapper  # noqa: E402
import server  # noqa: E402


class TestV098ExcavatorRegionOffsetHole(unittest.TestCase):
    def test_ir_schema_and_lowering_region_anchors_and_offset_reverse(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "document_type": "part",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.1}],
                },
                {
                    "id": "b1",
                    "type": "extrude",
                    "sketch": "s1",
                    "operation": "boss",
                    "end": "offset_from_surface",
                    "up_to": {"face": {"near": [0.0, 0.0, -0.05]}},
                    "offset_distance": 0.15,
                    "offset_reverse": True,
                    "translate_surface": True,
                    "region_anchors": [
                        {"center": [0.01, 0.02, 0.0], "edge_count": 4, "perimeter": 0.12}
                    ],
                },
            ],
        }
        errs = validate(graph)
        self.assertEqual(errs, [], errs)

        ops = lower_extrude(graph["nodes"][1], up_to_face_index=3)
        self.assertEqual(len(ops), 1)
        p = ops[0].params
        self.assertTrue(p.get("offset_from_surface"))
        self.assertTrue(p.get("offset_reverse"))
        self.assertTrue(p.get("translate_surface"))
        self.assertEqual(p.get("depth"), 0.15)
        anchors = json.loads(p["region_indices"])
        self.assertEqual(anchors[0]["center"], [0.01, 0.02, 0.0])

    def test_thin_ir_extrude_prefers_region_anchors_and_forwards_offset_reverse(self):
        block = {
            "operation": "boss",
            "end": "offset_from_surface",
            "offset_distance": 0.15,
            "offset_reverse": True,
            "up_to_face": {"near": [-1.6275, 0.32875, -0.0875], "normal": [0.0, 0.0, -1.0]},
            "region_indices": [0, 1, 2],
            "region_anchors": [{"center": [1.86, 2.0, -0.0225], "edge_count": 4, "perimeter": 0.25}],
        }
        node = thin_ir_mapper._extrude_node({"name": "Boss-Extrude9"}, block)
        self.assertTrue(node.get("offset_reverse"))
        self.assertIn("region_anchors", node)
        self.assertNotIn("region_indices", node)

    def test_thin_ir_hole_wizard_2d_maps_and_3d_fails_closed(self):
        hw_2d = {
            "hole_type": "hole",
            "diameter": 0.01,
            "through_all": True,
            "placement_is_3d": False,
            "placement_plane": {
                "ref": "Front Plane",
                "offset": 0.02,
                "frame": {"origin": [0.0, 0.0, 0.02], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
            },
            "points": [[0.015, -0.005, 0.02]],
        }
        node = thin_ir_mapper._hole_wizard_node({"name": "Hole1", "type": "HoleWzd"}, hw_2d)
        self.assertEqual(node["type"], "hole")
        self.assertEqual(node["diameter"], 0.01)
        self.assertEqual(node["center"], [0.015, -0.005])
        self.assertTrue(node["through"])
        self.assertEqual(node["on"], {"datum": "front", "offset": 0.02})

        hw_3d = {
            "hole_type": "hole",
            "diameter": 0.115,
            "depth": 3.32,
            "placement_is_3d": True,
            "placement_sketch": "3DSketch4",
            "points": [[0.0, 0.0, 0.0]],
        }
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._hole_wizard_node({"name": "Dowel Hole1", "type": "HoleWzd"}, hw_3d)
        self.assertEqual(ctx.exception.reason, "RESOLVER_GAP")
        self.assertIn("3DProfileFeature", str(ctx.exception))

    def test_server_extrude_feature_forwards_offset_reverse_and_translate_surface(self):
        captured = []

        def fake_call(tool, params, **_kw):
            captured.append((tool, params))
            return {"success": True, "message": "ok", "data": {}}

        with patch.object(server, "_call", side_effect=fake_call):
            server.extrude_feature(
                feature_type="boss",
                depth=0.15,
                up_to_face_index=2,
                offset_from_surface=True,
                offset_reverse=True,
                translate_surface=True,
            )

        self.assertEqual(captured[0][0], "extrude_feature")
        self.assertTrue(captured[0][1]["offset_reverse"])
        self.assertTrue(captured[0][1]["translate_surface"])


if __name__ == "__main__":
    unittest.main()
