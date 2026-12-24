"""v0.20.1 Direction B offline unit tests: crosscad-package/1 pure-IR assembly replay in SW."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_ADAPTER_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for d in (_ADAPTER_DIR, _COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import crosscad_package  # noqa: E402
import server  # noqa: E402
from pycompiler import compiler  # noqa: E402


class _FakePackagePort:
    def __init__(self):
        self.sv = 1
        self.active = "Assem1"
        self.calls = []
        self.inserted_paths = []
        self.saved_paths = []

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        if tool == "verify_state":
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active}}
        if tool == "open_new_part":
            self.sv += 1
            self.active = f"Part{self.sv}"
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active, "features": []}}
        if tool == "open_new_assembly":
            self.sv += 1
            self.active = f"Assem{self.sv}"
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active, "features": []}}
        if tool == "save_document":
            self.saved_paths.append(params["file_path"])
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active}}
        if tool == "close_document":
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": ""}}
        if tool == "activate_document":
            self.active = params["title"]
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": self.active}}
        if tool == "insert_component":
            self.sv += 1
            self.inserted_paths.append(params["file_path"])
            return {"status": "COMPLETED", "stateVersion": self.sv,
                    "cadState": {"activeDocument": self.active, "features": [f"comp-{len(self.inserted_paths)}"]}}
        self.sv += 1
        return {"status": "COMPLETED", "stateVersion": self.sv,
                "cadState": {"activeDocument": self.active, "features": [f"feat-{self.sv}"]}}


class TestV0201CrosscadPackageReplay(unittest.TestCase):
    def test_load_graph_input_auto_detects_package_root_and_part_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            part_ir = {
                "schema_version": "crosscad-ir/1.0",
                "units": "meters",
                "nodes": [{"id": "n1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.02}],
            }
            asm_ir = {
                "schema_version": "crosscad-ir/1.0",
                "kind": "assembly",
                "units": "meters",
                "nodes": [
                    {"id": "c1", "type": "component", "source": {"part_key": "p_box"}, "fixed": True,
                     "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                    {"id": "c2", "type": "component", "source": {"part_key": "p_box"}, "fixed": False,
                     "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0, 0, 1]},
                ],
            }
            crosscad_package.export_crosscad_package(
                tmp,
                parts=[{"part_key": "p_box", "source_name": "p_box.SLDPRT", "ir": part_ir, "baseline": {}}],
                assemblies=[{"asm_key": "top_asm", "source_name": "top_asm.SLDASM", "ir": asm_ir, "baseline": {}}],
            )
            asm_file = os.path.join(tmp, "assemblies", "top_asm.ir.json")
            # No explicit base_dir: _load_graph_input should detect package root via manifest.json
            loaded, err = server._load_graph_input(graph_file=asm_file)
            self.assertEqual(err, "")
            expected_part_ir = os.path.normpath(os.path.join(tmp, "parts", "p_box.ir.json"))
            self.assertEqual(loaded["nodes"][0]["source"]["path"], expected_part_ir)
            self.assertEqual(loaded["nodes"][1]["source"]["path"], expected_part_ir)

            # Compile & run on mock port: p_box should be built ONCE and reused for c2
            port = _FakePackagePort()
            res = compiler.compile_and_run(port, loaded)
            self.assertEqual(res.status, "COMPLETED", res.error)
            self.assertEqual(len(port.saved_paths), 1)
            self.assertTrue(port.saved_paths[0].endswith(".SLDPRT"))
            self.assertEqual(len(port.inserted_paths), 2)
            self.assertEqual(port.inserted_paths[0], port.saved_paths[0])
            self.assertEqual(port.inserted_paths[1], port.saved_paths[0])


if __name__ == "__main__":
    unittest.main()
