"""Offline unit tests for v0.15.1: Wave S5-B (surface_cut, split_line, move_face, var_fillet)."""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", ".."))
_PYCOMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _PYCOMPILER_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from pycompiler import compiler as pycompiler, ir_schema  # noqa: E402
import server  # noqa: E402


class _FakePort:
    def __init__(self):
        self.sv = 0
        self.calls = []

    def get_state(self):
        return {"stateVersion": self.sv, "activeDocument": "PartS5B"}

    def execute(self, tool, params, state_version):
        self.calls.append((tool, params))
        self.sv += 1
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"activeDocument": "PartS5B", "features": [f"{tool}_{self.sv}"]},
        }


class WaveS5BTopologyV0151Tests(unittest.TestCase):
    def test_validate_and_compile_all_4_wave_s5b_nodes(self):
        g = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.06, "depth": 0.04, "height": 0.03},
                {
                    "id": "sk_surf", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": -0.04, "y1": 0.015, "x2": 0.04, "y2": 0.025}],
                },
                {
                    "id": "se1", "type": "surface_extrude", "sketch": "sk_surf",
                    "depth": 0.06, "mid_plane": True,
                },
                {"id": "sc1", "type": "surface_cut", "surface": "se1", "flip": False},
                {
                    "id": "sk_split", "type": "sketch", "ref": {"datum": "top", "offset": 0.03, "prefer_plane": True},
                    "profile": [{"kind": "line", "x1": -0.03, "y1": 0.0, "x2": 0.03, "y2": 0.0}],
                },
                {"id": "sl1", "type": "split_line", "sketch": "sk_split", "face_indices": [0]},
                {"id": "mf1", "type": "move_face", "face_indices": [1], "move_type": "offset", "distance": 0.003},
                {"id": "vf1", "type": "var_fillet", "edge_indices": [0], "radii": [0.002, 0.005]},
            ],
        }
        errs = ir_schema.validate(g)
        self.assertEqual(errs, [], f"Unexpected IR errors: {errs}")
        port = _FakePort()
        res = pycompiler.compile_and_run(port, g)
        self.assertEqual(res.status, "COMPLETED", res.error)
        ops = [p.get("operation") for t, p in port.calls if t == "surface_finish_feature"]
        self.assertEqual(ops, ["surface_cut", "split_line", "move_face", "var_fillet"])

    def test_validation_rejects_invalid_wave_s5b_nodes(self):
        g_bad = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "sc", "type": "surface_cut", "surface": "missing"},
                {"id": "sl", "type": "split_line", "sketch": "missing", "face_indices": []},
                {"id": "mf", "type": "move_face", "face_indices": [0], "move_type": "offset", "distance": 0.0},
                {"id": "vf", "type": "var_fillet", "edge_indices": [0], "radii": [0.002]},
            ],
        }
        errs = ir_schema.validate(g_bad)
        self.assertGreaterEqual(len(errs), 5, errs)

    def test_server_forwarding_wave_s5b(self):
        captured = []
        with patch.object(server, "_call", side_effect=lambda t, p: (captured.append((t, p)), "OK")[1]):
            server.surface_finish_feature(operation="surface_cut", surface_body="Surf1", flip=True)
            server.surface_finish_feature(operation="split_line", sketch_name="Sketch1", face_indices="[0]")
            server.surface_finish_feature(operation="move_face", move_type="offset", face_indices="[1]", distance=0.004)
            server.surface_finish_feature(operation="var_fillet", edge_indices="[0]", radii="[0.002,0.005]")
        self.assertEqual([c[1]["operation"] for c in captured], ["surface_cut", "split_line", "move_face", "var_fillet"])


if __name__ == "__main__":
    unittest.main()
