"""Unit tests for v0.12.2 field fixes across SW2024 SP4 and SW2026 SP0."""

import json
import os
import sys
import tempfile
import unittest

_ADAPTER_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import brep_25d
import server
import thin_ir_mapper


class TestV0122FieldFixes(unittest.TestCase):
    def test_closed_circular_spline_inner_loop_recognized_as_circle(self):
        """Reproduces exact SW2026 FACE 0 loop 1 fixture: single closed 'spline' edge
        with start==end, antipodal mid, length ~= pi * D must be recognized as circle (status=OK)."""
        faces = [
            {
                "i": 0, "body_index": 0, "planar": True, "kind": "plane", "area": 0.0079,
                "normal": [0.0, -1.0, 0.0], "point": [0.0, 0.0, 0.0],
                "loops": [
                    {
                        "is_outer": True, "edge_count": 4,
                        "edges": [
                            {"i": 0, "kind": "line", "start": [-0.05, 0.0, -0.04], "end": [0.05, 0.0, -0.04]},
                            {"i": 1, "kind": "line", "start": [0.05, 0.0, -0.04], "end": [0.05, 0.0, 0.04]},
                            {"i": 2, "kind": "line", "start": [0.05, 0.0, 0.04], "end": [-0.05, 0.0, 0.04]},
                            {"i": 3, "kind": "line", "start": [-0.05, 0.0, 0.04], "end": [-0.05, 0.0, -0.04]},
                        ],
                    },
                    {
                        "is_outer": False, "edge_count": 1,
                        "edges": [
                            {"i": 0, "kind": "spline", "start": [0.0, 0.0, 0.006], "end": [0.0, 0.0, 0.006],
                             "mid": [0.0, 0.0, -0.006], "length": 0.037703},
                        ],
                    },
                ],
            },
            {
                "i": 1, "body_index": 0, "planar": True, "kind": "plane", "area": 0.0079,
                "normal": [0.0, 1.0, 0.0], "point": [0.0, 0.02, 0.0],
                "loops": [
                    {
                        "is_outer": True, "edge_count": 4,
                        "edges": [
                            {"i": 0, "kind": "line", "start": [-0.05, 0.02, -0.04], "end": [0.05, 0.02, -0.04]},
                            {"i": 1, "kind": "line", "start": [0.05, 0.02, -0.04], "end": [0.05, 0.02, 0.04]},
                            {"i": 2, "kind": "line", "start": [0.05, 0.02, 0.04], "end": [-0.05, 0.02, 0.04]},
                            {"i": 3, "kind": "line", "start": [-0.05, 0.02, 0.04], "end": [-0.05, 0.02, -0.04]},
                        ],
                    },
                    {
                        "is_outer": False, "edge_count": 1,
                        "edges": [
                            {"i": 0, "kind": "circle", "center": [0.0, 0.02, 0.0], "radius": 0.006},
                        ],
                    },
                ],
            },
            {
                "i": 2, "body_index": 0, "planar": False, "kind": "cylinder", "area": 0.00075,
                "origin": [0.0, 0.0, 0.0], "axis": [0.0, 1.0, 0.0], "radius": 0.006,
                "loops": [
                    {"is_outer": True, "edge_count": 1, "edges": [{"i": 0, "kind": "circle", "center": [0.0, 0.0, 0.0], "radius": 0.006}]},
                    {"is_outer": True, "edge_count": 1, "edges": [{"i": 0, "kind": "circle", "center": [0.0, 0.02, 0.0], "radius": 0.006}]},
                ],
            },
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="sw2026_spline_circle")
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["unsupported_edge_count"], 0)
        self.assertEqual(res["open_loops"], [])
        self.assertEqual(len(res["axial_holes"]), 1)
        self.assertAlmostEqual(res["axial_holes"][0]["diameter"], 0.012, places=6)

    def test_thin_ir_mapper_ignores_trailing_point_only_sketch(self):
        """Reproduces Excavator Sketch28 ({point: 1}) unconsumed at end of tree."""
        recipe = {
            "features": [
                {
                    "name": "Sketch1", "type": "ProfileFeature",
                    "plane": {"ref": "Front Plane", "offset": 0.0},
                    "sketch": {
                        "counts": {"circle": 1},
                        "segments": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "r": 0.02}],
                    },
                },
                {
                    "name": "Boss-Extrude1", "type": "Extrusion",
                    "extrude": {"end": "blind", "depth": 0.01},
                },
                {
                    "name": "Sketch28", "type": "ProfileFeature",
                    "plane": {"ref": "Right Plane", "offset": -1.95},
                    "sketch": {
                        "counts": {"point": 1},
                        "segments": [{"kind": "point", "x": 0.25, "y": 0.15}],
                    },
                },
            ]
        }
        sketches_by_name = {
            "Sketch1": {
                "plane": {
                    "ref": "Front Plane", "offset": 0.0,
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                },
                "sketch": {
                    "counts": {"circle": 1},
                    "segments": [{"kind": "arc/circle", "cx": 0.0, "cy": 0.0, "radius": 0.02}],
                },
            },
            "Sketch28": {
                "plane": {"ref": "Right Plane", "offset": -1.95},
                "sketch": {
                    "counts": {"point": 1},
                    "segments": [{"kind": "point", "x": 0.25, "y": 0.15}],
                },
            },
        }
        g = thin_ir_mapper.build_thin_ir(recipe, lambda n: sketches_by_name[n], lambda _g: [])
        ir_g = g.get("graph") if isinstance(g, dict) and "graph" in g else g
        self.assertIsNotNone(ir_g, f"Expected non-null graph, got {g}")
        self.assertEqual(len(ir_g["nodes"]), 2)
        self.assertEqual(ir_g.get("ignored_sketches"), ["Sketch28"])

    def test_graph_file_and_relative_component_path_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            sub = os.path.join(td, "ir", "assemblies")
            os.makedirs(sub, exist_ok=True)
            gpath = os.path.join(sub, "asm.graph.json")
            graph = {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": [
                    {
                        "id": "n1", "type": "component", "name": "motor-1",
                        "source": {"path": "build/parts/motor.SLDPRT"},
                        "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                        "fixed": True,
                    }
                ],
            }
            with open(gpath, "w", encoding="utf-8") as fh:
                json.dump(graph, fh)

            # validate_ir via graph_file + explicit base_dir
            res = server.validate_ir(graph_file=gpath, base_dir=td)
            self.assertTrue(res.startswith("VALID |"), res)

            # Verify _load_graph_input resolves relative source.path against base_dir
            loaded, err = server._load_graph_input(graph_file=gpath, base_dir=td)
            self.assertEqual(err, "")
            expected_path = os.path.normpath(os.path.join(td, "build", "parts", "motor.SLDPRT"))
            self.assertEqual(loaded["nodes"][0]["source"]["path"], expected_path)

            # Mutual exclusion check
            _, err_both = server._load_graph_input(graph="{}", graph_file=gpath)
            self.assertIn("INVALID_PARAMETER", err_both)

    def test_upgrade_script_supports_dynamic_zip_names(self):
        script_path = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", "..", "scripts", "upgrade_mechdog.ps1"))
        with open(script_path, encoding="utf-8") as fh:
            txt = fh.read()
        self.assertIn("MCP_Solidworks_Mechdog-$Tag-win-x64.zip", txt)
        self.assertIn("MCP_Solidworks_Mechdog-$Tag-execution-win-x64.zip", txt)
        self.assertIn("MCP_Solidworks_Mechdog-$Tag-execution.zip", txt)
        self.assertNotIn('$ZipName = "MCP_Solidworks_Mechdog-$Tag-execution.zip"', txt)


if __name__ == "__main__":
    unittest.main()
