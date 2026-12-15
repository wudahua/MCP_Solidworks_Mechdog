"""Offline unit tests for v0.5.1 Track B2: nested subassembly recursive IR compilation."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compiler, ir_schema  # noqa: E402


_IDENTITY_T = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]


class _FakeAsmPort:
    def __init__(self):
        self.sv = 1
        self.active_doc = "RootAsm"
        self.doc_seq = 0
        self.calls = []

    def get_state(self):
        return self.sv

    def execute(self, tool, params, sv):
        self.calls.append((tool, dict(params)))
        if tool == "verify_state":
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"stateVersion": self.sv, "activeDocument": self.active_doc}}
        if tool == "open_new_assembly":
            self.doc_seq += 1
            self.active_doc = f"SubAsm{self.doc_seq}"
            self.sv += 1
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"stateVersion": self.sv, "activeDocument": self.active_doc}}
        if tool == "save_document":
            self.sv += 1
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"stateVersion": self.sv, "activeDocument": self.active_doc}}
        if tool == "close_document":
            self.sv += 1
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"stateVersion": self.sv, "activeDocument": "RootAsm"}}
        if tool == "activate_document":
            self.active_doc = params["title"]
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"stateVersion": self.sv, "activeDocument": self.active_doc}}
        if tool == "insert_component":
            self.sv += 1
            base = os.path.basename(params["file_path"])
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"stateVersion": self.sv, "activeDocument": self.active_doc, "features": [f"{base}-1"]}}
        raise AssertionError(f"unexpected tool {tool} {params}")


class TestV051NestedSubassembly(unittest.TestCase):
    def test_inline_subassembly_graph_builds_once_and_reuses_for_duplicate_occurrences(self):
        sub_graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "p1", "type": "component", "source": {"path": "C:/parts/tyre.SLDPRT"}, "transform": _IDENTITY_T, "fixed": True},
                {"id": "p2", "type": "component", "source": {"path": "C:/parts/motor.SLDPRT"}, "transform": _IDENTITY_T, "fixed": False},
            ],
        }
        root_graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "sub1", "type": "component", "subassembly_graph": sub_graph, "children": 2, "transform": _IDENTITY_T, "fixed": True},
                {"id": "sub2", "type": "component", "subassembly_graph": sub_graph, "children": 2, "transform": _IDENTITY_T, "fixed": False},
            ],
        }
        self.assertEqual(ir_schema.validate(root_graph), [])
        port = _FakeAsmPort()
        res = compiler.compile_and_run(port, root_graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())

        # Subassembly should only be opened & saved ONCE despite 2 occurrences (dedup cache!)
        open_asm_calls = [c for c in port.calls if c[0] == "open_new_assembly"]
        save_calls = [c for c in port.calls if c[0] == "save_document"]
        self.assertEqual(len(open_asm_calls), 1)
        self.assertEqual(len(save_calls), 1)
        saved_path = save_calls[0][1]["file_path"]
        self.assertTrue(saved_path.endswith(".SLDASM"))

        # Both root occurrences must insert the SAME saved .SLDASM path
        root_inserts = [c[1]["file_path"] for c in port.calls if c[0] == "insert_component" and c[1]["file_path"].endswith(".SLDASM")]
        self.assertEqual(root_inserts, [saved_path, saved_path])
        self.assertEqual(res.node_log[0].get("subassembly_built"), saved_path)
        self.assertEqual(res.node_log[1].get("subassembly_reused"), saved_path)

    def test_subassembly_artifact_file_loading(self):
        sub_graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "p1", "type": "component", "source": {"path": "C:/parts/10.SLDPRT"}, "transform": _IDENTITY_T, "fixed": True},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            art_path = os.path.join(td, "box.SLDASM.analysis.json")
            out_asm = os.path.join(td, "box_rebuilt.SLDASM")
            with open(art_path, "w", encoding="utf-8") as fh:
                json.dump({"document_type": "assembly", "ir": {"graph": sub_graph}}, fh)

            root_graph = {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": [
                    {"id": "box1", "type": "component", "subassembly_artifact": art_path, "save_as": out_asm, "transform": _IDENTITY_T, "fixed": True},
                ],
            }
            self.assertEqual(ir_schema.validate(root_graph), [])
            port = _FakeAsmPort()
            res = compiler.compile_and_run(port, root_graph)
            self.assertEqual(res.status, "COMPLETED", res.summary())
            save_calls = [c[1]["file_path"] for c in port.calls if c[0] == "save_document"]
            self.assertEqual(save_calls, [os.path.abspath(out_asm)])


if __name__ == "__main__":
    unittest.main()
