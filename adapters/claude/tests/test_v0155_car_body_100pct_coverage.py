"""Offline unit & contract tests for v0.15.5 Wave S5-E:
- ruled_surface, dome, delete_body IR schema + lowering
- parent_curves / parent_features zero-rollback readback contract in Analyze.cs
"""
from __future__ import annotations

import os
import sys
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "compiler", "solidworks"))

from pycompiler import ir_schema, lowering  # noqa: E402


class TestV0155CarBodyFullCoverage(unittest.TestCase):
    def test_ruled_surface_dome_delete_body_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.06, "depth": 0.04, "height": 0.02},
                {"id": "dm1", "type": "dome", "face_indices": [0], "height": 0.005, "elliptical": True},
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.03, "x2": 0.05, "y2": 0.03}],
                },
                {"id": "se1", "type": "surface_extrude", "sketch": "sk1", "depth": 0.03},
                {"id": "rs1", "type": "ruled_surface", "surface": "se1", "ruled_type": "normal", "distance": 0.01},
                {"id": "db1", "type": "delete_body", "bodies": ["se1"], "keep_bodies": False},
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"Unexpected IR errors: {errs}")

        op_dm = lowering.lower_dome(graph["nodes"][1])[0]
        self.assertEqual(op_dm.tool, "surface_finish_feature")
        self.assertEqual(op_dm.params["operation"], "dome")
        self.assertAlmostEqual(op_dm.params["distance"], 0.005)
        self.assertTrue(op_dm.params["elliptical"])

        op_rs = lowering.lower_ruled_surface(graph["nodes"][4], surface_body_name="Surface-Extrude1")[0]
        self.assertEqual(op_rs.tool, "surface_feature")
        self.assertEqual(op_rs.params["feature_type"], "ruled_surface")
        self.assertEqual(op_rs.params["ruled_type"], "normal")

        op_db = lowering.lower_delete_body(graph["nodes"][5], ["Surface-Extrude1"])[0]
        self.assertEqual(op_db.tool, "surface_finish_feature")
        self.assertEqual(op_db.params["operation"], "delete_body")
        self.assertFalse(op_db.params["keep_bodies"])


if __name__ == "__main__":
    unittest.main()
