"""v0.9.10 unit tests: 3D point+axis HoleWzd full stack and direct_edge_coords fast path."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.lowering import lower_fillet, lower_hole_3d, lower_hole_on_plane  # noqa: E402
import thin_ir_mapper  # noqa: E402


class TestV0910Hole3DDirectEdges(unittest.TestCase):
    def test_ir_schema_accepts_3d_and_2d_planar_hole(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "document_type": "part",
            "units": "meters",
            "direct_edge_coords": True,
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
                    "end": "blind",
                    "depth": 0.1,
                },
                {
                    "id": "h1",
                    "type": "hole",
                    "point": [-1.37, -2.353, 0.153821429],
                    "axis": [1.0, 0.0, 0.0],
                    "diameter": 0.115,
                    "through": True,
                },
                {
                    "id": "h2",
                    "type": "hole",
                    "on": {"datum": "front", "offset": 0.05},
                    "center": [0.01, -0.02],
                    "diameter": 0.012,
                    "depth": 0.03,
                },
            ],
        }
        self.assertEqual(validate(graph), [])

    def test_lower_hole_3d_principal_axis_projects_correctly(self):
        ops = lower_hole_3d(
            {
                "id": "h1",
                "type": "hole",
                "point": [-1.37, -2.353, 0.153821429],
                "axis": [1.0, 0.0, 0.0],
                "diameter": 0.115,
                "through": True,
            },
            principal_datum="right",
        )
        self.assertEqual([op.tool for op in ops], ["create_sketch", "add_sketch_entity", "extrude_feature"])
        self.assertEqual(ops[0].params["plane"], "Right Plane")
        self.assertAlmostEqual(ops[1].params["cx"], -0.153821429, places=7)
        self.assertAlmostEqual(ops[1].params["cy"], -2.353, places=7)
        self.assertAlmostEqual(ops[1].params["radius"], 0.0575, places=7)
        self.assertTrue(ops[2].params["through_all_both"])

    def test_lower_hole_on_plane_blind(self):
        ops = lower_hole_on_plane(
            {
                "id": "h2",
                "type": "hole",
                "on": {"datum": "front"},
                "center": [0.01, -0.02],
                "diameter": 0.012,
                "depth": 0.03,
            }
        )
        self.assertEqual([op.tool for op in ops], ["create_sketch", "add_sketch_entity", "extrude_feature"])
        self.assertEqual(ops[2].params["depth"], 0.03)

    def test_thin_ir_hole_wizard_3d_with_axis_maps_cleanly(self):
        hw_3d = {
            "hole_type": "hole",
            "diameter": 0.115,
            "through_all": True,
            "placement_is_3d": True,
            "placement_sketch": "3DSketch4",
            "points": [[-1.37, -2.353, 0.153821429]],
            "axis": [1.0, 0.0, 0.0],
        }
        node = thin_ir_mapper._hole_wizard_node({"name": "Ø25.0mm Dowel Hole1", "type": "HoleWzd"}, hw_3d)
        self.assertEqual(node["type"], "hole")
        self.assertEqual(node["point"], [-1.37, -2.353, 0.153821429])
        self.assertEqual(node["axis"], [1.0, 0.0, 0.0])
        self.assertEqual(node["diameter"], 0.115)
        self.assertTrue(node["through"])

    def test_lower_fillet_direct_edges(self):
        ops = lower_fillet(
            {"id": "f1", "type": "fillet", "radius": 0.005},
            direct_edges=[{"ex": 0.01, "ey": 0.0, "ez": 0.02}, {"ex": 0.02, "ey": 0.01, "ez": 0.0}],
        )
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "add_edge_feature")
        self.assertEqual(
            json.loads(ops[0].params["edges_json"]),
            [{"ex": 0.01, "ey": 0.0, "ez": 0.02}, {"ex": 0.02, "ey": 0.01, "ez": 0.0}],
        )


if __name__ == "__main__":
    unittest.main()
