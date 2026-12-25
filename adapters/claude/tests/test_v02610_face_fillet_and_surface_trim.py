import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "adapters/claude"))

from adapters.claude import thin_ir_mapper
from compiler.solidworks.pycompiler import ir_schema, lowering


class TestV02610FaceFilletAndSurfaceTrim(unittest.TestCase):
    def test_face_fillet_schema_and_lowering(self):
        graph = {
            "ir_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "fillet",
                    "mode": "face",
                    "radius": 0.0005,
                    "face_sets": [
                        [{"near": [-0.061, -0.031, -0.043]}],
                        [{"near": [-0.058, -0.030, -0.044]}],
                    ],
                }
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])

        ops = lowering.lower_fillet(graph["nodes"][0], full_round_face_sets=[[34], [36]])
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "add_edge_feature")
        self.assertAlmostEqual(ops[0].params["radius_or_distance"], 0.0005)
        self.assertEqual(ops[0].params["full_round_faces_json"], "[[34], [36]]")

        # Invalid: face mode without positive radius
        bad = {
            "ir_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "fillet", "mode": "face", "radius": 0.0, "face_sets": [[{"near": [0, 0, 0]}]]}
            ],
        }
        self.assertTrue(ir_schema.validate(bad))

    def test_face_fillet_mapper_single_and_dual_sets(self):
        feat1 = {"name": "Fillet4", "type": "Fillet"}
        blk1 = {
            "fillet_type": 2,
            "radius": 0.0005,
            "keep_features": False,
            "faces": [{"near": [-0.061, -0.024, -0.044]}],
        }
        n1 = thin_ir_mapper._fillet_node(feat1, blk1)
        self.assertEqual(n1["mode"], "face")
        self.assertAlmostEqual(n1["radius"], 0.0005)
        self.assertEqual(len(n1["face_sets"]), 1)

        blk2 = {
            "fillet_type": 2,
            "radius": 0.001,
            "face_set1": [{"near": [0.0, 0.0, 0.0]}],
            "face_set2": [{"near": [0.01, 0.0, 0.0]}],
        }
        n2 = thin_ir_mapper._fillet_node(feat1, blk2)
        self.assertEqual(n2["mode"], "face")
        self.assertEqual(len(n2["face_sets"]), 2)

    def test_trim_plane_beats_non_sketch_target_feature(self):
        feat = {"name": "Surface-Trim17", "type": "TrimRefSurface"}
        blk = {
            "trim_type": "standard",
            "trim_tools": ["Plane58", "Fillet4"],
            "pick_points": [[-0.0627, -0.0246, -0.0438]],
            "trim_plane": {
                "origin": [-0.045, -0.0508, -0.0339],
                "xdir": [-0.1145, -0.0267, -0.9930],
                "ydir": [-0.2373, 0.9714, 0.0012],
            },
        }
        fmap = {"Fillet4": "n14"}
        ntypes = {"n14": "fillet"}
        node = thin_ir_mapper._trim_surface_node(feat, blk, fmap, lambda nm: fmap.get(nm), ntypes)
        self.assertIn("trim_plane", node)
        self.assertNotIn("trim_tool", node)

        # When a true sketch is in trim_tools alongside trim_plane, sketch still wins
        fmap2 = {"Sketch210": "n10"}
        ntypes2 = {"n10": "sketch"}
        blk2 = dict(blk, trim_tools=["Plane50", "Sketch210"])
        node2 = thin_ir_mapper._trim_surface_node(feat, blk2, fmap2, lambda nm: fmap2.get(nm), ntypes2)
        self.assertEqual(node2.get("trim_tool"), "n10")
        self.assertNotIn("trim_plane", node2)

    def test_csharp_v02610_guards_present(self):
        surf_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        self.assertIn("resolvedToolBodyName", surf_cs)
        self.assertIn("sheet-tool SplitLineIntersect fallback", surf_cs)
        self.assertIn("parsedPickPtsForFilter", surf_cs)
        self.assertIn("Track in-place renamed sheet bodies (e.g. Surface-Sweep -> Trim/DeleteFace/Extend)", surf_cs)
        self.assertIn("try Swapped D2-as-D1", surf_cs)

        feat_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs").read_text(encoding="utf-8")
        self.assertIn("isFaceFilletMode", feat_cs)
        self.assertIn("swFeatureFilletType_Face", feat_cs)
        self.assertIn("face_fillet(adjacent pair)", feat_cs)

        an_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("swFaceFilletSet1", an_cs)
        self.assertIn("swFaceFilletSet2", an_cs)


if __name__ == "__main__":
    unittest.main()
