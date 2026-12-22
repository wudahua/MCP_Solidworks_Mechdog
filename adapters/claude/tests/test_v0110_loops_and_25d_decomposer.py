"""Unit tests for v0.11.0 B-rep loops extraction & 2.5D dumb-solid decomposer."""

import json
import os
import sys
import unittest
from unittest.mock import patch

_ADAPTER_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import brep_25d
import server


def _rect_loop_z(x0, x1, y0, y1, z, is_outer=True):
    return {
        "is_outer": is_outer,
        "edge_count": 4,
        "edges": [
            {"i": 0, "kind": "line", "start": [x0, y0, z], "end": [x1, y0, z], "mid": [(x0 + x1) / 2, y0, z]},
            {"i": 1, "kind": "line", "start": [x1, y0, z], "end": [x1, y1, z], "mid": [x1, (y0 + y1) / 2, z]},
            {"i": 2, "kind": "line", "start": [x1, y1, z], "end": [x0, y1, z], "mid": [(x0 + x1) / 2, y1, z]},
            {"i": 3, "kind": "line", "start": [x0, y1, z], "end": [x0, y0, z], "mid": [x0, (y0 + y1) / 2, z]},
        ],
    }


def _circle_loop_z(cx, cy, z, r, is_outer=False):
    return {
        "is_outer": is_outer,
        "edge_count": 1,
        "edges": [
            {
                "i": 0,
                "kind": "circle",
                "center": [cx, cy, z],
                "axis": [0.0, 0.0, 1.0],
                "radius": r,
                "start": [cx + r, cy, z],
                "end": [cx + r, cy, z],
                "mid": [cx - r, cy, z],
            }
        ],
    }


def _make_stepped_block_with_holes_z():
    """Base 100x60mm (z=0..10mm), top boss 40x30mm (z=10..25mm), axial Ø12 through-hole,
    plus transverse Ø6 through-hole along X at (y=0, z=5mm)."""
    faces = [
        # Bottom cap z=0 (n=-Z)
        {
            "i": 0, "planar": True, "kind": "plane", "area": 0.006,
            "normal": [0.0, 0.0, -1.0], "point": [0.0, 0.0, 0.0],
            "loops": [_rect_loop_z(-0.05, 0.05, -0.03, 0.03, 0.0, True), _circle_loop_z(0.0, 0.0, 0.0, 0.006, False)],
        },
        # Step cap z=0.01 (n=+Z): outer 100x60, inner boss footprint 40x30
        {
            "i": 1, "planar": True, "kind": "plane", "area": 0.0048,
            "normal": [0.0, 0.0, 1.0], "point": [0.04, 0.02, 0.01],
            "loops": [_rect_loop_z(-0.05, 0.05, -0.03, 0.03, 0.01, True), _rect_loop_z(-0.02, 0.02, -0.015, 0.015, 0.01, False)],
        },
        # Top cap z=0.025 (n=+Z): outer 40x30, inner hole Ø12
        {
            "i": 2, "planar": True, "kind": "plane", "area": 0.00108,
            "normal": [0.0, 0.0, 1.0], "point": [0.015, 0.01, 0.025],
            "loops": [_rect_loop_z(-0.02, 0.02, -0.015, 0.015, 0.025, True), _circle_loop_z(0.0, 0.0, 0.025, 0.006, False)],
        },
        # Axial hole cylinder
        {
            "i": 3, "planar": False, "kind": "cylinder", "area": 0.00094,
            "origin": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0], "radius": 0.006,
            "loops": [_circle_loop_z(0.0, 0.0, 0.0, 0.006, True), _circle_loop_z(0.0, 0.0, 0.025, 0.006, True)],
        },
        # X-walls at x=-0.05 and x=+0.05 with inner transverse hole Ø6 at (y=0, z=0.005)
        {
            "i": 4, "planar": True, "kind": "plane", "area": 0.0006,
            "normal": [-1.0, 0.0, 0.0], "point": [-0.05, 0.0, 0.005],
            "loops": [
                {
                    "is_outer": False,
                    "edge_count": 1,
                    "edges": [{"i": 0, "kind": "circle", "center": [-0.05, 0.0, 0.005], "axis": [1.0, 0.0, 0.0], "radius": 0.003}],
                }
            ],
        },
        {
            "i": 5, "planar": True, "kind": "plane", "area": 0.0006,
            "normal": [1.0, 0.0, 0.0], "point": [0.05, 0.0, 0.005],
            "loops": [
                {
                    "is_outer": False,
                    "edge_count": 1,
                    "edges": [{"i": 0, "kind": "circle", "center": [0.05, 0.0, 0.005], "axis": [1.0, 0.0, 0.0], "radius": 0.003}],
                }
            ],
        },
        # Transverse X cylinder
        {
            "i": 6, "planar": False, "kind": "cylinder", "area": 0.00188,
            "origin": [0.0, 0.0, 0.005], "axis": [1.0, 0.0, 0.0], "radius": 0.003,
            "loops": [
                {"is_outer": True, "edge_count": 1, "edges": [{"i": 0, "kind": "circle", "center": [-0.05, 0.0, 0.005], "radius": 0.003}]},
                {"is_outer": True, "edge_count": 1, "edges": [{"i": 0, "kind": "circle", "center": [0.05, 0.0, 0.005], "radius": 0.003}]},
            ],
        },
    ]
    return {"face_count": len(faces), "total_face_count": len(faces), "faces": faces}


class TestV0110LoopsAnd25DDecomposer(unittest.TestCase):
    def test_stepped_block_with_axial_and_transverse_holes(self):
        payload = _make_stepped_block_with_holes_z()
        res = brep_25d.decompose_25d(payload, name="stepped_demo", precision=6)

        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["principal_axis"], "z")
        self.assertEqual(res["datum"], "front")
        self.assertEqual(res["levels"], [0.0, 0.01, 0.025])
        self.assertEqual(res["slab_count"], 2)
        self.assertEqual(len(res["axial_holes"]), 1)
        self.assertTrue(res["axial_holes"][0]["through"])
        self.assertAlmostEqual(res["axial_holes"][0]["diameter"], 0.012, places=6)

        self.assertEqual(len(res["transverse_holes"]), 1)
        th = res["transverse_holes"][0]
        self.assertEqual(th["axis"], "x")
        self.assertEqual(th["datum"], "right")
        self.assertTrue(th["through"])
        self.assertAlmostEqual(th["diameter"], 0.006, places=6)
        # Right plane u = -z, v = y => (-0.005, 0.0)
        self.assertAlmostEqual(th["cx"], -0.005, places=6)
        self.assertAlmostEqual(th["cy"], 0.0, places=6)

        # Schema validation must pass with 0 errors
        self.assertEqual(res["validation_errors"], [])
        ir = res["ir_draft"]
        self.assertEqual(ir["schema_version"], "0.8.0-mechdog-draft")
        self.assertTrue(ir["prefer_plane"])
        # 2 slabs + 1 axial hole + 1 transverse hole = 4 sketch+extrude pairs = 8 nodes
        self.assertEqual(len(ir["nodes"]), 8)
        self.assertEqual(ir["nodes"][0]["ref"]["datum"], "front")
        self.assertAlmostEqual(ir["nodes"][0]["ref"]["offset"], 0.005, places=6)

    def test_split_semicircle_arc_hole_recognition(self):
        # SolidWorks splits circular holes into two 180-deg 'arc' edges sharing center/radius
        payload = _make_stepped_block_with_holes_z()
        split_hole_loop = {
            "is_outer": False,
            "edge_count": 2,
            "edges": [
                {"i": 0, "kind": "arc", "center": [0.0, 0.0, 0.0], "radius": 0.006,
                 "start": [0.006, 0.0, 0.0], "mid": [0.0, 0.006, 0.0], "end": [-0.006, 0.0, 0.0]},
                {"i": 1, "kind": "arc", "center": [0.0, 0.0, 0.0], "radius": 0.006,
                 "start": [-0.006, 0.0, 0.0], "mid": [0.0, -0.006, 0.0], "end": [0.006, 0.0, 0.0]},
            ],
        }
        payload["faces"][0]["loops"][1] = split_hole_loop
        payload["faces"][2]["loops"][1] = split_hole_loop
        res = brep_25d.decompose_25d(payload, name="split_arc_demo")
        self.assertEqual(res["status"], "OK")
        self.assertEqual(len(res["axial_holes"]), 1)
        self.assertAlmostEqual(res["axial_holes"][0]["diameter"], 0.012, places=6)

    def test_y_axis_principal_detection(self):
        # Simple plate extruded along Y (Top Plane): y=0..0.02, 80x40 in X-Z
        faces = [
            {
                "i": 0, "planar": True, "kind": "plane", "area": 0.0032,
                "normal": [0.0, -1.0, 0.0], "point": [0.0, 0.0, 0.0],
                "loops": [{
                    "is_outer": True, "edge_count": 4,
                    "edges": [
                        {"i": 0, "kind": "line", "start": [-0.04, 0.0, -0.02], "end": [0.04, 0.0, -0.02]},
                        {"i": 1, "kind": "line", "start": [0.04, 0.0, -0.02], "end": [0.04, 0.0, 0.02]},
                        {"i": 2, "kind": "line", "start": [0.04, 0.0, 0.02], "end": [-0.04, 0.0, 0.02]},
                        {"i": 3, "kind": "line", "start": [-0.04, 0.0, 0.02], "end": [-0.04, 0.0, -0.02]},
                    ],
                }],
            },
            {
                "i": 1, "planar": True, "kind": "plane", "area": 0.0032,
                "normal": [0.0, 1.0, 0.0], "point": [0.0, 0.02, 0.0],
                "loops": [{
                    "is_outer": True, "edge_count": 4,
                    "edges": [
                        {"i": 0, "kind": "line", "start": [-0.04, 0.02, -0.02], "end": [0.04, 0.02, -0.02]},
                        {"i": 1, "kind": "line", "start": [0.04, 0.02, -0.02], "end": [0.04, 0.02, 0.02]},
                        {"i": 2, "kind": "line", "start": [0.04, 0.02, 0.02], "end": [-0.04, 0.02, 0.02]},
                        {"i": 3, "kind": "line", "start": [-0.04, 0.02, 0.02], "end": [-0.04, 0.02, -0.02]},
                    ],
                }],
            },
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="plate_y")
        self.assertEqual(res["principal_axis"], "y")
        self.assertEqual(res["datum"], "top")
        self.assertEqual(res["slab_count"], 1)
        self.assertEqual(res["validation_errors"], [])

    def test_server_analyze_model_decompose_25d_wiring(self):
        payload = _make_stepped_block_with_holes_z()
        fake_resp = {
            "status": "COMPLETED",
            "stateVersion": 1,
            "cadState": {
                "activeDocument": "DumbSolid.SLDPRT",
                "features": [json.dumps(payload)],
            },
        }
        with patch.object(server, "_call_raw", return_value=fake_resp) as mock_raw:
            out = server.analyze_model(analysis_type="decompose_25d", precision=6)
        mock_raw.assert_called_once()
        args, kwargs = mock_raw.call_args
        self.assertEqual(args[0], "analyze_model")
        self.assertEqual(args[1]["analysis_type"], "loops")
        parsed = json.loads(out)
        self.assertEqual(parsed["status"], "OK")
        self.assertEqual(parsed["ir_draft"]["name"], "DumbSolid")
        self.assertEqual(parsed["source_face_count"], 7)


if __name__ == "__main__":
    unittest.main()
