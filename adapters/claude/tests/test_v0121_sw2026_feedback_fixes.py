"""Unit tests for v0.12.1 SW2026 feedback fixes:
1. brep_25d open-loop / intersection spline fail-closed downgrade & sketch.frame
2. surface_revolve IR schema + lowering
3. save_body_as_part DUMB_SOLID_COMPLIANCE_RISK warning
"""

import math
import os
import sys
import unittest
from unittest.mock import patch

_ADAPTER_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
_PYCOMP_PARENT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", "..", "compiler", "solidworks"))
for _p in (_ADAPTER_DIR, _PYCOMP_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import brep_25d
import server
from pycompiler.ir_schema import validate
from pycompiler import lowering


class TestV0121Sw2026FeedbackFixes(unittest.TestCase):
    def test_intersecting_hole_spline_loop_fails_closed(self):
        """Reproduces the exact SW2026 v0.11.0 report: FACE 0 outer loop contains a spline
        intersection edge; brep_25d must NOT emit an open contour as status='OK'."""
        faces = [
            {
                "i": 0, "body_index": 0, "planar": True, "kind": "plane", "area": 0.007,
                "normal": [0.0, -1.0, 0.0], "point": [0.0, 0.0, 0.02],
                "loops": [{
                    "is_outer": True, "edge_count": 6,
                    "edges": [
                        {"i": 0, "kind": "line", "start": [-0.05, 0.0, 0.003], "end": [-0.05, 0.0, 0.04]},
                        {"i": 1, "kind": "line", "start": [-0.05, 0.0, 0.003], "end": [-0.005197, 0.0, 0.003]},
                        {"i": 2, "kind": "spline", "start": [-0.005197, 0.0, 0.003], "end": [0.005197, 0.0, 0.003]},
                        {"i": 3, "kind": "line", "start": [0.005197, 0.0, 0.003], "end": [0.05, 0.0, 0.003]},
                        {"i": 4, "kind": "line", "start": [0.05, 0.0, 0.04], "end": [0.05, 0.0, 0.003]},
                        {"i": 5, "kind": "line", "start": [-0.05, 0.0, 0.04], "end": [0.05, 0.0, 0.04]},
                    ],
                }],
            },
            {
                "i": 1, "body_index": 0, "planar": True, "kind": "plane", "area": 0.007,
                "normal": [0.0, 1.0, 0.0], "point": [0.0, 0.02, 0.02],
                "loops": [{
                    "is_outer": True, "edge_count": 6,
                    "edges": [
                        {"i": 0, "kind": "line", "start": [-0.05, 0.02, 0.003], "end": [-0.05, 0.02, 0.04]},
                        {"i": 1, "kind": "line", "start": [-0.05, 0.02, 0.003], "end": [-0.005197, 0.02, 0.003]},
                        {"i": 2, "kind": "spline", "start": [-0.005197, 0.02, 0.003], "end": [0.005197, 0.02, 0.003]},
                        {"i": 3, "kind": "line", "start": [0.005197, 0.02, 0.003], "end": [0.05, 0.02, 0.003]},
                        {"i": 4, "kind": "line", "start": [0.05, 0.02, 0.04], "end": [0.05, 0.02, 0.003]},
                        {"i": 5, "kind": "line", "start": [-0.05, 0.02, 0.04], "end": [0.05, 0.02, 0.04]},
                    ],
                }],
            },
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="intersecting_holes_spline")
        self.assertNotEqual(res["status"], "OK")
        self.assertEqual(res["status"], "UNSUPPORTED_GEOMETRY")
        self.assertIsNone(res["ir_draft"])
        self.assertEqual(res["unsupported_edge_count"], 2)
        self.assertEqual(len(res["open_loops"]), 2)
        self.assertTrue(len(res["warnings"]) >= 2)
        self.assertTrue(len(res["validation_errors"]) >= 1)

    def test_clean_offset_sketch_emits_explicit_frame(self):
        faces = [
            {
                "i": 0, "planar": True, "kind": "plane", "area": 0.004,
                "normal": [0.0, 0.0, -1.0], "point": [0.0, 0.0, 0.0],
                "loops": [{
                    "is_outer": True, "edge_count": 4,
                    "edges": [
                        {"i": 0, "kind": "line", "start": [-0.05, -0.02, 0.0], "end": [0.05, -0.02, 0.0]},
                        {"i": 1, "kind": "line", "start": [0.05, -0.02, 0.0], "end": [0.05, 0.02, 0.0]},
                        {"i": 2, "kind": "line", "start": [0.05, 0.02, 0.0], "end": [-0.05, 0.02, 0.0]},
                        {"i": 3, "kind": "line", "start": [-0.05, 0.02, 0.0], "end": [-0.05, -0.02, 0.0]},
                    ],
                }],
            },
            {
                "i": 1, "planar": True, "kind": "plane", "area": 0.004,
                "normal": [0.0, 0.0, 1.0], "point": [0.0, 0.0, 0.01],
                "loops": [{
                    "is_outer": True, "edge_count": 4,
                    "edges": [
                        {"i": 0, "kind": "line", "start": [-0.05, -0.02, 0.01], "end": [0.05, -0.02, 0.01]},
                        {"i": 1, "kind": "line", "start": [0.05, -0.02, 0.01], "end": [0.05, 0.02, 0.01]},
                        {"i": 2, "kind": "line", "start": [0.05, 0.02, 0.01], "end": [-0.05, 0.02, 0.01]},
                        {"i": 3, "kind": "line", "start": [-0.05, 0.02, 0.01], "end": [-0.05, -0.02, 0.01]},
                    ],
                }],
            },
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="clean_with_frame")
        self.assertEqual(res["status"], "OK")
        sk0 = res["ir_draft"]["nodes"][0]
        self.assertIn("frame", sk0)
        self.assertEqual(sk0["frame"]["origin"], [0.0, 0.0, 0.005])
        self.assertEqual(sk0["frame"]["xdir"], [1.0, 0.0, 0.0])
        self.assertEqual(sk0["frame"]["ydir"], [0.0, 1.0, 0.0])

    def test_surface_revolve_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "thin_shell_revolve",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [
                        {"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.03, "y2": 0.04},
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.05, "construction": True},
                    ],
                },
                {
                    "id": "sr1", "type": "surface_revolve", "sketch": "sk1",
                    "angle": 2.0 * math.pi,
                    "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.05},
                },
                {
                    "id": "th1", "type": "thicken", "surface": "sr1",
                    "thickness": 0.004, "side": "side2", "merge_result": False,
                },
            ],
        }
        self.assertEqual(validate(graph), [])
        ops = lowering.lower_surface_revolve(graph["nodes"][1], sketch_name="Sketch1")
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "surface_feature")
        self.assertEqual(ops[0].params["feature_type"], "revolve")
        self.assertAlmostEqual(ops[0].params["angle"], 360.0, places=4)
        self.assertEqual(ops[0].params["sketch_name"], "Sketch1")

    def test_save_body_as_part_compliance_warning(self):
        with patch.object(server, "_call", return_value="COMPLETED | state_version=2 | document=a.SLDPRT"):
            out = server.save_body_as_part(0, "C:/tmp/body0.SLDPRT")
        self.assertIn("DUMB_SOLID_COMPLIANCE_RISK", out)


if __name__ == "__main__":
    unittest.main()
