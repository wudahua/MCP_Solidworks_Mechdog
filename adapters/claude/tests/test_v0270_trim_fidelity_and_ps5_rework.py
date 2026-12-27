"""v0.27.0 regression tests: Surface-Trim fidelity, hybrid solid+sheet index parity,
multi-construction-line revolve, and PS5 DualSense visual & topological rework."""
from __future__ import annotations

import json
import pathlib
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "adapters" / "claude") not in sys.path:
    sys.path.insert(0, str(REPO / "adapters" / "claude"))

from adapters.claude import execution_client, thin_ir_mapper
from compiler.solidworks.pycompiler import ir_schema, lowering

SURFACE_CS = (
    REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Surface.cs"
)
ANALYZE_CS = (
    REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs"
)
FEATURES_CS = (
    REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs"
)


class TestV0270TrimFidelityAndPS5Rework(unittest.TestCase):
    def test_delete_body_and_knit_body_anchors_lowering(self):
        anchors = [
            {
                "centroid": [-0.05, -0.03, -0.02],
                "area": 0.0012,
                "is_sheet": True,
                "box": [-0.06, -0.04, -0.03, -0.04, -0.02, -0.01],
            }
        ]
        del_ops = lowering.lower_delete_body(
            {"id": "n10", "type": "delete_body", "bodies": ["n2"], "body_anchors": anchors},
            ["Surface-Extrude1"],
        )
        self.assertEqual(len(del_ops), 1)
        self.assertEqual(del_ops[0].params["operation"], "delete_body")
        self.assertEqual(json.loads(del_ops[0].params["body_anchors"]), anchors)

        knit_ops = lowering.lower_knit_surface(
            {"id": "n11", "type": "knit_surface", "surfaces": ["n2", "n3"], "body_anchors": anchors},
            ["Surface-Extrude1", "Surface-Extrude2"],
        )
        self.assertEqual(len(knit_ops), 1)
        self.assertEqual(knit_ops[0].params["operation"], "knit")
        self.assertEqual(json.loads(knit_ops[0].params["body_anchors"]), anchors)

    def test_thin_ir_mapper_wires_body_anchors_for_delete_and_knit(self):
        anchors = [{"centroid": [0.01, 0.02, 0.03], "area": 0.0005, "is_sheet": True}]
        del_node = thin_ir_mapper._delete_body_node(
            {"name": "Body-Delete/Keep1", "type": "DeleteBody"},
            {"keep_bodies": False, "parent_features": ["Surface-Extrude1"], "body_anchors": anchors},
            {"Surface-Extrude1": "n2"},
        )
        self.assertIsNotNone(del_node)
        self.assertEqual(del_node.get("body_anchors"), anchors)

        knit_node = thin_ir_mapper._knit_surface_node(
            {"name": "Surface-Knit1", "type": "SurfaceKnit"},
            {"parent_features": ["Surface-Extrude1", "Surface-Extrude2"], "body_anchors": anchors},
            {"Surface-Extrude1": "n2", "Surface-Extrude2": "n3"},
        )
        self.assertIsNotNone(knit_node)
        self.assertEqual(knit_node.get("body_anchors"), anchors)

    def test_ir_schema_accepts_body_anchors_on_delete_and_knit(self):
        graph = {
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0}],
                },
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.02},
                {
                    "id": "n3",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.04, "y2": 0.0}],
                },
                {"id": "n4", "type": "surface_extrude", "sketch": "n3", "depth": 0.02},
                {
                    "id": "n5",
                    "type": "knit_surface",
                    "surfaces": ["n2", "n4"],
                    "body_anchors": [{"centroid": [0.02, 0.0, 0.01], "area": 0.0004, "is_sheet": True}],
                },
                {
                    "id": "n6",
                    "type": "delete_body",
                    "bodies": ["n5"],
                    "body_anchors": [{"centroid": [0.02, 0.0, 0.01], "area": 0.0008, "is_sheet": True}],
                },
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"unexpected schema errors: {errs}")

    def test_execution_client_long_timeout_covers_surface_ops(self):
        src = pathlib.Path(execution_client.__file__).read_text(encoding="utf-8")
        self.assertIn('"surface_feature"', src)
        self.assertIn('"surface_finish_feature"', src)

    def test_trim_surface_native_selection_polarity_and_guards(self):
        src = SURFACE_CS.read_text(encoding="utf-8")
        # 1. PreTrimSurface 4th parameter is BRemovePickedIn = !keepPicked
        self.assertIn("bool removePickedParam = !keepPicked;", src)
        # 2. Primary selection for PostTrimSurface uses temporary pre-trimmed IBody2.Select2(true, trimSd)
        self.assertIn("selPiece = bestBody.Select2(true, trimSd);", src)
        # 3. Name-based bystander restore prevents stale IBody2 COM pointers after PostTrimSurface
        self.assertIn("tempHiddenTrimBodyNames", src)
        # 4. Leak-proof sketch-extrude fallback snapshots createdTmpNames BEFORE InsertSplitLineIntersect
        self.assertIn("createdTmpNames", src)
        self.assertIn("modelDoc.Extension.DeleteSelection2(0);", src)
        # 5. Multi-body trim_tool disambiguation picks sibling intersecting pick_points
        self.assertIn("disambiguated multi-body tool", src)
        # 6. Mutual Fallback 5 preserves untouched faces of multi-face knitted shells
        self.assertIn("deleteOnlyUnwantedSplitSubfaces", src)
        self.assertIn("mutual fallback skipped duplicate same-body", src)

    def test_untrim_split_knit_delete_revolve_mirror_moveface_guards(self):
        src = SURFACE_CS.read_text(encoding="utf-8")
        # Untrim zero-extension & area blowup guard
        self.assertIn("ballooned", src)
        # Split body bystander isolation
        self.assertIn("splitHiddenBystanderNames", src)
        # Knit multi-body sibling expansion restricted to construction features (never MirrorPattern)
        self.assertIn("isMultiContourSurfK", src)
        # Multi-construction-line surface_revolve explicit contour selection (Mark=4)
        self.assertIn("selDataProf.Mark = 4", src)
        self.assertIn("multi-construction-line sketch", src)
        # Mirror primary-half symmetry sweep when partial resolution misses shells
        self.assertIn("mirroredSelNames.Count < bodyArr.Count", src)
        # MoveFace micro-offset reversed retry & multi-sheet pass-through
        self.assertIn("move_face: micro-offset", src)
        # DeleteBody large-shell protection in Pass 2 geometric anchor fallback
        self.assertIn("else if (lArea > 0.0005)", src)

    def test_hybrid_solid_and_sheet_index_parity(self):
        an = ANALYZE_CS.read_text(encoding="utf-8")
        ft = FEATURES_CS.read_text(encoding="utf-8")
        # ReadEdges & ReadFaces always walk swSolidBody THEN swSheetBody
        self.assertIn("var edgeBodiesList = new List<IBody2>();", an)
        self.assertIn("var faceBodiesList = new List<IBody2>();", an)
        # CollectPartEdges & SelectFaceByIndex match ReadEdges & ReadFaces on hybrid solid+surface parts
        self.assertIn("foreach (int btCE in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })", ft)
        self.assertIn("foreach (int btCF in new[] { (int)swBodyType_e.swSolidBody, (int)swBodyType_e.swSheetBody })", ft)
        # Face fillet orphan cleanup via IFeature.Select2
        self.assertIn("face_fillet", ft)


    def test_move_copy_body_rot_deg_lowering_and_hybrid_draft_guard(self):
        ops = lowering.lower_move_copy_body(
            {
                "id": "n813",
                "type": "move_copy_body",
                "bodies": ["n812"],
                "copy": True,
                "num_copies": 3,
                "rot_origin": [-0.049, 0.0, -0.0217],
                "rot_deg": [0.0, 90.0, 0.0],
            },
            ["DpadArrow1"],
        )
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].params["rot_y_deg"], 90.0)
        self.assertEqual(ops[0].params["num_copies"], 3)
        src = SURFACE_CS.read_text(encoding="utf-8")
        self.assertIn("selectedAnySheetFace", src)
        self.assertIn("bfo is IFeature bff && string.Equals(bff.Name, tBasePref", src)
        # Inverted-polarity PostTrimSurface retry & multi-pick / multi-body Fallback 4
        self.assertIn("PostTrimSurface inverted-remove fallback", src)
        self.assertIn("multi-pick SplitLine+DeleteFace fallback", src)
        self.assertIn("multi-body SplitLine+DeleteFace fallback", src)
        # View.cs & server.py hide_sketches_and_planes + ClearSelection2 before capture_view
        view_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.View.cs"
        ).read_text(encoding="utf-8")
        srv_src = (REPO / "adapters" / "claude" / "server.py").read_text(encoding="utf-8")
        self.assertIn("hide_sketches_and_planes", view_src)
        self.assertIn("BlankSketch()", view_src)
        self.assertIn("ClearSelection2(true)", view_src)
        self.assertIn("hide_sketches_and_planes", srv_src)


if __name__ == "__main__":
    unittest.main()
