"""Offline unit tests for v0.5.4: Gram-Schmidt transform, rotation_order, measured_frame echo, discard_on_failure."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compiler, ir_schema, lowering  # noqa: E402
import server  # noqa: E402


class TestV054TransformAndFrame(unittest.TestCase):
    def test_component_column_major_rotation_order_transposes(self):
        # Column-major 90 deg about Z: col0=[0,1,0], col1=[-1,0,0], col2=[0,0,1]
        col_major = [0, 1, 0, -1, 0, 0, 0, 0, 1, 0.1, 0.2, 0.3, 1.0]
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "c1",
                    "type": "component",
                    "source": {"path": "C:/p.SLDPRT"},
                    "transform": col_major,
                    "rotation_order": "column_major",
                    "fixed": True,
                }
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_component(graph["nodes"][0])
        tr_out = json.loads(ops[0].params["transform_json"])
        # Expected row-major: row0=[0,-1,0], row1=[1,0,0], row2=[0,0,1]
        self.assertEqual(tr_out, [0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.1, 0.2, 0.3, 1.0])

    def test_omitted_frame_warning_echoes_measured_frame_and_axis_flipped(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.01},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
                }
            ],
        }

        class _Port:
            def __init__(self):
                self.sv = 1

            def get_state(self):
                return self.sv

            def execute(self, tool, params, sv):
                if tool == "analyze_model":
                    return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"features": [json.dumps({"faces": []})]}}
                self.sv += 1
                resp = {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"stateVersion": self.sv, "activeDocument": "Part1", "features": ["Plane1"]}}
                if tool == "create_sketch":
                    resp["result_geometry"] = {"frame": {"origin": [0, 0, 0.01], "xdir": [-1, 0, 0], "ydir": [0, 1, 0]}}
                return resp

        res = compiler.compile_and_run(_Port(), graph)
        self.assertEqual(res.status, "COMPLETED")
        self.assertTrue(any("measured_frame=" in w and "axis_flipped=true!" in w for w in res.warnings), res.warnings)

    def test_discard_on_failure_closes_opened_document(self):
        closed = []

        def fake_call_raw(tool, params):
            if tool == "open_new_part":
                return {"status": "COMPLETED", "cadState": {"activeDocument": "TempFailedPart"}}
            if tool == "close_document":
                closed.append(params.get("document") or params.get("title"))
                return {"status": "COMPLETED", "cadState": {}}
            raise AssertionError(f"unexpected {tool}")

        fake_res = compiler.CompileResult()
        fake_res.status = "FAILED"
        fake_res.error = {"code": "EXTRUSION_FAILED", "message": "boom", "node_id": "n2", "node_type": "extrude"}

        with patch.object(server, "_call_raw", side_effect=fake_call_raw), \
             patch("ir_execution_port.run_feature_graph", return_value=fake_res), \
             patch.object(server, "_resync_state_version", return_value=2):
            text, ok, _sv = server._run_graph(
                {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": []},
                fresh_document=True,
                discard_on_failure=True,
            )
        self.assertEqual(closed, ["TempFailedPart"])
        self.assertIn("discarded_failed_document=TempFailedPart", text)

    def test_csharp_native_transform_uses_gram_schmidt(self):
        cs_path = os.path.join(
            _REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.AssemblyWrite.cs"
        )
        with open(cs_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("Gram-Schmidt", src)
        self.assertIn("not right-handed orthonormal", src)


if __name__ == "__main__":
    unittest.main()
