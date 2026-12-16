"""v0.7.0 Phase 7 offline regression tests: non-blocking /health, 1-RPC ReadEdges + cache, open-doc warning."""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if os.path.join(REPO_ROOT, "adapters", "claude") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))

import server  # noqa: E402


class TestV070Phase7(unittest.TestCase):
    def test_run_graph_warns_when_open_documents_high(self):
        fake_res = SimpleNamespace(
            status="COMPLETED",
            active_document="Part12",
            warnings=[],
            summary=lambda: "COMPLETED | IR built 1/1 nodes",
        )

        def fake_call_raw(tool, params):
            if tool == "open_new_part":
                return {"status": "COMPLETED", "cadState": {"activeDocument": "Part12"}}
            if tool == "list_documents":
                return {
                    "status": "COMPLETED",
                    "cadState": {"features": [json.dumps({"count": 14, "documents": []})]},
                }
            return {"status": "COMPLETED", "cadState": {}}

        with patch.object(server, "_call_raw", side_effect=fake_call_raw), \
             patch.object(server, "_resync_state_version", return_value=2), \
             patch("ir_execution_port.run_feature_graph", return_value=fake_res):
            text, ok, _sv = server._run_graph({"units": "meters", "nodes": [{"id": "n1", "type": "box"}]}, True)

        self.assertTrue(ok)
        self.assertIn("open_docs=14", text)
        self.assertIn("WARNING=OPEN_DOCUMENTS_HIGH", text)

    def test_run_graph_silent_when_open_documents_normal(self):
        fake_res = SimpleNamespace(
            status="COMPLETED",
            active_document="Part2",
            warnings=[],
            summary=lambda: "COMPLETED | IR built 1/1 nodes",
        )

        def fake_call_raw(tool, params):
            if tool == "open_new_part":
                return {"status": "COMPLETED", "cadState": {"activeDocument": "Part2"}}
            if tool == "list_documents":
                return {
                    "status": "COMPLETED",
                    "cadState": {"features": [json.dumps({"count": 3, "documents": []})]},
                }
            return {"status": "COMPLETED", "cadState": {}}

        with patch.object(server, "_call_raw", side_effect=fake_call_raw), \
             patch.object(server, "_resync_state_version", return_value=2), \
             patch("ir_execution_port.run_feature_graph", return_value=fake_res):
            text, ok, _sv = server._run_graph({"units": "meters", "nodes": [{"id": "n1", "type": "box"}]}, True)

        self.assertTrue(ok)
        self.assertNotIn("OPEN_DOCUMENTS_HIGH", text)

    def test_csharp_phase7_contracts(self):
        sta_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Infrastructure", "StaExecutor.cs"
        )
        ctrl_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Controllers", "ToolController.cs"
        )
        ana_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
        )
        with open(sta_cs, "r", encoding="utf-8") as fh:
            s_src = fh.read()
        with open(ctrl_cs, "r", encoding="utf-8") as fh:
            c_src = fh.read()
        with open(ana_cs, "r", encoding="utf-8") as fh:
            a_src = fh.read()

        self.assertIn("TryGetBusyStatus", s_src)
        self.assertIn('info["busy"] = true;', c_src)
        self.assertIn('info["busy_tool"] = busyTool;', c_src)
        self.assertIn('info["busy_elapsed_s"]', c_src)
        self.assertIn("TryExtractCurveParamsFast", a_src)
        self.assertIn("_edgesCacheKey", a_src)
        self.assertIn("cache_hit=", a_src)


if __name__ == "__main__":
    unittest.main()
