"""v0.26.6 unit tests: sheet body mirror & delete_body, trim_plane RefPlane lowering,
surface_boundary pure-Python dir1_sequence & multi-spline sketch isolation,
and C# source invariants for parabola trim clamp, multi-mode SW2024 trim fallbacks,
and GetParents() BFS chained knit resolution.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "adapters" / "claude") not in sys.path:
    sys.path.insert(0, str(ROOT / "adapters" / "claude"))

from adapters.claude import thin_ir_mapper
from compiler.solidworks.pycompiler import compiler, ir_schema, lowering


class TestV0266SheetMirrorTrimAndBoundary(unittest.TestCase):
    def test_mirror_sheet_bodies_and_delete_body_schema(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "line", "x1": 0.01, "y1": 0, "x2": 0.05, "y2": 0}],
                },
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.02},
                {"id": "n3", "type": "mirror", "plane": {"datum": "right"}, "bodies": ["n2"]},
                {"id": "n4", "type": "delete_body", "bodies": ["n3"], "keep_bodies": False},
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"unexpected schema errors: {errs}")

        step = lowering.lower_mirror(graph["nodes"][2], feature_names=["曲面-拉伸1"])[0]
        self.assertEqual(step.tool, "create_pattern")
        self.assertEqual(step.params["pattern_type"], "mirror")
        self.assertEqual(json.loads(step.params["bodies_json"]), ["n2"])

    def test_thin_ir_mapper_trim_plane_and_mirror_bodies(self):
        trim_feat = {
            "name": "Surface-Trim5",
            "type": "TrimRefSurface",
            "surface_trim": {
                "mutual": False,
                "trim_tool": "Plane23",
                "trim_plane": {
                    "origin": [-0.037, -0.03, -0.046],
                    "xdir": [0.0, 1.0, 0.0],
                    "ydir": [0.0, 0.0, 1.0],
                },
                "keep_or_remove": "keep",
                "pick_points": [[-0.019, -0.031, -0.048]],
            },
        }
        node = thin_ir_mapper._trim_surface_node(
            trim_feat, trim_feat["surface_trim"], {}, lambda _n: None
        )
        self.assertEqual(node["type"], "trim_surface")
        self.assertIn("trim_plane", node)
        self.assertEqual(node["trim_plane"]["origin"], [-0.037, -0.03, -0.046])

        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.05, "y2": 0}],
                },
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.02},
                {**node, "id": "n3"},
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"unexpected trim_plane schema errors: {errs}")

    def test_surface_boundary_dir1_sequence_lowering(self):
        step = lowering.lower_surface_boundary(
            {
                "id": "n89",
                "type": "surface_boundary",
                "profiles": ["n87"],
                "profile_edges": [{"near": [-0.02, -0.03, -0.04]}],
            },
            profile_names=["草图61"],
            profile_edge_indices=[4],
            dir1_sequence=["edge:0", "sketch:0"],
        )[0]
        self.assertEqual(step.tool, "surface_feature")
        self.assertEqual(step.params["feature_type"], "boundary")
        self.assertEqual(json.loads(step.params["dir1_sequence"]), ["edge:0", "sketch:0"])

    def test_fill_placeholders_propagates_last_created_sketch(self):
        from types import SimpleNamespace
        op = SimpleNamespace(tool="surface_feature", params={"profiles": json.dumps([lowering.FROM_PREV_FEATURE])})
        filled = compiler._fill_placeholders(
            op,
            last_resp={"cadState": {"features": []}},
            node_features={"n87": "草图61"},
            nid="n89",
            ntype="surface_boundary",
            last_created_sketch="草图70",
        )
        self.assertEqual(json.loads(filled["profiles"]), ["草图70"])

    def test_csharp_v0266_invariants(self):
        analyze_cs = (
            ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        features_cs = (
            ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs"
        ).read_text(encoding="utf-8")
        surface_cs = (
            ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")

        self.assertIn("ISketchParabola", analyze_cs)
        self.assertIn("trim_plane", analyze_cs)
        self.assertIn("swSheetBody", features_cs)
        self.assertIn("dir1_sequence", surface_cs)
        self.assertIn("InsertSplitLineIntersect(1)", surface_cs)
        self.assertIn("InsertExtendSurface(false, 0, 0.002)", surface_cs)
        self.assertIn("cur.Item1.GetChildren()", surface_cs)


if __name__ == "__main__":
    unittest.main()
