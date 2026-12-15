"""Offline unit tests for v0.5.7: automatic canonical-datum frame compensation when offset sketch axes flip."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PYCOMPILER_DIR = ROOT / "compiler" / "solidworks"
if str(PYCOMPILER_DIR) not in sys.path:
    sys.path.insert(0, str(PYCOMPILER_DIR))

from pycompiler.compiler import compile_and_run


class _FlippedOffsetPort:
    """Fake execution port returning a flipped measured_frame (xdir=[-1,0,0]) on front offset sketch."""

    def __init__(self, measured_frame: dict) -> None:
        self.measured_frame = measured_frame
        self.calls: list[tuple[str, dict]] = []
        self._sv = 0

    def get_state(self) -> dict:
        return {"stateVersion": self._sv, "activeDocument": "Part1"}

    def execute(self, tool: str, params: dict, state_version: int = 0) -> dict:
        self.calls.append((tool, dict(params)))
        self._sv += 1
        if tool == "analyze_model" and params.get("analysis_type") == "faces":
            return {
                "status": "COMPLETED",
                "stateVersion": self._sv,
                "cadState": {
                    "features": [
                        '{"faces":[{"i":0,"planar":true,"normal":[0,0,-1],"point":[0,0,-0.000007],"area":0.001}]}'
                    ]
                },
            }
        if tool == "create_sketch":
            return {
                "status": "COMPLETED",
                "stateVersion": self._sv,
                "cadState": {"activeDocument": "Part1", "activeSketch": "Sketch2", "features": ["Sketch2"]},
                "result_geometry": {"frame": self.measured_frame},
            }
        return {
            "status": "COMPLETED",
            "stateVersion": self._sv,
            "cadState": {"activeDocument": "Part1", "features": [f"{tool}_feat"]},
        }


class V057OffsetFrameCompensationTest(unittest.TestCase):
    def test_front_offset_sketch_flipped_xdir_auto_compensates_all_primitives(self) -> None:
        # Exact reproduction of SW2026 gripper report: front offset=-0.011mm snaps to -Z face
        # where SolidWorks reports xdir=[-1,0,0], ydir=[0,1,0].
        measured = {"origin": [0.0, 0.0, -7e-6], "xdir": [-1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
        port = _FlippedOffsetPort(measured)
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n3",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": -0.000011},
                    "profile": [
                        {"kind": "line", "x1": 0.005, "y1": 0.010, "x2": 0.015, "y2": 0.010},
                        {"kind": "circle", "diameter": 0.004, "cx": 0.0075, "cy": 0.010},
                        {"kind": "arc", "cx": 0.010, "cy": 0.010, "x1": 0.012, "y1": 0.010, "x2": 0.010, "y2": 0.012, "dir": 1},
                    ],
                },
                {"id": "n4", "type": "extrude", "sketch": "n3", "operation": "cut", "end": "mid_plane", "depth": 0.014},
            ],
        }
        res = compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED")
        entity_calls = [p for t, p in port.calls if t == "add_sketch_entity"]
        self.assertEqual(len(entity_calls), 3)

        # x coordinates must be negated to land on model +X when measured xdir=[-1,0,0]; y unchanged.
        line_p = entity_calls[0]
        self.assertAlmostEqual(line_p["x1"], -0.005, places=9)
        self.assertAlmostEqual(line_p["y1"], 0.010, places=9)
        self.assertAlmostEqual(line_p["x2"], -0.015, places=9)
        self.assertAlmostEqual(line_p["y2"], 0.010, places=9)

        circle_p = entity_calls[1]
        self.assertAlmostEqual(circle_p["cx"], -0.0075, places=9)
        self.assertAlmostEqual(circle_p["cy"], 0.010, places=9)

        # Mirror transform must also flip arc sweep direction (1 -> -1).
        arc_p = entity_calls[2]
        self.assertAlmostEqual(arc_p["cx"], -0.010, places=9)
        self.assertEqual(arc_p["direction"], -1)

        # Structured compensation record & warning present
        self.assertTrue(any("SKETCH_AXIS_FLIPPED_COMPENSATED" in w for w in res.warnings))
        n3_log = [r for r in res.node_log if r["id"] == "n3"][0]
        self.assertEqual(n3_log["frame_compensation"]["code"], "SKETCH_AXIS_FLIPPED_COMPENSATED")
        self.assertTrue(n3_log["frame_compensation"]["mirrored"])

    def test_front_offset_sketch_unflipped_leaves_coords_verbatim(self) -> None:
        measured = {"origin": [0.0, 0.0, 0.005], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
        port = _FlippedOffsetPort(measured)
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.005},
                    "profile": [{"kind": "circle", "diameter": 0.006, "cx": 0.010, "cy": 0.020}],
                },
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "depth": 0.010},
            ],
        }
        res = compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED")
        circle_p = [p for t, p in port.calls if t == "add_sketch_entity"][0]
        self.assertAlmostEqual(circle_p["cx"], 0.010, places=9)
        self.assertAlmostEqual(circle_p["cy"], 0.020, places=9)
        n1_log = [r for r in res.node_log if r["id"] == "n1"][0]
        self.assertNotIn("frame_compensation", n1_log)


if __name__ == "__main__":
    unittest.main()
