"""v0.26.5 unit tests: Intersection Split Line, non-planar face/edge resolvers,
spatial profile ordering, chained knit/delete_body history tracking, and colocated 3D sketch fallback.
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
from compiler.solidworks.pycompiler import ir_schema, lowering, resolver, compiler


class TestV0265IntersectionSplitAndChainedKnit(unittest.TestCase):
    def test_split_line_intersection_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0}],
                },
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.05},
                {
                    "id": "n3",
                    "type": "split_line",
                    "split_type": "intersection",
                    "split_tools": ["n2"],
                    "faces": [{"near": [0.05, 0.0, 0.025]}],
                },
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"unexpected schema errors: {errs}")

        step = lowering.lower_split_line(
            {**graph["nodes"][2], "face_indices": [0, 1, 3]},
            None,
            split_tools=["曲面-延伸5"],
        )[0]
        tool_name, params = step[0], step[1]
        self.assertEqual(tool_name, "surface_finish_feature")
        self.assertEqual(params["operation"], "split_line")
        self.assertEqual(params["split_type"], "intersection")
        self.assertEqual(json.loads(params["split_tools"]), ["曲面-延伸5"])
        self.assertEqual(json.loads(params["face_indices"]), [0, 1, 3])

    def test_thin_ir_mapper_split_line_intersection(self):
        feat = {
            "name": "Split Line1",
            "type": "SplitLine",
            "split_line": {
                "split_type": "intersection",
                "split_tools": ["Surface-Extend6"],
                "face_anchors": [
                    {"point": [-0.047, -0.009, -0.035]},
                    {"point": [-0.070, -0.017, -0.023]},
                ],
            },
        }
        node = thin_ir_mapper._split_line_node(
            feat,
            feat["split_line"],
            lambda _n: None,
            feature_name_to_id={"Surface-Extend6": "n45"},
        )
        self.assertEqual(node["type"], "split_line")
        self.assertEqual(node["split_type"], "intersection")
        self.assertEqual(node["split_tools"], ["n45"])
        self.assertEqual(len(node["faces"]), 2)

    def test_non_planar_bspline_face_resolver_and_freeform_edge_fallback(self):
        orig_payload = resolver._analyze_payload
        try:
            def _fake_payload(_port, _sv, scope, _nid, _step):
                if scope == "faces":
                    return {
                        "faces": [
                            {"i": 0, "planar": False, "surface_kind": "bspline", "point": [-0.0477, -0.0094, -0.0358]},
                            {"i": 1, "planar": False, "surface_kind": "bspline", "point": [-0.0703, -0.0171, -0.0233]},
                        ]
                    }
                if scope == "edges":
                    return {
                        "edges": [
                            {"i": 0, "kind": "other", "mid": [-0.053765, -0.009597, -0.035157], "length": 0.02279},
                            {"i": 1, "kind": "line", "mid": [-0.062, -0.01265, -0.03], "length": 0.06},
                        ]
                    }
                return {}

            resolver._analyze_payload = _fake_payload
            idx, rec = resolver.resolve_face_by_anchor(None, 0, {"near": [-0.047664, -0.0093, -0.034656]})
            self.assertEqual(idx, 0)
            self.assertEqual(rec["face_index"], 0)

            eidx, erec = resolver.resolve_edges_by_anchor(
                None, 0, [{"near": [-0.053744, -0.009712, -0.03514], "kind": "spline"}]
            )
            self.assertEqual(eidx, [0])
            snaps = erec.get("snaps") if isinstance(erec, dict) else erec
            self.assertTrue(snaps and snaps[0]["disambiguated_by"] == "freeform_edge_midpoint_fallback")
        finally:
            resolver._analyze_payload = orig_payload

    def test_surface_boundary_spatial_profile_reordering(self):
        node_defs = {
            "n50": {"type": "sketch_3d", "profile": [{"kind": "spline", "points": [0, 0, -0.046, 0, 0, -0.044]}]},
            "n51": {
                "type": "sketch",
                "frame": {"origin": [0, 0, -0.025], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.01, "y2": 0}],
            },
            "n52": {
                "type": "sketch",
                "frame": {"origin": [0, 0, -0.036], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.01, "y2": 0}],
            },
            "n53": {
                "type": "sketch",
                "frame": {"origin": [0, 0, -0.010], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.01, "y2": 0}],
            },
        }
        node = {"id": "n54", "type": "surface_boundary", "profiles": ["n50", "n51", "n52", "n53"]}
        nf = {"n50": "3D草图6", "n51": "草图31", "n52": "草图34", "n53": "草图37"}
        steps = compiler._plan_node(None, node, 0, nf, node_defs=node_defs)
        self.assertEqual(json.loads(steps[0][1]["profiles"]), ["3D草图6", "草图34", "草图31", "草图37"])

    def test_csharp_v0265_hooks_present(self):
        surf_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        analyze_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("InsertSplitLineIntersect", surf_cs)
        self.assertIn("(32, 16)", surf_cs)
        self.assertIn("sb.GetFeatures()", surf_cs)
        self.assertIn("b2.GetFeatures()", surf_cs)
        self.assertIn("dir2EdgeIdx.Count > 0", surf_cs)
        self.assertIn("SplitTools", analyze_cs)


if __name__ == "__main__":
    unittest.main()
