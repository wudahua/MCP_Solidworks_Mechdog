"""Offline unit tests for Commit 6: standardized mass_properties & tight/conservative bbox contracts."""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import server  # noqa: E402


class TestMassAndTightBbox(unittest.TestCase):
    def test_analyze_model_forwards_new_optional_params_only_when_non_default(self):
        captured = []

        def fake_call(tool, params):
            captured.append((tool, dict(params)))
            return "COMPLETED"

        with patch.object(server, "_call", side_effect=fake_call):
            server.analyze_model("mass_properties")
            server.analyze_model("mass_properties", density=1.0, inertia_convention="physics_iso")
            server.analyze_model("geometry", bbox_mode="tight", precision=9)

        self.assertNotIn("density", captured[0][1])
        self.assertNotIn("inertia_convention", captured[0][1])
        self.assertNotIn("bbox_mode", captured[0][1])

        self.assertEqual(captured[1][1]["density"], 1.0)
        self.assertEqual(captured[1][1]["inertia_convention"], "physics_iso")

        self.assertEqual(captured[2][1]["bbox_mode"], "tight")
        self.assertEqual(captured[2][1]["precision"], 9)

    def test_analyze_assembly_forwards_bbox_mode_and_precision(self):
        captured = []

        def fake_call(tool, params):
            captured.append((tool, dict(params)))
            return "COMPLETED"

        with patch.object(server, "_call", side_effect=fake_call):
            server.analyze_assembly("geometry")
            server.analyze_assembly("geometry", bbox_mode="tight", precision=9)

        self.assertNotIn("bbox_mode", captured[0][1])
        self.assertNotIn("precision", captured[0][1])
        self.assertEqual(captured[1][1]["bbox_mode"], "tight")
        self.assertEqual(captured[1][1]["precision"], 9)


if __name__ == "__main__":
    unittest.main()
