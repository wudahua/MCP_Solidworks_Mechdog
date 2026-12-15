"""Offline regression tests for v0.4.1 (SW2025 batch-modeling feedback fixes):
- strict sketch.frame validation under source_mode='reverse' / require_sketch_frame=True
- offset sketch missing frame emits explicit compiler warning (no longer silent)
- CompileResult echoes active_document, elapsed_s, per-node elapsed_s, and warnings
- submit_feature_graph / rebuild_from_ir forward close_previous=True to open_new_part
"""
import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
for _p in (_ADAPTER_DIR, os.path.join(_REPO_ROOT, "compiler", "solidworks")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from pycompiler import compiler, ir_schema  # noqa: E402


class _FakePort:
    def __init__(self, doc_title="Part9"):
        self.sv = 0
        self.doc_title = doc_title
        self.calls = []

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        self.sv += 1
        resp = {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"activeDocument": self.doc_title, "features": [f"{tool}_feat"]},
        }
        if tool == "create_sketch":
            resp["cadState"]["activeSketch"] = "Sketch1"
            resp["result_geometry"] = {
                "frame": {"origin": [0.0, 0.0, 0.01], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
            }
        elif tool == "analyze_model" and params.get("analysis_type") == "faces":
            resp["cadState"]["features"] = [json.dumps({"face_count": 0, "faces": []})]
            self.sv -= 1
            resp["stateVersion"] = self.sv
        return resp


class TestV041Sw2025Feedback(unittest.TestCase):
    def test_reverse_source_mode_rejects_missing_sketch_frame(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "source_mode": "reverse",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.01},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                }
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertTrue(any("MISSING_SKETCH_FRAME" in e for e in errs))

        # Providing frame satisfies strict mode
        graph["nodes"][0]["frame"] = {
            "origin": [0.0, 0.0, 0.01],
            "xdir": [1.0, 0.0, 0.0],
            "ydir": [0.0, 1.0, 0.0],
        }
        self.assertEqual(ir_schema.validate(graph), [])

    def test_offset_sketch_without_frame_emits_warning_and_document_and_timing(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.01},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                },
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
            ],
        }
        port = _FakePort(doc_title="Part12")
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED")
        self.assertEqual(res.active_document, "Part12")
        self.assertGreaterEqual(res.elapsed_s, 0.0)
        self.assertTrue(len(res.warnings) >= 1)
        self.assertIn("omitted 'frame'", res.warnings[0])
        self.assertIn("document=Part12", res.summary())
        self.assertIn("warnings=1", res.summary())
        self.assertIn("elapsed_s", res.node_log[0])

    def test_submit_feature_graph_forwards_close_previous(self):
        calls = []

        def fake_call_raw(tool, params):
            calls.append((tool, dict(params)))
            return {"status": "COMPLETED", "cadState": {"activeDocument": "Part20"}}

        orig_raw = server._call_raw
        orig_resync = server._resync_state_version
        server._call_raw = fake_call_raw
        server._resync_state_version = lambda: 5

        import ir_execution_port
        orig_run = ir_execution_port.run_feature_graph
        fake_res = compiler.CompileResult()
        fake_res.nodes_total = 1
        fake_res.nodes_completed = 1
        fake_res.exec_calls = 1
        fake_res.active_document = "Part20"
        ir_execution_port.run_feature_graph = lambda _g: fake_res
        try:
            out = server.submit_feature_graph(
                json.dumps({"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": [{"id": "b1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.02}]}),
                fresh_document=True,
                close_previous=True,
            )
            self.assertIn("COMPLETED", out)
            self.assertIn("document=Part20", out)
            self.assertEqual(calls[0], ("open_new_part", {"close_previous": True}))
        finally:
            server._call_raw = orig_raw
            server._resync_state_version = orig_resync
            ir_execution_port.run_feature_graph = orig_run


if __name__ == "__main__":
    unittest.main()
