"""Offline tests for Stage S1 (3D sketch + point + helix) and Stage S2 (guided/circular sweep + tangency loft)."""
from __future__ import annotations

import json
import math
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_COMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _COMPILER_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from pycompiler import compiler, ir_schema  # noqa: E402
import discovery  # noqa: E402
import server  # noqa: E402


class _MockPort:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._sk2d = 0
        self._sk3d = 0
        self._helix = 0

    def get_state(self) -> int:
        return 0

    def execute(self, tool: str, params: dict, state_version: int) -> dict:
        self.calls.append((tool, dict(params)))
        sv = state_version + 1
        cad: dict = {"stateVersion": sv}
        if tool == "create_sketch":
            self._sk2d += 1
            cad["activeSketch"] = f"草图{self._sk2d}"
            cad["features"] = []
        elif tool == "create_3d_sketch":
            self._sk3d += 1
            cad["activeSketch"] = f"3D草图{self._sk3d}"
            cad["features"] = [f"3D草图{self._sk3d}"]
        elif tool == "add_3d_sketch_entity":
            cad["features"] = [params.get("entity_type", "line")]
        elif tool == "create_helix":
            self._helix += 1
            cad["features"] = [f"螺旋线/涡状线{self._helix}"]
        elif tool == "add_reference_geometry":
            cad["features"] = [f"基准面{len(self.calls)}"]
        elif tool == "extrude_feature":
            cad["features"] = [f"Feat_{len(self.calls)}"]
        return {"status": "COMPLETED", "stateVersion": sv, "cadState": cad}


class StageS1S2SurfaceTests(unittest.TestCase):
    def test_s1_helix_and_s2_circular_sweep_spring(self):
        graph = {
            "schema_version": "0.9.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk_base",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "circle", "diameter": 0.02}],
                },
                {
                    "id": "hx1",
                    "type": "helix",
                    "sketch": "sk_base",
                    "defined_by": "pitch_and_revolution",
                    "pitch": 0.006,
                    "revolutions": 4.0,
                    "start_angle": math.pi / 2.0,
                    "clockwise": True,
                },
                {
                    "id": "spring",
                    "type": "sweep",
                    "path": "hx1",
                    "circular_diameter": 0.002,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = _MockPort()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)

        hx_call = next(p for t, p in port.calls if t == "create_helix")
        self.assertEqual(hx_call["defined_by"], "pitch_and_revolution")
        self.assertAlmostEqual(hx_call["start_angle_deg"], 90.0, places=4)
        self.assertTrue(hx_call["clockwise"])

        sw_call = next(p for t, p in port.calls if t == "extrude_feature")
        self.assertEqual(sw_call["feature_type"], "sweep")
        self.assertEqual(sw_call["path_sketch"], "螺旋线/涡状线1")
        self.assertAlmostEqual(sw_call["circular_diameter"], 0.002)

    def test_s1_3d_sketch_and_s2_guided_tangency_loft_with_point_profile(self):
        graph = {
            "schema_version": "0.9.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "p1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "circle", "diameter": 0.03}],
                },
                {
                    "id": "p2",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.05},
                    "profile": [{"kind": "point", "x": 0.0, "y": 0.0}],
                },
                {
                    "id": "g1",
                    "type": "sketch_3d",
                    "profile": [
                        {"kind": "line", "x1": 0.015, "y1": 0.0, "z1": 0.0, "x2": 0.0, "y2": 0.0, "z2": 0.05},
                        {"kind": "spline", "points": [0.0, 0.015, 0.0, 0.0, 0.01, 0.025, 0.0, 0.0, 0.05]},
                    ],
                },
                {
                    "id": "loft1",
                    "type": "loft",
                    "profiles": ["p1", "p2"],
                    "guide_curves": ["g1"],
                    "maintain_tangency": True,
                    "start_tangency": "normal_to_profile",
                    "end_tangency": "normal_to_profile",
                    "start_tangent_length": 1.0,
                    "end_tangent_length": 1.0,
                    "reverse_start_tangent": True,
                    "reverse_end_tangent": True,
                    "merge_result": False,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = _MockPort()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)

        # Verify 2D point entity emitted.
        pt_calls = [p for t, p in port.calls if t == "add_sketch_entity" and p.get("entity_type") == "point"]
        self.assertEqual(len(pt_calls), 1)

        # Verify 3D sketch runtime name preserved (not clobbered by add_3d_sketch_entity) and passed to loft.
        loft_call = next(p for t, p in port.calls if t == "extrude_feature" and p.get("feature_type") == "loft")
        self.assertEqual(json.loads(loft_call["profiles"]), ["草图1", "草图2"])
        self.assertEqual(json.loads(loft_call["guide_curves"]), ["3D草图1"])
        self.assertTrue(loft_call["maintain_tangency"])
        self.assertEqual(loft_call["start_tangency"], "normal_to_profile")
        self.assertTrue(loft_call["reverse_start_tangent"])
        self.assertFalse(loft_call["merge_result"])

    def test_invalid_s1_s2_ir_rejected(self):
        # circular_diameter and sketch are mutually exclusive on sweep.
        bad_sweep = {
            "units": "meters",
            "nodes": [
                {"id": "p", "type": "sketch", "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.05, "y2": 0}]},
                {"id": "c", "type": "sketch", "profile": [{"kind": "circle", "diameter": 0.005}]},
                {"id": "s", "type": "sweep", "sketch": "c", "path": "p", "circular_diameter": 0.005},
            ],
        }
        self.assertTrue(ir_schema.validate(bad_sweep))

        # 3D spline points must be multiple of 3 and >= 6.
        bad_3d = {
            "units": "meters",
            "nodes": [{"id": "s3", "type": "sketch_3d", "profile": [{"kind": "spline", "points": [0, 0, 0, 1]}]}],
        }
        self.assertTrue(ir_schema.validate(bad_3d))

        # Helix pitch_and_revolution missing pitch.
        bad_helix = {
            "units": "meters",
            "nodes": [
                {"id": "c", "type": "sketch", "profile": [{"kind": "circle", "diameter": 0.02}]},
                {"id": "h", "type": "helix", "sketch": "c", "defined_by": "pitch_and_revolution", "revolutions": 3},
            ],
        }
        self.assertTrue(ir_schema.validate(bad_helix))

    def test_discovery_finds_surface_tools_in_zh(self):
        cat = discovery.ToolCatalog.from_mcp(server.mcp)
        hx = [x["name"] for x in cat.search("螺旋", limit=5)]
        self.assertIn("create_helix", hx)
        sk3 = [x["name"] for x in cat.search("3d草图", limit=5)]
        self.assertIn("create_3d_sketch", sk3)


if __name__ == "__main__":
    unittest.main()
