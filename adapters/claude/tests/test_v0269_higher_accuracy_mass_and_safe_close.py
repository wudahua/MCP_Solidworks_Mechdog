"""v0.26.9 unit tests: Higher-accuracy mass properties (swMassPropertyAccuracyLevel_Higher = 2),
per-body IMassProperty2 higher accuracy + roundtrip 'R' formatting + mass_prop_accuracy_level telemetry,
and safe close_document(save=False) modal save-prompt watchdog guard.
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class TestV0269HigherAccuracyMassAndSafeClose(unittest.TestCase):
    def test_analyze_cs_higher_accuracy_mass_and_per_body_invariants(self):
        analyze_cs = (
            ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")

        self.assertIn("GetMassPropertiesHigherAccuracy", analyze_cs)
        self.assertIn("swMassPropertyAccuracyLevel_Higher", analyze_cs)
        self.assertIn("TryGetBodyMassPropsHigherAccuracy", analyze_cs)
        self.assertIn("CreateMassProperty2()", analyze_cs)
        self.assertIn("new IBody2[] { body }", analyze_cs)
        self.assertIn("mass_prop_accuracy_level={mpAccLevel}", analyze_cs)
        self.assertIn('"volume={0:R}"', analyze_cs)
        self.assertIn('"Ixy={0:R}"', analyze_cs)

    def test_service_cs_safe_close_save_prompt_guard_invariants(self):
        service_cs = (
            ROOT / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.cs"
        ).read_text(encoding="utf-8")

        self.assertIn("CloseGuardInvoke", service_cs)
        self.assertIn("CloseGuardScanAndDismissOnce", service_cs)
        self.assertIn("auto_dismissed_save_prompts=", service_cs)
        self.assertIn("SendMessageTimeoutW", service_cs)
        self.assertIn('joined.Contains("Save changes")', service_cs)


if __name__ == "__main__":
    unittest.main()
