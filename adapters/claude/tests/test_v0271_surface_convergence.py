"""v0.27.1 regression tests: freeform surface lineage, self-healing knit,
sliver-guard trim, multi-body split convergence, and explicit offset_direction."""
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

from compiler.solidworks.pycompiler import ir_schema, lowering

SURFACE_CS = (
    REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Surface.cs"
)
COMPILER_PY = REPO / "compiler" / "solidworks" / "pycompiler" / "compiler.py"
TOOL_SCHEMAS = REPO / "execution" / "solidworks" / "contracts" / "tool-schemas.json"


class TestV0271SurfaceConvergence(unittest.TestCase):
    def test_ir_schema_offset_direction_validation(self):
        base_sketch = {
            "id": "n1",
            "type": "sketch",
            "ref": {"datum": "front"},
            "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0}],
        }
        base_extrude = {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.02}

        valid_graph = {
            "units": "meters",
            "nodes": [
                base_sketch,
                base_extrude,
                {
                    "id": "n3",
                    "type": "surface_offset",
                    "surface": "n2",
                    "distance": 0.002,
                    "offset_direction": [0.0, 1.0, 0.0],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(valid_graph), [])

        invalid_graph = {
            "units": "meters",
            "nodes": [
                base_sketch,
                base_extrude,
                {
                    "id": "n3",
                    "type": "surface_offset",
                    "surface": "n2",
                    "distance": 0.002,
                    "offset_direction": [0.0, 1.0],
                },
            ],
        }
        errs = ir_schema.validate(invalid_graph)
        self.assertTrue(any("offset_direction" in e for e in errs), f"expected offset_direction error, got: {errs}")

    def test_lowering_surface_offset_emits_offset_direction(self):
        ops = lowering.lower_surface_offset(
            {
                "id": "n3",
                "type": "surface_offset",
                "surface": "n2",
                "distance": 0.0015,
                "offset_direction": [0, 1, 0],
            },
            "Surface-Extrude1",
        )
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "surface_feature")
        self.assertEqual(json.loads(ops[0].params["offset_direction"]), [0.0, 1.0, 0.0])

        ops_no_dir = lowering.lower_surface_offset(
            {"id": "n4", "type": "surface_offset", "surface": "n2", "distance": 0.0015},
            "Surface-Extrude1",
        )
        self.assertNotIn("offset_direction", ops_no_dir[0].params)

    def test_compiler_surface_offset_sliver_upgrade(self):
        src = COMPILER_PY.read_text(encoding="utf-8")
        self.assertIn("surface_offset_sliver_upgrade", src)
        self.assertIn("cur_area < 1.5e-5", src)
        self.assertIn("best_up_d, best_up_i, best_up_a = 0.006, None, 0.0", src)
        self.assertIn("fa < 5.0 * cur_area or fa < 1.5e-4", src)

    def test_tool_schema_documents_offset_direction(self):
        schemas = json.loads(TOOL_SCHEMAS.read_text(encoding="utf-8"))
        sf_params = schemas["surface_feature"]["input"]["params"]
        self.assertIn("offset_direction", sf_params)
        self.assertIn("outward normal", sf_params["offset_direction"])

    def test_surface_cs_v0271_contracts(self):
        src = SURFACE_CS.read_text(encoding="utf-8")
        # 1. Thread-safe sheet lineage tracking
        self.assertIn("_bodyLineage", src)
        self.assertIn("_lineageLock", src)
        self.assertIn("RecordSheetLineage", src)
        self.assertIn("ResolveLiveBodyViaLineage", src)

        # 2. Self-healing KnitSurface (leave-one-out + chained pairwise)
        self.assertIn("loo({sub.Count}/{comp.Count})", src)
        self.assertIn("pairwise({pairMerges})", src)

        # 3. Safe 3D spline, loft selection & boundary top-level feature lookup
        self.assertIn("Create3DSplineSafe", src)
        self.assertIn("SelectSketchProfileForLoft", src)
        self.assertIn("GetLastTopLevelFeature", src)

        # 4. PreTrimSurface sliver-guard & multi-body trim_tool 3D disambiguation
        self.assertIn("sliver-guard upgraded bestBody", src)
        self.assertIn("effDist < 0.002", src)

        # 5. Multi-pick SplitLine+DeleteFace BFS & hidden-bystander visibility fix
        self.assertIn("disconnectedUntouchedDel", src)
        self.assertIn("tempHiddenTrimBodyNames", src)
        self.assertIn("allSheetsUnfiltered", src)
        self.assertIn("baseToolName", src)
        self.assertIn("fallbackTargets", src)

        # 6. Unified 2..6-body mutual N-body SplitLine+DeleteFace+Knit with axial wafer-band preservation
        self.assertIn("mutual N-body SplitLine+DeleteFace+Knit fallback", src)
        self.assertIn("axial wafer bands", src)

        # 7. Explicit offset_direction outward-normal splitting & sibling group cleanup/expansion
        self.assertIn("_offsetSiblingGroups", src)
        self.assertIn("TryGetFaceOutwardNormal", src)
        self.assertIn("face.FaceInSurfaceSense()", src)


if __name__ == "__main__":
    unittest.main()
