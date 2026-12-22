import json
import os
import sys
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_CLAUDE_DIR = os.path.dirname(_TESTS_DIR)
if _CLAUDE_DIR not in sys.path:
    sys.path.insert(0, _CLAUDE_DIR)

import server  # noqa: E402


class TestV0917MaterialWorldPose(unittest.TestCase):
    def test_server_info_includes_version_matrix(self):
        info = json.loads(server.server_info())
        self.assertIn("version_matrix", info)
        vm = info["version_matrix"]
        self.assertEqual(vm["server"], server.MECHDOG_VERSION)
        self.assertIn("ir_schema", vm)
        self.assertIn("recipe_usage", vm)
        self.assertIn("analysis_artifact", vm)

    def test_analyze_assembly_forwards_space_world(self):
        with mock.patch.object(server, "_call", return_value="COMPLETED") as mcall:
            server.analyze_assembly("faces", component="Part-1", space="world", offset=0, limit=5)
            tool, params = mcall.call_args[0]
            self.assertEqual(tool, "analyze_assembly")
            self.assertEqual(params["space"], "world")
            self.assertEqual(params["limit"], 5)

            server.analyze_assembly("faces", component="Part-1", space="component")
            _, params2 = mcall.call_args[0]
            self.assertNotIn("space", params2)

    def test_compare_assemblies_pose_relaxed_verdict(self):
        comps_a = [{"name": "P-1", "path": "C:\\a\\P.SLDPRT", "config": "Default", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1]}]
        comps_b = [{"name": "P-1", "path": "C:\\b\\P.SLDPRT", "config": "Default", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1]}]
        mates_a = [{"name": "C1", "type": "coincident", "alignment": "aligned", "entities": []}]
        mates_b = []  # pose-locked skeleton has 0 mates
        mass_feats = ["volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0"]

        def _run(policy):
            seq = [
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"components": comps_a})]}},
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mates": mates_a})]}},
                {"status": "COMPLETED", "cadState": {"features": mass_feats}},
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"components": comps_b})]}},
                {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mates": mates_b})]}},
                {"status": "COMPLETED", "cadState": {"features": mass_feats}},
            ]
            with (
                mock.patch.object(server, "_compare_references", return_value=({"title": "A"}, {"title": "B"})),
                mock.patch.object(
                    server,
                    "_read_compare_identity",
                    side_effect=[{"title": "A", "path": "A.SLDASM", "sha256": None}, {"title": "B", "path": "B.SLDASM", "sha256": None}],
                ),
                mock.patch.object(server, "_assert_distinct_compare_documents"),
                mock.patch.object(server, "_call_raw", side_effect=seq),
            ):
                return server.compare_assemblies("A", "B", verification_policy=policy)

        self.assertIn("verified_criteria=FAIL", _run("strict"))
        self.assertIn("verified_criteria=POSE_VERIFIED_RELAXED", _run("pose_relaxed"))


if __name__ == "__main__":
    unittest.main()
