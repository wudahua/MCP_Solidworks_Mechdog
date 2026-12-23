"""v0.17.5 unit tests: S1 explicit anchor_unresolved, ir_schema ANCHOR_UNRESOLVED, and crosscad_package cg/inertia/bbox_method."""
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
ADAPTER_DIR = os.path.join(REPO_ROOT, "adapters", "claude")
COMPILER_DIR = os.path.join(REPO_ROOT, "compiler", "solidworks")
for d in (ADAPTER_DIR, COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import crosscad_package
import thin_ir_mapper
from pycompiler import ir_schema


class TestV0175AnchorAndGate(unittest.TestCase):
    def test_fillet_missing_edges_emits_anchor_unresolved(self):
        node = thin_ir_mapper._fillet_node({"name": "Fillet1"}, {"radius": 0.002, "edge_count": 3})
        self.assertTrue(node.get("anchor_unresolved"))
        self.assertIn("missing_edge_anchors", node.get("anchor_unresolved_reason", ""))
        self.assertTrue(node["edges"][0].get("anchor_unresolved"))
        errs = ir_schema.validate({"schema_version": "crosscad-ir/1.0", "units": "meters", "nodes": [{"id": "n1", **node}]})
        self.assertTrue(any("ANCHOR_UNRESOLVED" in e for e in errs), errs)

    def test_fillet_unverified_zero_origin_emits_anchor_unresolved(self):
        node = thin_ir_mapper._fillet_node(
            {"name": "Fillet2"},
            {"radius": 0.002, "edges": [{"mid": [0.0, 0.0, 0.0], "kind": "line"}]},
        )
        self.assertTrue(node.get("anchor_unresolved"))
        self.assertEqual(node["edges"][0]["reason"], "zero_origin_anchor")
        # Verified origin anchor is accepted
        ok_node = thin_ir_mapper._fillet_node(
            {"name": "Fillet2"},
            {"radius": 0.002, "edges": [{"mid": [0.0, 0.0, 0.0], "kind": "line", "origin_anchor_verified": True}]},
        )
        self.assertFalse(ok_node.get("anchor_unresolved", False))
        self.assertEqual(ok_node["edges"][0]["near"], [0.0, 0.0, 0.0])

    def test_chamfer_edge_count_mismatch_emits_anchor_unresolved(self):
        node = thin_ir_mapper._chamfer_node(
            {"name": "Chamfer6"},
            {
                "distance": 0.001,
                "edge_count": 4,
                "edges": [{"mid": [0.01, 0.02, 0.03], "kind": "line"}],
            },
        )
        self.assertTrue(node.get("anchor_unresolved"))
        self.assertIn("edge_count_mismatch", node.get("anchor_unresolved_reason", ""))
        self.assertEqual(node["edges"][-1]["missing_edge_count"], 3)

    def test_crosscad_package_extracts_save_analysis_cg_nested_inertia_and_bbox_method(self):
        art = {
            "identity": {"source_hash": "cafebabe"},
            "recipe": {
                "geometry": {
                    "bodies": 1,
                    "faces": 400,
                    "edges": 800,
                    "vertices": 400,
                    "bbox_method": "extreme_point_tight",
                    "bounding_box": {"min_x": 0.0, "min_y": 0.0, "min_z": 0.0, "max_x": 0.1, "max_y": 0.2, "max_z": 0.3},
                },
                "mass_properties": {
                    "volume_m3": 0.006,
                    "surface_area_m2": 0.22,
                    "cg": {"x": 0.05, "y": 0.1, "z": 0.15},
                    "inertia_com_kg_m2": {"Ixx": 1.0, "Iyy": 2.0, "Izz": 3.0, "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0},
                },
            },
        }
        b = crosscad_package.extract_baseline_from_artifact(art)
        self.assertEqual(b["mass_properties"]["center_of_mass_m"], [0.05, 0.1, 0.15])
        self.assertEqual(b["mass_properties"]["inertia_com_kg_m2"]["Iyy"], 2.0)
        self.assertEqual(b["tight_bbox_m"]["basis"], "solidworks_GetExtremePoint_tight")


if __name__ == "__main__":
    unittest.main()
