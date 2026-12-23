"""Offline source-contract tests for v0.15.2 Wave S5-C: surface readback, B-Spline control_points_2d & sheet feature_map."""
from __future__ import annotations

import os
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.normpath(os.path.join(_TESTS_DIR, "..", "..", ".."))
_ANALYZE_CS = os.path.join(
    _REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
)


class WaveS5CReadbackContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(_ANALYZE_CS, "r", encoding="utf-8") as fh:
            cls.src = fh.read()

    def test_try_read_stage_s5_features_wired(self):
        self.assertIn("TryReadStageS5Features(feat, type, modelDoc, fj);", self.src)
        for iface in (
            "ISurfaceOffsetFeatureData",
            "ISurfaceExtendFeatureData",
            "IBoundaryBossFeatureData",
            "IDeleteFaceFeatureData",
            "ISurfaceCutFeatureData",
            "ISplitLineFeatureData",
            "IMoveFaceFeatureData",
            "IVariableFilletFeatureData2",
        ):
            self.assertIn(iface, self.src, f"Missing early-bound readback for {iface}")

    def test_bspline_exports_periodic_and_control_points_2d(self):
        self.assertIn('ej["periodic"] = spd.Periodic == 1;', self.src)
        self.assertIn('ej["control_points_2d"] = cp2d;', self.src)

    def test_feature_map_counts_and_snapshots_sheet_bodies(self):
        self.assertIn("GetSolidAndSheetBodies", self.src)
        self.assertIn("(int)swBodyType_e.swSheetBody", self.src)


if __name__ == "__main__":
    unittest.main()
