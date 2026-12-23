"""v0.18.0 unit tests: A-class freeform surface_boundary edge-anchor auto-IR mapping (R2)."""
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
ADAPTER_DIR = os.path.join(REPO_ROOT, "adapters", "claude")
COMPILER_DIR = os.path.join(REPO_ROOT, "compiler", "solidworks")
for d in (ADAPTER_DIR, COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import thin_ir_mapper
from pycompiler import ir_schema


class TestV0180FreeformRefs(unittest.TestCase):
    def test_surface_boundary_mixed_sketch_d1_and_edge_d2_maps_and_validates(self):
        # Exact Sport Glasses Boundary-Surface1 scenario: 1 D1 sketch + 1 D2 surface edge anchor
        block = {
            "d1_curves_count": 1,
            "d2_curves_count": 1,
            "d1_curves": ["Sketch2"],
            "direction2_edges": [{"mid": [0.0, 0.01, 0.017335], "kind": "arc", "length": 0.04}],
            "merge_result": True,
            "merge_tangent_faces": True,
        }
        node = thin_ir_mapper._surface_boundary_node(
            {"name": "Boundary-Surface1"},
            block,
            ensure_curve_id=lambda n: "n4" if n == "Sketch2" else None,
        )
        self.assertEqual(node["type"], "surface_boundary")
        self.assertEqual(node["profiles"], ["n4"])
        self.assertEqual(node["direction2_edges"], [{"near": [0.0, 0.01, 0.017335], "kind": "arc", "length": 0.04}])
        self.assertTrue(node["merge_result"])
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "n4", "type": "sketch", "ref": {"datum": "front"},
                 "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0}]},
                {"id": "n5", **node},
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])

    def test_surface_boundary_pure_edge_anchors_maps_and_validates(self):
        block = {
            "d1_curves_count": 2,
            "d2_curves_count": 0,
            "profile_edges": [
                {"mid": [0.025, 0.0, 0.0], "kind": "line"},
                {"mid": [0.025, 0.0, 0.03], "kind": "line"},
            ],
        }
        node = thin_ir_mapper._surface_boundary_node(
            {"name": "Boundary-Surface2"},
            block,
            ensure_curve_id=lambda _: None,
        )
        self.assertNotIn("profiles", node)
        self.assertEqual(len(node["profile_edges"]), 2)
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [{"id": "n1", **node}],
        }
        self.assertEqual(ir_schema.validate(graph), [])

    def test_surface_boundary_single_d1_without_d2_fails_closed(self):
        block = {"d1_curves_count": 1, "d2_curves_count": 0, "d1_curves": ["Sketch2"]}
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._surface_boundary_node(
                {"name": "Boundary-Bad"},
                block,
                ensure_curve_id=lambda n: "n4" if n == "Sketch2" else None,
            )
        self.assertEqual(ctx.exception.reason, "RESOLVER_GAP")


if __name__ == "__main__":
    unittest.main()
