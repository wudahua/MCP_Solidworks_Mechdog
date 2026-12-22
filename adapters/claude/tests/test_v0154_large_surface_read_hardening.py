"""Offline contract tests for v0.15.4: Large A-class surfacing read hardening."""
from __future__ import annotations

import os
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
ANALYZE_CS = os.path.join(
    REPO, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
)


class TestV0154LargeSurfaceReadHardening(unittest.TestCase):
    def test_rollback_guard_soft_budget_and_fill_blend_readback(self):
        with open(ANALYZE_CS, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("private bool _skipAccessSelections = false;", src)
        self.assertIn("const long SoftBudgetMs = 55000;", src)
        self.assertIn('root["budget_exceeded"] = true;', src)
        self.assertIn('root["rollback_skipped"] = true;', src)
        self.assertIn("if (defObj is IFillSurfaceFeatureData fillDef)", src)
        self.assertIn('fj["surface_fill"] = new JObject', src)
        self.assertIn('type.IndexOf("Blend", StringComparison.OrdinalIgnoreCase) >= 0', src)
        self.assertGreaterEqual(src.count("!_skipAccessSelections && "), 15)


if __name__ == "__main__":
    unittest.main()
