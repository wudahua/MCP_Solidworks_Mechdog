import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "adapters/claude"))

from adapters.claude import thin_ir_mapper
from compiler.solidworks.pycompiler import ir_schema, lowering


class TestV02611SurfaceFillAndDeepKnit(unittest.TestCase):
    def test_surface_fill_mixed_boundaries_schema_and_lowering(self):
        graph = {
            "ir_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch_3d",
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "z1": 0.0, "x2": 0.01, "y2": 0.0, "z2": 0.0}],
                },
                {
                    "id": "n2",
                    "type": "sketch_3d",
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.01, "z1": 0.0, "x2": 0.01, "y2": 0.01, "z2": 0.0}],
                },
                {
                    "id": "n3",
                    "type": "surface_fill",
                    "resolution": 1,
                    "optimize_surface": True,
                    "boundaries": ["n1"],
                    "boundary_edges": [{"near": [0.005, 0.0, 0.0], "kind": "spline"}],
                    "constraint_curves": ["n2"],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_surface_fill(
            graph["nodes"][2],
            boundary_names=["3D草图1"],
            edge_indices=[146, 101, 73],
            constraint_names=["草图2"],
        )
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].params["boundaries"], '["3D\\u8349\\u56fe1"]')
        self.assertEqual(ops[0].params["edge_indices"], "[146, 101, 73]")
        self.assertEqual(ops[0].params["constraint_curves"], '["\\u8349\\u56fe2"]')

    def test_surface_fill_mapper_extracts_edges_and_constraints(self):
        feat = {"name": "Surface-Fill4", "type": "FillRefSurface"}
        blk = {
            "resolution": 1,
            "optimize_surface": True,
            "boundary_edges": [
                {"mid": [-0.0245, -0.0395, -0.0415], "kind": "spline"},
                {"mid": [-0.0309, -0.0413, -0.0339], "kind": "spline"},
            ],
            "boundary_curves": ["3DSketch102"],
            "constraint_curves": ["Sketch474"],
        }
        cmap = {"3DSketch102": "n25", "Sketch474": "n24"}
        node = thin_ir_mapper._surface_fill_node(feat, blk, lambda nm: cmap.get(nm))
        self.assertEqual(node["boundaries"], ["n25"])
        self.assertEqual(node["constraint_curves"], ["n24"])
        self.assertEqual(len(node["boundary_edges"]), 2)

    def test_fillet_allowed_as_surface_producer_for_knit(self):
        self.assertIn("fillet", ir_schema.SURFACE_PRODUCERS)

    def test_csharp_v02611_guards_present(self):
        an_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("GetPatchBoundary", an_cs)
        self.assertIn("GetConstraintCurves", an_cs)

        surf_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        self.assertIn("constraint_curves", surf_cs)
        self.assertIn("gap-bridging InsertLoftRefSurface2", surf_cs)
        self.assertIn("depth >= 24 || visited.Count >= 200", surf_cs)
        self.assertIn("visited.Overlaps(bNameParentSet)", surf_cs)
        self.assertIn("skipping unresolvable historical surface body", surf_cs)


if __name__ == "__main__":
    unittest.main()
