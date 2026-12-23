"""Offline unit & contract tests for v0.16.1 7-item field feedback quality hardening."""
from __future__ import annotations

import json
import os
import sys
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "compiler", "solidworks"))

from pycompiler import ir_schema, lowering  # noqa: E402


class TestV0161QualityHardening(unittest.TestCase):
    def test_p0_1_2_3_csharp_contracts(self):
        with open(os.path.join(REPO, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"), encoding="utf-8") as f:
            analyze_cs = f.read()
        with open(os.path.join(REPO, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Surface.cs"), encoding="utf-8") as f:
            surface_cs = f.read()
        with open(os.path.join(REPO, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs"), encoding="utf-8") as f:
            features_cs = f.read()
        # P0-1: sheet-body fallback on pure-surface parts
        self.assertIn("object[] countBodies = bodyCount > 0 ? bodies : sheetBodies;", analyze_cs)
        self.assertGreaterEqual(analyze_cs.count("swBodyType_e.swSheetBody"), 7)
        self.assertIn("Match ReadEdges sheet-body fallback", features_cs)
        # P0-2: boundary fallback fail-closed + 0-based GetCurvesCount(0)/(1)
        self.assertIn("isValidNewBoundaryFeat(afterLoft)", surface_cs)
        self.assertIn("ProfileFeature", surface_cs)
        self.assertIn("bdDef.GetCurvesCount(0)", analyze_cs)
        self.assertIn("bdDef.GetCurvesCount(1)", analyze_cs)
        # P0-3: extend_linear == 0 (Linear)
        self.assertIn('["extend_linear"] = extDef.Type == 0', analyze_cs)

    def test_p0_4_upgrade_script_exe_hash_fail_closed(self):
        with open(os.path.join(REPO, "scripts", "upgrade_mechdog.ps1"), encoding="utf-8") as f:
            ps1 = f.read()
        self.assertIn('"MCP_Solidworks_Mechdog.exe"', ps1)
        self.assertIn("fail-closed", ps1)

    def test_p1_5_split_line_silhouette_ir_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.05},
                {"id": "sl1", "type": "split_line", "split_type": "silhouette", "plane": "top", "face_indices": [0]},
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        op = lowering.lower_split_line(graph["nodes"][1], plane_name="Top Plane")[0]
        self.assertEqual(op.params["split_type"], "silhouette")
        self.assertEqual(op.params["plane"], "Top Plane")

    def test_p2_7_feature_types_docs_complete(self):
        with open(os.path.join(REPO, "cad-planner", "contracts", "feature-graph.schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        ft = schema["feature_types"]
        for expected in (
            "surface_offset", "surface_extend", "surface_fill", "surface_boundary",
            "delete_face", "surface_cut", "split_line", "move_face", "var_fillet",
            "projected_curve", "intersection_curve", "ruled_surface", "dome", "delete_body",
        ):
            self.assertIn(expected, ft, f"Missing feature_types doc for {expected}")


if __name__ == "__main__":
    unittest.main()
