"""v0.9.9 unit tests: native from_offset/from_offset_reverse, contour_count fail-closed,
mirror knit_surfaces + locale-independent [0], and fillet/chamfer edge_indices escape hatch.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.lowering import lower_extrude, lower_mirror  # noqa: E402
import thin_ir_mapper  # noqa: E402
import server  # noqa: E402


class TestV099FromOffsetMirrorEdgeIndices(unittest.TestCase):
    def test_from_offset_schema_lowering_and_mapper(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "document_type": "part",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.1}],
                },
                {
                    "id": "b1",
                    "type": "extrude",
                    "sketch": "s1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.05,
                    "from_offset": 0.46,
                    "from_offset_reverse": True,
                },
                {
                    "id": "f1",
                    "type": "fillet",
                    "radius": 0.005,
                    "edge_indices": [0, 2, 4],
                },
                {
                    "id": "m1",
                    "type": "mirror",
                    "plane": {"datum": "right"},
                    "bodies": [0],
                    "knit_surfaces": True,
                },
            ],
        }
        self.assertEqual(validate(graph), [])

        ops_e = lower_extrude(graph["nodes"][1])
        self.assertEqual(ops_e[0].params["from_offset"], 0.46)
        self.assertTrue(ops_e[0].params["from_offset_reverse"])

        ops_m = lower_mirror(graph["nodes"][3], feature_names=[])
        self.assertTrue(ops_m[0].params["knit_surfaces"])

        # Mapper emits from_offset/from_offset_reverse from from_type="offset"
        node = thin_ir_mapper._extrude_node(
            {"name": "Boss-Extrude10"},
            {
                "operation": "boss",
                "end": "blind",
                "depth": 0.05,
                "from_type": "offset",
                "from_offset": 0.46,
                "from_offset_reverse": True,
            },
        )
        self.assertEqual(node["from_offset"], 0.46)
        self.assertTrue(node["from_offset_reverse"])

    def test_contour_count_mismatch_fails_closed(self):
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._extrude_node(
                {"name": "Boss-Extrude9"},
                {
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.15,
                    "contour_count": 4,
                    "region_indices": [0, 1, 2],
                },
            )
        self.assertEqual(ctx.exception.reason, "anchor_unresolved")
        self.assertIn("contour_count=4", str(ctx.exception))

    def test_mirror_single_body_prefers_index_zero_and_forwards_knit_surfaces(self):
        node = thin_ir_mapper._mirror_node(
            {"name": "Mirror3", "type": "MirrorSolid"},
            {
                "plane": "Right Plane",
                "mirror_bodies": True,
                "body_count": 1,
                "body_names": ["Cut-Extrude22"],
                "knit_surfaces": True,
            },
            {},
        )
        self.assertEqual(node["bodies"], [0])
        self.assertTrue(node["knit_surfaces"])

    def test_server_forwards_from_offset_and_knit_surfaces(self):
        captured = []

        def fake_call(tool, params, **_kw):
            captured.append((tool, params))
            return {"success": True, "message": "ok", "data": {}}

        with patch.object(server, "_call", side_effect=fake_call):
            server.extrude_feature(
                feature_type="boss",
                depth=0.05,
                from_offset=0.46,
                from_offset_reverse=True,
            )
            server.create_pattern(
                pattern_type="mirror",
                plane="Right Plane",
                bodies_json="[0]",
                knit_surfaces=True,
            )

        self.assertEqual(captured[0][1]["from_offset"], 0.46)
        self.assertTrue(captured[0][1]["from_offset_reverse"])
        self.assertTrue(captured[1][1]["knit_surfaces"])


if __name__ == "__main__":
    unittest.main()
