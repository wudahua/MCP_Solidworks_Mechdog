"""v0.24.0 offline unit tests (driven by 1,066-feature PlayStation 5 DualSense controller):
1. thin_ir_mapper._IGNORED_TYPES includes MeshBodyFeatureFolder & SW system folders.
2. SweepRefSurface (sweep.is_surface=True) maps to IR surface_sweep (incl. circular_profile).
3. build_partial_ir_skeleton audits mega feature trees without aborting on first gap.
4. C# TryReadPlanarUntrimDraft wired for PlanarSurface, UnTrimRefSurf, Draft.
5. save_analysis starts adaptive feature pagination at page_limit=128.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))

import thin_ir_mapper  # noqa: E402


class TestV0240LargeFreeformPS5(unittest.TestCase):
    def test_system_folders_ignored(self):
        for folder_type in ("MeshBodyFeatureFolder", "SolidBodyFolder", "SurfaceBodyFolder", "MaterialFolder"):
            self.assertIn(folder_type, thin_ir_mapper._IGNORED_TYPES)

    def test_surface_sweep_mapping_normal_and_circular(self):
        cmap = {"Prof1": "n1", "Path1": "n2", "Guide1": "n3"}
        node = thin_ir_mapper._surface_sweep_node(
            {"name": "Surface-Sweep1"},
            {"is_surface": True, "profile_sketch": "Prof1", "path_sketch": "Path1", "guide_curves": ["Guide1"]},
            lambda x: cmap.get(x),
        )
        self.assertEqual(node["type"], "surface_sweep")
        self.assertEqual(node["sketch"], "n1")
        self.assertEqual(node["path"], "n2")
        self.assertEqual(node["guide_curves"], ["n3"])

        cnode = thin_ir_mapper._surface_sweep_node(
            {"name": "Surface-Sweep2"},
            {"is_surface": True, "circular_profile": True, "circular_diameter": 0.03, "parent_curves": ["Path1"]},
            lambda x: cmap.get(x),
        )
        self.assertEqual(cnode["type"], "surface_sweep")
        self.assertTrue(cnode["circular_profile"])
        self.assertAlmostEqual(cnode["circular_diameter"], 0.03)
        self.assertEqual(cnode["path"], "n2")

    def test_build_partial_ir_skeleton_audits_full_tree(self):
        feats = [
            {"name": "Graphic Bodies1", "type": "MeshBodyFeatureFolder"},
            {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"counts": {"line": 2}}},
            {"name": "Surface-Extrude1", "type": "ExtruRefSurface", "surface_extrude": {"depth": 0.01}},
            {"name": "Surface-Sweep2", "type": "SweepRefSurface", "sweep": {"is_surface": True, "circular_profile": True, "circular_diameter": 0.03}},
            {"name": "Surface-Imported1", "type": "RefSurface", "imported_surface": True},
            {"name": "Surface-Plane1", "type": "PlanarSurface"},
        ]
        skel = thin_ir_mapper.build_partial_ir_skeleton(feats)
        self.assertEqual(skel["status"], "PARTIAL_SKELETON")
        self.assertEqual(skel["skipped_system"], 1)
        self.assertEqual(skel["sketch_count"], 1)
        self.assertEqual(skel["mapped_count"], 2)
        self.assertEqual(skel["gap_count"], 2)
        self.assertEqual(skel["coverage_pct"], 50.0)
        self.assertEqual(skel["nodes"][1]["ir_category"], "surface_sweep")
        self.assertEqual(skel["gaps"][0]["reason"], "IMPORTED_NON_PARAMETRIC")

    def test_csharp_planar_untrim_draft_and_server_page_limit(self):
        an = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("TryReadPlanarUntrimDraft(feat, type, fj);", an)
        self.assertIn('fj["planar_surface"]', an)
        self.assertIn('fj["untrim_surface"]', an)
        self.assertIn('fj["draft"]', an)

        srv = (ROOT / "adapters/claude/server.py").read_text(encoding="utf-8")
        self.assertIn("page_limit = 128", srv)

    def test_dead_imported_surfaces_and_move_chain_pruned(self):
        feats = [
            {"name": "Surface-Imported1", "type": "RefSurface", "imported_surface": True},
            {"name": "Surface-Imported2", "type": "RefSurface", "imported_surface": True},
            {"name": "Body-Move/Copy3", "type": "MoveCopyBody", "move_copy_body": {"bodies": ["Surface-Imported1", "Surface-Imported2"]}},
            {"name": "Body-Move/Copy4", "type": "MoveCopyBody", "move_copy_body": {"bodies": ["Body-Move/Copy3[1]", "Body-Move/Copy3[2]"]}},
            {"name": "Surface-Extrude1", "type": "ExtruRefSurface", "surface_extrude": {"depth": 0.01}},
            {"name": "Body-Delete/Keep 12", "type": "DeleteBody", "delete_body": {"keep_bodies": False, "parent_features": ["Surface-Imported1", "Surface-Imported2"]}},
        ]
        skel = thin_ir_mapper.build_partial_ir_skeleton(feats)
        self.assertEqual(skel["gap_count"], 0)
        self.assertEqual(skel["status"], "FULL_COVERAGE")
        self.assertEqual(len(skel["skipped_dead_reference_features"]), 4)
        self.assertEqual(skel["mapped_count"], 2)  # Surface-Extrude1 + DeleteBody


if __name__ == "__main__":
    unittest.main()
