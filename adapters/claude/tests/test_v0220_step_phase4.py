"""v0.22.0 offline unit tests (STEP Phase 4 — L4->L5 + multi-part assembly skeleton + step_to_sldprt MCP tool)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "cad-planner"))

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
import discovery  # noqa: E402
import server  # noqa: E402
from step_reverse import pipeline, quiddity_adapter  # noqa: E402


class TestV0220QuiddityPhase4(unittest.TestCase):
    def test_cbore_csink_and_polygonal_prismatic_pocket(self):
        rec = {
            "plates": [{
                "thickness": 20.0,
                "z_lo": 0.0, "z_hi": 20.0,
                "body_key": [0.0, 0.0, 0.0, 100.0, 80.0, 20.0],
            }],
            "holes": [
                {
                    "axis": [0, 0, -1],
                    "location": [25.0, 40.0, 20.0],
                    "diameter": 8.0,
                    "depth": 20.0,
                    "bottom": "through",
                    "cbore": {"diameter": 14.0, "depth": 6.0},
                    "csink": None,
                },
                {
                    "axis": [0, 0, -1],
                    "location": [75.0, 40.0, 20.0],
                    "diameter": 6.0,
                    "depth": 20.0,
                    "bottom": "through",
                    "cbore": None,
                    "csink": {"diameter": 12.0, "angle": 90.0},
                },
            ],
            "prismatic_pockets": [
                {
                    "axis": "z",
                    "at": [50.0, 40.0, 20.0],
                    "depth": 5.0,
                    "open_sign": 1,
                    "sides": 6,
                    "section": [
                        [50.0, 35.0], [54.33, 37.5], [54.33, 42.5],
                        [50.0, 45.0], [45.67, 42.5], [45.67, 37.5],
                    ],
                }
            ],
        }
        nodes, _ = quiddity_adapter._build_prismatic_ir_nodes(rec, [], [])
        circle_sketches = [
            n for n in nodes
            if n["type"] == "sketch" and len(n["profile"]) == 1 and n["profile"][0]["kind"] == "circle"
        ]
        # 2 pilot holes + 1 counterbore cut = 3 circle sketches
        self.assertEqual(len(circle_sketches), 3)
        diams = sorted(round(s["profile"][0]["diameter"], 6) for s in circle_sketches)
        self.assertEqual(diams, [0.006, 0.008, 0.014])

        # Countersink generates a circle-rim chamfer modifier
        chamfers = [n for n in nodes if n["type"] == "chamfer"]
        self.assertEqual(len(chamfers), 1)
        self.assertAlmostEqual(chamfers[0]["distance"], 0.003, places=6)
        self.assertEqual(chamfers[0]["edges"][0]["kind"], "circle")

        # Hexagonal prismatic_pocket generates a 6-line sketch + blind cut
        poly_sketches = [n for n in nodes if n["type"] == "sketch" and len(n["profile"]) == 6]
        self.assertEqual(len(poly_sketches), 1)

    def test_extract_step_assembly_skeleton_transforms_mm_to_m(self):
        fake_parts_resp = {
            "format": "quiddity-parts",
            "version": 2,
            "parts": [
                {
                    "part": 0,
                    "name": "Wheel Base",
                    "faces": 37,
                    "edges": 94,
                    "placements": [
                        [
                            [1.0, 0.0, 0.0, 150.0],
                            [0.0, 0.0, -1.0, -25.0],
                            [0.0, 1.0, 0.0, 10.0],
                        ],
                        [
                            [1.0, 0.0, 0.0, -150.0],
                            [0.0, 1.0, 0.0, 0.0],
                            [0.0, 0.0, 1.0, 0.0],
                        ],
                    ],
                },
                {
                    "part": 1,
                    "name": "Axle",
                    "faces": 12,
                    "edges": 18,
                    "placements": [
                        [
                            [1.0, 0.0, 0.0, 0.0],
                            [0.0, 1.0, 0.0, 0.0],
                            [0.0, 0.0, 1.0, 50.0],
                        ]
                    ],
                },
            ],
        }
        with tempfile.NamedTemporaryFile(suffix=".step", delete=False) as tf:
            tmp_step = tf.name
        try:
            with mock.patch.object(quiddity_adapter, "_quiddity", mock.MagicMock(parts=mock.MagicMock(return_value=fake_parts_resp))):
                skel = quiddity_adapter.extract_step_assembly_skeleton(tmp_step)
            self.assertTrue(skel["available"])
            self.assertTrue(skel["is_multi_part"])
            self.assertEqual(skel["part_count"], 2)
            self.assertEqual(skel["instance_count"], 3)
            nodes = skel["assembly_ir_skeleton"]["nodes"]
            self.assertEqual(len(nodes), 3)
            self.assertEqual(nodes[0]["source"]["path"], "parts/Wheel_Base.ir.json")
            self.assertEqual(nodes[0]["transform"], [1.0, 0.0, 0.0, 0.0, 0.0, -1.0, 0.0, 1.0, 0.0, 0.15, -0.025, 0.01, 1.0])
            self.assertEqual(nodes[2]["source"]["path"], "parts/Axle.ir.json")
            self.assertEqual(nodes[2]["transform"][9:12], [0.0, 0.0, 0.05])
        finally:
            os.remove(tmp_step)


class TestV0220StepToSldprtTool(unittest.TestCase):
    def test_tool_registered_and_categorized(self):
        tools = {t.name for t in server.mcp._tool_manager.list_tools()}
        self.assertIn("step_to_sldprt", tools)
        self.assertEqual(discovery.TOOL_CATEGORIES.get("step_to_sldprt"), "ir_primary")

    def test_missing_file_fails_closed(self):
        with self.assertRaises(ToolError) as ctx:
            server.step_to_sldprt(r"C:\does_not_exist\missing.step")
        self.assertIn("FILE_NOT_FOUND", str(ctx.exception))

    def test_multi_part_step_auto_returns_assembly_skeleton(self):
        with tempfile.NamedTemporaryFile(suffix=".step", delete=False) as tf:
            tmp_step = tf.name
        try:
            fake_skel = {
                "available": True,
                "step_path": tmp_step,
                "part_count": 3,
                "instance_count": 5,
                "is_multi_part": True,
                "parts": [],
                "assembly_ir_skeleton": {"ir_version": "0.1", "kind": "assembly", "units": "meters", "nodes": []},
            }
            with mock.patch.object(quiddity_adapter, "extract_step_assembly_skeleton", return_value=fake_skel):
                out = server.step_to_sldprt(tmp_step)
            self.assertIn("mode=multi_part_assembly_skeleton", out)
            self.assertIn('"instance_count": 5', out)
        finally:
            os.remove(tmp_step)

    def test_single_part_step_runs_l5_pipeline(self):
        with tempfile.NamedTemporaryFile(suffix=".step", delete=False) as tf:
            tmp_step = tf.name
        try:
            fake_skel = {"available": True, "is_multi_part": False, "part_count": 1, "instance_count": 1}
            fake_rep = {
                "supported": True,
                "achieved_level": "L5",
                "sketch_mode": "fully_defined",
                "geometry": {"verdict": "PASS_STRICT_EXTENDED", "dV": "0.0000%"},
                "ir_draft": {"nodes": [{"id": "s1", "type": "sketch"}]},
            }
            with mock.patch.object(quiddity_adapter, "extract_step_assembly_skeleton", return_value=fake_skel), \
                 mock.patch.object(pipeline, "run_step_to_sldprt", return_value=fake_rep) as m_run:
                out = server.step_to_sldprt(tmp_step)
            self.assertIn("COMPLETED | level=L5 | verdict=PASS_STRICT_EXTENDED", out)
            self.assertEqual(m_run.call_args.kwargs.get("sketch_mode"), "fully_defined")
        finally:
            os.remove(tmp_step)


if __name__ == "__main__":
    unittest.main()
