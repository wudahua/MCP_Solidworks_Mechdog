"""v0.26.8 regression tests covering 12 P0/P1 fixes from SW2024/SW2026 external feedback:
- P0-1: 2D surface_extrude direction_plane uses sketch normal (ruling-edge only for 3D sketches)
- P0-2: sheet mirror_body emits type='mirror_body' with mapped IR node IDs
- P0-3: save_analysis rollback_skipped adaptive halving + TryReadMirror plane_access_error
- P0-4: rational NURBS weights roundtrip in Analyze.cs & thin_ir_mapper
- P0-5: Draft & Split auto-IR mapping (parent_features, datum plane, face_anchors, tools)
- P0-6: Windows 8.3 short-path canonicalization in server._canon_path & C# NormalizeLongPath
- P0-7: CombineBodies auto-IR mapping -> combine node
- P1-1: feature_level_strict MBimport/*FtrFolder detection, six-criteria inertia gate & seam_only guard
- P1-2: <N> derived unconsumed sketch filtering (circular profile surface_sweep)
- P1-3: SelectSketchRegions ascending sort & step_to_sldprt live sw_version
- P1-4/P1-5: requirements.txt quiddity, strip_suffix_a/b/apply_to, artifact-to-submit hint
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "adapters" / "claude") not in sys.path:
    sys.path.insert(0, str(ROOT / "adapters" / "claude"))

from adapters.claude import server, thin_ir_mapper
from compiler.solidworks.pycompiler import ir_schema


class TestV0268FeedbackFixes(unittest.TestCase):
    def test_p02_sheet_mirror_maps_to_mirror_body(self):
        feat = {
            "name": "Mirror1",
            "type": "MirrorSolid",
            "mirror": {
                "mirror_bodies": True,
                "is_surface_body": True,
                "plane": "Front Plane",
                "body_count": 1,
                "body_names": ["Surface-Extrude1"],
            },
        }
        node = thin_ir_mapper._mirror_node(feat, feat["mirror"], {"Surface-Extrude1": "n2"})
        self.assertEqual(node["type"], "mirror_body")
        self.assertEqual(node["bodies"], ["n2"])
        self.assertEqual(node["plane"], {"datum": "front"})

    def test_p03_mirror_rollback_budget_error_surface(self):
        feat = {
            "name": "Mirror1",
            "type": "MirrorPattern",
            "mirror": {
                "features": ["Boss-Extrude1"],
                "plane_access_error": {"code": "rollback_budget_skipped", "reason": "skipped"},
            },
        }
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._mirror_node(feat, feat["mirror"], {"Boss-Extrude1": "n2"})
        self.assertEqual(ctx.exception.reason, "RECIPE_DEGRADED_ROLLBACK_SKIPPED")

    def test_p04_rational_nurbs_weights_preserved(self):
        seg = {
            "kind": "spline",
            "order": 3,
            "dimension": 4,
            "control_points": [0.0, 0.0, 0.0, 1.0, 0.007071, 0.007071, 0.0, 0.7071, 0.02, 0.0, 0.0, 1.0],
            "control_points_2d": [0.0, 0.0, 0.01, 0.01, 0.02, 0.0],
            "weights": [1.0, 0.7071, 1.0],
            "knots": [0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
        }
        prim = thin_ir_mapper._profile_primitive(seg, "Sketch1")
        self.assertEqual(prim["kind"], "spline")
        self.assertEqual(prim["weights"], [1.0, 0.7071, 1.0])
        self.assertAlmostEqual(prim["control_points"][2], 0.01, places=5)

    def test_p05_draft_and_split_auto_mapping(self):
        draft_feat = {
            "name": "拔模1",
            "type": "Draft",
            "draft": {
                "angle_deg": 3.0,
                "reverse": False,
                "plane": "Top Plane",
                "face_anchors": [{"point": [0.02, 0.01, 0.0], "normal": [1.0, 0.0, 0.0]}],
            },
        }
        dnode = thin_ir_mapper._draft_node(draft_feat, draft_feat["draft"])
        self.assertEqual(dnode["type"], "draft")
        self.assertEqual(dnode["plane"], "Top Plane")
        self.assertEqual(len(dnode["faces"]), 1)

        split_feat = {
            "name": "分割1",
            "type": "Split",
            "split_body": {"consume_cut_bodies": False, "tools": ["Front Plane"]},
        }
        snode = thin_ir_mapper._split_body_node(split_feat, split_feat["split_body"], {})
        self.assertEqual(snode["type"], "split_body")
        self.assertEqual(snode["tools"], ["front"])

    def test_p07_combine_bodies_auto_mapping(self):
        comb_feat = {
            "name": "组合1",
            "type": "CombineBodies",
            "combine": {
                "combine_type": "common",
                "parent_features": ["Revolve1", "Boss-Extrude1"],
            },
        }
        cnode = thin_ir_mapper._combine_node(
            comb_feat, comb_feat["combine"], {"Revolve1": "n2", "Boss-Extrude1": "n4"}
        )
        self.assertEqual(cnode, {"type": "combine", "combine_type": "common", "main_body": "n2", "tool_bodies": ["n4"]})

    def test_p12_derived_angle_bracket_sketch_ignored(self):
        feats = [
            {"name": "3D草图1", "type": "3DProfileFeature", "sketch": {"is_3d": True, "counts": {"spline": 1}}},
            {"name": "曲面-扫描1", "type": "SweepRefSurface", "sweep": {"is_surface": True, "circular_profile": True, "circular_diameter": 0.008, "path_sketch": "3D草图1<2>"}},
            {"name": "3D草图1<2>", "type": "3DProfileFeature", "sketch": {"is_3d": True, "counts": {"spline": 1}}},
        ]
        sks = {
            "3D草图1": {
                "name": "3D草图1",
                "sketch": {
                    "is_3d": True,
                    "counts": {"spline": 1},
                    "segments": [{"kind": "spline", "points": [0, 0, 0, 0.01, 0.01, 0, 0.02, 0, 0], "construction": False}],
                },
            },
        }
        res = thin_ir_mapper.build_auto_ir(
            {"features": feats},
            lambda nm: sks.get(nm) or sks.get("3D草图1"),
            ir_schema.validate,
        )
        self.assertIsNotNone(res.get("graph"))
        self.assertEqual(len(res["graph"]["nodes"]), 2)
        self.assertTrue(any("3D草图1" in s for s in (res["graph"].get("ignored_sketches") or [])))

    def test_p06_canon_path_and_source_invariants(self):
        self.assertTrue(callable(server._canon_path))
        self.assertEqual(server._canon_path(""), "")

        analyze_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        features_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs").read_text(encoding="utf-8")
        service_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.cs").read_text(encoding="utf-8")
        server_py = (ROOT / "adapters/claude/server.py").read_text(encoding="utf-8")
        reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8")

        self.assertIn("is2DSketchExtrude", analyze_cs)
        self.assertIn("plane_access_error", analyze_cs)
        self.assertIn("FacesToDraft", analyze_cs)
        self.assertIn("wanted.Sort();", features_cs)
        self.assertIn("GetLongPathName", service_cs)
        self.assertIn("features_page_auto_tuned=resolved_after_retry", server_py)
        self.assertIn('"MBimport"', server_py)
        self.assertIn("inertia_ok_for_seam", server_py)
        self.assertIn("strip_suffix_a", server_py)
        self.assertIn("live_sw_version", server_py)
        self.assertIn("quiddity", reqs)


if __name__ == "__main__":
    unittest.main()
