import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "adapters/claude"))

from adapters.claude import thin_ir_mapper
from compiler.solidworks.pycompiler import ir_schema, lowering, resolver


class TestV02612Ps5WhiteSurfaceEdges(unittest.TestCase):
    def test_surface_producers_includes_delete_face_split_line_split_body_var_fillet(self):
        for kind in ("delete_face", "split_line", "split_body", "var_fillet"):
            self.assertIn(kind, ir_schema.SURFACE_PRODUCERS)

    def test_surface_sweep_path_edges_schema_and_lowering(self):
        graph = {
            "ir_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "surface_sweep",
                    "circular_profile": True,
                    "circular_diameter": 0.002,
                    "path_edges": [{"near": [-0.04, -0.01, -0.02], "kind": "spline"}],
                }
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_surface_sweep(graph["nodes"][0], None, None, path_edge_indices=[42])
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].params["path_edge_indices"], "[42]")

    def test_surface_offset_face_anchors_and_ruled_surface_edge_anchors_schema(self):
        graph = {
            "ir_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "surface_offset",
                    "distance": 0.001,
                    "face_anchors": [{"near": [-0.04, -0.01, -0.02]}],
                },
                {
                    "id": "n2",
                    "type": "ruled_surface",
                    "ruled_type": "tangent",
                    "distance": 0.003,
                    "edge_anchors": [{"near": [-0.04, -0.01, -0.02], "kind": "spline"}],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])

    def test_blend_ref_surface_mapper_partitions_2d_and_3d_curves(self):
        feat = {"name": "Surface-Loft8", "type": "BlendRefSurface"}
        blk = {
            "definition_available": False,
            "parent_curves": ["Sketch300", "3DSketch48"],
            "boundary_edges": [
                {"mid": [-0.04, -0.01, 0.0], "start": [-0.04, -0.01, -0.01], "end": [-0.04, -0.01, 0.01], "kind": "spline"}
            ],
        }
        cmap = {"Sketch300": "n10", "3DSketch48": "n11"}
        nodes_ctx = [{"id": "n10", "type": "sketch"}, {"id": "n11", "type": "sketch_3d"}]
        node = thin_ir_mapper._surface_loft_node(
            feat, blk, lambda nm: cmap.get(nm), nodes=nodes_ctx
        )
        self.assertIsNotNone(node)
        self.assertEqual(node.get("type"), "surface_boundary")
        self.assertEqual(node.get("profiles"), ["n10"])
        self.assertEqual(node.get("direction2_curves"), ["n11"])
        self.assertEqual(len(node.get("profile_edges") or []), 1)

    def test_resolver_flags_default_strict(self):
        import inspect
        sig_e = inspect.signature(resolver.resolve_edges_by_anchor)
        self.assertIn("allow_coincident", sig_e.parameters)
        self.assertIs(sig_e.parameters["allow_coincident"].default, False)
        sig_f = inspect.signature(resolver.resolve_face_by_anchor)
        self.assertIn("allow_nearest_non_planar", sig_f.parameters)
        self.assertIs(sig_f.parameters["allow_nearest_non_planar"].default, False)

    def test_csharp_v02612_guards_present(self):
        an_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("path_edges", an_cs)
        self.assertIn("boundary_edges", an_cs)
        self.assertIn("rsDef.GetEdges", an_cs)

        surf_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        self.assertIn("path_edge_indices", surf_cs)
        self.assertIn("knitExplicitNames", surf_cs)
        self.assertIn("InsertSplitLineIntersect(1)", surf_cs)

        feat_cs = (ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs").read_text(encoding="utf-8")
        self.assertIn("Fallback E3 multi-sheet", feat_cs)


if __name__ == "__main__":
    unittest.main()
