"""Offline unit tests for v0.5.0 Track B1 (revolve axis_ref, body patterns, shell face anchors) + B4-1/B4-2."""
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


class TestV050B1AndB4(unittest.TestCase):
    def test_revolve_axis_ref_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "rectangle", "cx": 0.015, "cy": 0.005, "width": 0.01, "height": 0.01}],
                },
                {
                    "id": "r1",
                    "type": "revolve",
                    "sketch": "s1",
                    "axis_ref": "Y",
                    "angle": 3.1415926535,
                    "merge_result": False,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_revolve(graph["nodes"][1])
        self.assertEqual(len(ops), 2)
        self.assertEqual(ops[0].tool, "add_reference_geometry")
        self.assertEqual(ops[0].params["type"], "axis")
        self.assertEqual(ops[1].tool, "extrude_feature")
        self.assertEqual(ops[1].params["axis_name"], lowering.FROM_PREV_FEATURE)
        self.assertIs(ops[1].params["merge_result"], False)

        # Direct named axis_ref emits single op
        ops_named = lowering.lower_revolve({
            "id": "r2", "type": "revolve", "sketch": "s1", "axis_ref": "Axis1", "angle": 1.5707963,
        })
        self.assertEqual(len(ops_named), 1)
        self.assertEqual(ops_named[0].params["axis_name"], "Axis1")

    def test_linear_and_circular_body_pattern_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "circle", "cx": 0.02, "cy": 0.0, "diameter": 0.005}],
                },
                {
                    "id": "b1",
                    "type": "extrude",
                    "sketch": "s1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "merge_result": False,
                },
                {
                    "id": "cp1",
                    "type": "circular_pattern",
                    "bodies": [0],
                    "axis": {"datums": ["front", "right"]},
                    "count": 4,
                    "angle_deg": 360.0,
                },
                {
                    "id": "lp1",
                    "type": "linear_pattern",
                    "bodies": ["Boss-Extrude1"],
                    "direction": "x",
                    "spacing": 0.02,
                    "count": 3,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        c_ops = lowering.lower_circular_pattern(graph["nodes"][2])
        self.assertEqual(c_ops[1].params["bodies_json"], "[0]")
        self.assertNotIn("feature_name", c_ops[1].params)
        l_ops = lowering.lower_linear_pattern(graph["nodes"][3])
        self.assertEqual(l_ops[0].params["bodies_json"], '["Boss-Extrude1"]')
        self.assertNotIn("feature_name", l_ops[0].params)

    def test_shell_remove_faces_geometric_anchors_schema_and_compile(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "ref": {"datum": "top"}, "width": 0.04, "depth": 0.04, "height": 0.02},
                {
                    "id": "sh1",
                    "type": "shell",
                    "thickness": 0.002,
                    "remove_faces": [{"near": [0.0, 0.02, 0.0]}, 5],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])

        class _Port:
            def __init__(self):
                self.sv = 1
                self.calls = []

            def get_state(self):
                return self.sv

            def execute(self, tool, params, sv):
                self.calls.append((tool, params))
                if tool == "analyze_model" and params.get("analysis_type") == "faces":
                    return {
                        "status": "COMPLETED",
                        "stateVersion": self.sv,
                        "cadState": {
                            "stateVersion": self.sv,
                            "activeDocument": "Part1",
                            "features": [json.dumps({
                                "faces": [
                                    {"i": 3, "planar": True, "normal": [0.0, 1.0, 0.0], "point": [0.0, 0.02, 0.0], "area": 0.0016},
                                ]
                            })],
                        },
                    }
                self.sv += 1
                return {
                    "status": "COMPLETED",
                    "stateVersion": self.sv,
                    "cadState": {"stateVersion": self.sv, "activeDocument": "Part1", "features": ["Feat1"]},
                }

        port = _Port()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        shell_calls = [p for t, p in port.calls if t == "shell_feature"]
        self.assertEqual(len(shell_calls), 1)
        self.assertEqual(shell_calls[0]["remove_face_indices"], "[3, 5]")

    def test_adapter_forwarding_axis_name_and_bodies_json(self):
        captured = []

        def fake_call(tool, params):
            captured.append((tool, params))
            return "COMPLETED"

        with patch.object(server, "_call", side_effect=fake_call):
            server.extrude_feature(feature_type="revolve", axis_name="Axis1", angle=180.0, merge_result=False)
            server.create_pattern(pattern_type="circular", bodies_json="[0]", axis_name="Axis1", count=6, angle=360.0)
        self.assertEqual(captured[0][1]["axis_name"], "Axis1")
        self.assertIs(captured[0][1]["merge_result"], False)
        self.assertEqual(captured[1][1]["bodies_json"], "[0]")


if __name__ == "__main__":
    unittest.main()
