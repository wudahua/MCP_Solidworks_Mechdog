"""Unit tests for v0.13.0 Pure-IR Trio:
1. Arbitrary fixed tilted reference plane (sketch.ref.plane -> CreatePlaneFixed2)
2. Twisted sweep (sweep.twist_ctrl / twist_angle / twist_turns)
3. Exact B-Spline control points + order + knots (CreateSplinesByEqnParams2)
"""

import json
import math
import os
import sys
import unittest

_ADAPTER_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
_PYCOMP_PARENT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", "..", "compiler", "solidworks"))
for _p in (_ADAPTER_DIR, _PYCOMP_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler.ir_schema import validate
from pycompiler import lowering


class TestV0130PureIrTrio(unittest.TestCase):
    def test_fixed_arbitrary_tilted_plane_sketch_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "candela_tilted_plane",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch",
                    "ref": {
                        "plane": {
                            "origin": [-0.007071, 0.007071, 0.003],
                            "xdir": [-0.02699, -0.02699, -0.999271],
                            "ydir": [-0.707107, 0.707107, 0.0],
                        }
                    },
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
                },
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "depth": 0.015},
            ],
        }
        self.assertEqual(validate(graph), [])
        ops = lowering.lower_sketch(graph["nodes"][0])
        self.assertEqual(ops[0].tool, "add_reference_geometry")
        self.assertEqual(ops[0].params["type"], "plane")
        self.assertEqual(json.loads(ops[0].params["origin_json"]), [-0.007071, 0.007071, 0.003])
        self.assertEqual(ops[1].tool, "create_sketch")
        self.assertEqual(ops[1].params["plane"], lowering.FROM_PREV_FEATURE)

    def test_twisted_sweep_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "twisted_spring",
            "units": "meters",
            "nodes": [
                {"id": "path1", "type": "sketch", "ref": {"datum": "front"},
                 "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.10}]},
                {"id": "prof1", "type": "sketch", "ref": {"datum": "top"},
                 "profile": [{"kind": "circle", "cx": 0.018, "cy": 0.0, "diameter": 0.005}]},
                {"id": "sw1", "type": "sweep", "sketch": "prof1", "path": "path1",
                 "twist_ctrl": "constant_twist_along_path", "twist_turns": 5},
            ],
        }
        self.assertEqual(validate(graph), [])
        ops = lowering.lower_sweep(graph["nodes"][2])
        self.assertEqual(ops[0].tool, "extrude_feature")
        self.assertEqual(ops[0].params["twist_ctrl"], "constant_twist_along_path")
        self.assertAlmostEqual(ops[0].params["twist_angle"], 5.0 * 2.0 * math.pi, places=6)

    def test_bspline_control_points_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "bspline_cp_part",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [
                        {
                            "kind": "spline",
                            "order": 4,
                            "control_points": [0.0, 0.0, 0.01, 0.02, 0.03, 0.02, 0.04, 0.0],
                            "knots": [0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0],
                            "periodic": False,
                        },
                        {"kind": "line", "x1": 0.04, "y1": 0.0, "x2": 0.0, "y2": 0.0},
                    ],
                },
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "depth": 0.01},
            ],
        }
        self.assertEqual(validate(graph), [])
        ops = lowering.lower_sketch(graph["nodes"][0])
        sp_op = ops[1]
        self.assertEqual(sp_op.tool, "add_sketch_entity")
        self.assertEqual(sp_op.params["entity_type"], "spline")
        self.assertEqual(sp_op.params["order"], 4)
        self.assertEqual(len(sp_op.params["control_points"]), 8)
        self.assertEqual(len(sp_op.params["knots"]), 8)


if __name__ == "__main__":
    unittest.main()
