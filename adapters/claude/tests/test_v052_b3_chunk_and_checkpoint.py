"""Offline unit tests for v0.5.2 Track B3: chunked analysis params + node-level checkpoint/resume."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compiler  # noqa: E402
import server  # noqa: E402


class _FlakyPort:
    def __init__(self, fail_on_call=None):
        self.sv = 1
        self.fail_on_call = fail_on_call
        self.calls = []

    def get_state(self):
        return self.sv

    def execute(self, tool, params, sv):
        self.calls.append((tool, dict(params)))
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise RuntimeError("Simulated COM disconnect")
        self.sv += 1
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {
                "stateVersion": self.sv,
                "activeDocument": "PartBig",
                "activeSketch": "Sketch1" if tool == "create_sketch" else None,
                "features": [f"Feat_{len(self.calls)}"],
            },
        }


class TestV052ChunkAndCheckpoint(unittest.TestCase):
    def test_analyze_model_forwards_offset_and_limit(self):
        captured = {}

        def fake_call(tool, params):
            captured["tool"] = tool
            captured["params"] = params
            return "COMPLETED"

        with patch.object(server, "_call", side_effect=fake_call):
            server.analyze_model("features", offset=50, limit=25)
        self.assertEqual(captured["tool"], "analyze_model")
        self.assertEqual(captured["params"]["offset"], 50)
        self.assertEqual(captured["params"]["limit"], 25)

    def test_checkpoint_persists_and_resumes_after_disconnect(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "ref": {"datum": "top"}, "width": 0.04, "depth": 0.04, "height": 0.01},
                {"id": "b2", "type": "box", "ref": {"datum": "front"}, "width": 0.02, "depth": 0.02, "height": 0.01},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "big.ckpt.json")
            # Box b1 takes 3 exec calls (create_sketch, rectangle, extrude); fail on call 4 (inside b2)
            port1 = _FlakyPort(fail_on_call=4)
            res1 = compiler.compile_and_run(port1, graph, checkpoint_path=ckpt, resume=False)
            self.assertEqual(res1.status, "FAILED")
            self.assertEqual(res1.nodes_completed, 1)
            self.assertEqual(res1.resume_from_node, "b2")
            self.assertIn("resume_from_node=b2", res1.summary())
            self.assertTrue(os.path.isfile(ckpt))

            # Resume from checkpoint on a healthy port: b1 must be skipped, only b2 runs!
            port2 = _FlakyPort()
            res2 = compiler.compile_and_run(port2, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(res2.status, "COMPLETED", res2.summary())
            self.assertEqual(res2.nodes_completed, 2)
            self.assertEqual(res2.node_log[0]["status"], "SKIPPED_RESUMED")
            self.assertEqual(res2.node_log[1]["status"], "COMPLETED")
            self.assertEqual(len(port2.calls), 3)

            # Graph hash mismatch must fail closed on resume
            other_graph = dict(graph, nodes=graph["nodes"][:1])
            res3 = compiler.compile_and_run(_FlakyPort(), other_graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(res3.status, "FAILED")
            self.assertEqual(res3.error["code"], "CHECKPOINT_GRAPH_MISMATCH")


if __name__ == "__main__":
    unittest.main()
