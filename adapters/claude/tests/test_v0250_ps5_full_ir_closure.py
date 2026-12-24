"""v0.25.0 offline unit tests (PS5 DualSense 100% IR vocabulary closure):
1. IR schema + lowering + compiler support for split_body, untrim_surface, draft.
2. thin_ir_mapper node builders for PlanarSurface, UnTrimRefSurf, Draft, Split, MoveCopyBody, CirPattern.
3. build_partial_ir_skeleton achieves 100% coverage across all 6 newly closed native SW feature types.
4. C# surface_finish_feature wires InsertUntrimSurface & InsertMultiFaceDraft.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "compiler" / "solidworks"))

import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema, lowering  # noqa: E402


class TestV0250PS5FullIrClosure(unittest.TestCase):
    def test_ir_schema_validates_split_body_untrim_surface_and_draft(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02},
                {"id": "d1", "type": "draft", "plane": "top", "angle_deg": 5.0, "face_indices": [1, 2]},
                {"id": "sp1", "type": "split_body", "tools": ["right"], "consume_cut_bodies": False},
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.05, "height": 0.05}]},
                {"id": "p1", "type": "surface_planar", "sketch": "sk1"},
                {"id": "u1", "type": "untrim_surface", "surface": "p1", "distance": 0.002, "merge_result": True},
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"Unexpected IR validation errors: {errs}")

    def test_lowering_for_split_body_untrim_surface_and_draft(self):
        ops_sp = lowering.lower_split_body({"tools": ["right"], "consume_cut_bodies": False}, ["right"])
        self.assertEqual(ops_sp[0].tool, "surface_finish_feature")
        self.assertEqual(ops_sp[0].params["operation"], "split_body")
        self.assertEqual(json.loads(ops_sp[0].params["tool_names"]), ["Right Plane"])

        ops_u = lowering.lower_untrim_surface({"distance": 0.003, "merge_result": True}, surface_name="Surface-Plane1")
        self.assertEqual(ops_u[0].params["operation"], "untrim_surface")
        self.assertEqual(ops_u[0].params["surface_body"], "Surface-Plane1")
        self.assertAlmostEqual(ops_u[0].params["distance"], 0.003)

        ops_d = lowering.lower_draft({"plane": "top", "angle_deg": 3.5, "face_indices": [1, 3], "reverse": True})
        self.assertEqual(ops_d[0].params["operation"], "draft")
        self.assertEqual(ops_d[0].params["plane"], "Top Plane")
        self.assertAlmostEqual(ops_d[0].params["angle_deg"], 3.5)
        self.assertTrue(ops_d[0].params["reverse"])

    def test_thin_ir_mapper_new_node_builders(self):
        cmap = {"Sketch1": "n1"}
        fmap = {"Surface-Knit41": "n10", "Surface-Trim1": "n11", "Plane1": "n12"}

        p_node = thin_ir_mapper._surface_planar_node({"name": "Surface-Plane1"}, {"parent_features": ["Sketch1"]}, lambda k: cmap.get(k))
        self.assertEqual(p_node, {"type": "surface_planar", "sketch": "n1"})

        u_node = thin_ir_mapper._untrim_surface_node({"name": "Surface-Untrim1"}, {"parent_features": ["Surface-Trim1"]}, fmap)
        self.assertEqual(u_node, {"type": "untrim_surface", "surface": "n11"})

        d_node = thin_ir_mapper._draft_node({"name": "Draft1"}, {"plane": "Top Plane", "angle_deg": 2.0, "face_indices": [4]})
        self.assertEqual(d_node, {"type": "draft", "plane": "Top Plane", "angle_deg": 2.0, "face_indices": [4]})

        s_node = thin_ir_mapper._split_body_node({"name": "Split1"}, {"tools": ["Plane1"], "consume_cut_bodies": True}, fmap)
        self.assertEqual(s_node, {"type": "split_body", "tools": ["n12"], "consume_cut_bodies": True})

        m_node = thin_ir_mapper._move_copy_body_node(
            {"name": "Body-Move/Copy1"},
            {"copy": True, "num_copies": 2, "transform_type": 1, "transform_xyz": [0.0, 0.0, 0.002], "bodies": ["Surface-Knit41"]},
            fmap,
        )
        self.assertEqual(m_node["type"], "move_copy_body")
        self.assertEqual(m_node["bodies"], ["n10"])
        self.assertEqual(m_node["translate"], [0.0, 0.0, 0.002])
        self.assertTrue(m_node["copy"])
        self.assertEqual(m_node["num_copies"], 2)

    def test_skeleton_full_coverage_across_all_six_ps5_types(self):
        feats = [
            {"name": "Surface-Plane1", "type": "PlanarSurface"},
            {"name": "Surface-Untrim1", "type": "UnTrimRefSurf"},
            {"name": "Split1", "type": "Split", "split_body": {"consume_cut_bodies": False}},
            {"name": "Body-Move/Copy1", "type": "MoveCopyBody", "move_copy_body": {"bodies": ["S1"]}},
            {"name": "Draft1", "type": "Draft"},
            {"name": "CirPattern1", "type": "CirPattern", "instances": 4, "equal_spacing": True, "spacing_deg": 360.0},
        ]
        skel = thin_ir_mapper.build_partial_ir_skeleton(feats)
        self.assertEqual(skel["gap_count"], 0)
        self.assertEqual(skel["status"], "FULL_COVERAGE")
        self.assertEqual(skel["coverage_pct"], 100.0)
        cats = [n["ir_category"] for n in skel["nodes"]]
        self.assertEqual(cats, ["surface_planar", "untrim_surface", "split_body", "move_copy_body", "draft", "circular_pattern"])

    def test_csharp_untrim_and_draft_wired(self):
        cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        self.assertIn('else if (operation == "untrim_surface")', cs)
        self.assertIn("InsertUntrimSurface", cs)
        self.assertIn('else if (operation == "draft")', cs)
        self.assertIn("InsertMultiFaceDraft", cs)


if __name__ == "__main__":
    unittest.main()
