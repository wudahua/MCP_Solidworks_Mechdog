"""Source-level guard for the component-pattern reader fix.

This is not a substitute for a live SolidWorks regression. It prevents the known reader
branch from silently reverting until the C# layer has its own integration harness.
"""
import os
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_SOURCE = os.path.join(
    _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
    "SolidWorksService.Assembly.cs",
)


class AssemblyReaderSourceTests(unittest.TestCase):
    def test_reference_pattern_is_accepted_and_all_components_reconcile(self):
        with open(_SOURCE, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn('typeName == "Reference" || typeName == "ReferencePattern"', source)
        self.assertIn("asm.GetComponents(true)", source)
        self.assertIn("if (all != null)", source)
        self.assertNotIn("if (list.Count == 0)", source)

    def test_lightweight_is_not_misreported_as_suppressed(self):
        with open(_SOURCE, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("comp.GetSuppression2()", source)
        self.assertNotIn("comp.IsSuppressed()", source)
        self.assertIn('cj["suppression_state"] = "suppressed"', source)
        self.assertIn('cj["suppression_state"] = "lightweight"', source)
        self.assertIn('cj["suppression_state"] = "resolved"', source)
        self.assertGreaterEqual(source.count("var cj = ComponentJson(comp, idx"), 2)

    def test_local_curve_pattern_is_not_an_accepted_component_branch(self):
        with open(_SOURCE, encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn('typeName == "LocalCurvePattern"', source)
        self.assertNotIn('== "LocalCurvePattern" ||', source)


if __name__ == "__main__":
    unittest.main()
