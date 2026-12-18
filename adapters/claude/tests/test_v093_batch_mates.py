"""Offline unit tests for v0.9.3 batch mates, defer_mate_rebuild, and stage timings."""

import json
import os
import sys
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "compiler", "solidworks"))
sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))

from pycompiler import compiler  # noqa: E402
import server  # noqa: E402


class _FakeAsmPort:
    def __init__(self):
        self.calls = []
        self.sv = 1

    def get_state(self):
        return {"stateVersion": self.sv, "activeDocument": "Asm1", "documentType": "ASSEMBLY"}

    def get_state_version(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        self.sv += 1
        feats = []
        if tool == "insert_component":
            idx = sum(1 for t, _ in self.calls if t == "insert_component")
            feats = [f"Part-{idx}"]
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"activeDocument": "Asm1", "features": feats},
        }


class TestV093BatchMates(unittest.TestCase):
    def test_server_add_mates_forwards_payload(self):
        mates = [{"mate_type": "coincident", "a_component": "A-1", "a_index": 0, "b_component": "B-1", "b_index": 1}]
        with patch.object(server, "_call", return_value="OK") as mc:
            server.add_mates(json.dumps(mates), rebuild=False, freeze_ui=True, stop_on_error=False)
        tool, params = mc.call_args[0]
        self.assertEqual(tool, "add_mates")
        self.assertEqual(json.loads(params["mates_json"]), mates)
        self.assertIs(params["rebuild"], False)
        self.assertIs(params["freeze_ui"], True)
        self.assertIs(params["stop_on_error"], False)

    def test_server_add_mates_rejects_empty(self):
        with self.assertRaises(Exception):
            server.add_mates("[]")

    def test_compiler_defer_mate_rebuild(self):
        graph = {
            "schema_version": "1.0",
            "units": "meters",
            "defer_mate_rebuild": True,
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "C:/a.sldprt"}, "fixed": True,
                 "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                {"id": "c2", "type": "component", "source": {"path": "C:/b.sldprt"},
                 "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                {"id": "m1", "type": "mate", "mate_type": "coincident", "sides": [
                    {"component": "c1", "anchor": {"kind": "plane", "face_index": 0}},
                    {"component": "c2", "anchor": {"kind": "plane", "face_index": 1}},
                ]},
                {"id": "m2", "type": "mate", "mate_type": "concentric", "sides": [
                    {"component": "c1", "anchor": {"kind": "cylinder", "face_index": 2}},
                    {"component": "c2", "anchor": {"kind": "cylinder", "face_index": 3}},
                ]},
                {"id": "m3", "type": "mate", "mate_type": "parallel", "sides": [
                    {"component": "c1", "anchor": {"kind": "plane", "face_index": 4}},
                    {"component": "c2", "anchor": {"kind": "plane", "face_index": 5}},
                ]},
            ],
        }
        port = _FakeAsmPort()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        mate_calls = [p for t, p in port.calls if t == "add_mate"]
        self.assertEqual(len(mate_calls), 3)
        self.assertIs(mate_calls[0].get("rebuild"), False)
        self.assertIs(mate_calls[1].get("rebuild"), False)
        self.assertNotIn("rebuild", mate_calls[2])

    def test_csharp_static_checks(self):
        path = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution",
            "Services", "SolidWorksService.Assembly.cs")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("AddMatesTool", src)
        self.assertIn("EnableFeatureTree", src)
        self.assertIn("EnableGraphicsUpdate", src)
        self.assertIn("RestoreActiveDoc", src)
        self.assertIn("GetComponentEntityCached", src)
        self.assertIn("timing_ms=", src)


if __name__ == "__main__":
    unittest.main()
