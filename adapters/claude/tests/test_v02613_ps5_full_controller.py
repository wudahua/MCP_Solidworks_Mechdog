"""v0.26.13 regression tests: PS5 DualSense 100% full-controller IR reverse engineering fixes."""
from __future__ import annotations

import pathlib
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "adapters" / "claude") not in sys.path:
    sys.path.insert(0, str(REPO / "adapters" / "claude"))

from adapters.claude import thin_ir_mapper
from compiler.solidworks.pycompiler import ir_schema, lowering


class TestV02613PS5FullController(unittest.TestCase):
    def test_mirror_body_tilted_plane_frame_schema_and_lowering(self):
        graph = {
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0}],
                },
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.02},
                {
                    "id": "n3",
                    "type": "mirror_body",
                    "plane": {
                        "frame": {
                            "origin": [0.0, -0.02, 0.01],
                            "xdir": [0.707107, 0.707107, 0.0],
                            "ydir": [0.0, 0.0, 1.0],
                        }
                    },
                    "bodies": ["n2"],
                },
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"unexpected schema errors: {errs}")
        ops = lowering.lower_mirror_body(graph["nodes"][2], ["Surface-Extrude1"])
        self.assertEqual(len(ops), 2)
        self.assertEqual(ops[0].tool, "add_reference_geometry")
        self.assertEqual(ops[0].params["type"], "plane")
        self.assertEqual(ops[1].tool, "surface_finish_feature")
        self.assertEqual(ops[1].params["operation"], "mirror_body")
        self.assertEqual(ops[1].params["plane"], lowering.FROM_PREV_FEATURE)

    def test_mirror_node_maps_plane_frame_from_analyze_block(self):
        feat = {"name": "Mirror10", "type": "MirrorSolid"}
        block = {
            "mirror_bodies": True,
            "plane": "Plane146",
            "plane_frame": {
                "origin": [0.0, -0.02, 0.01],
                "xdir": [1.0, 0.0, 0.0],
                "ydir": [0.0, 0.8, 0.6],
            },
            "body_names": ["Surface-Extrude65"],
            "is_surface_body": True,
        }
        node = thin_ir_mapper._mirror_node(feat, block, {"Surface-Extrude65": "n10"})
        self.assertEqual(node["type"], "mirror_body")
        self.assertEqual(node["bodies"], ["n10"])
        self.assertIn("frame", node["plane"])
        self.assertEqual(node["plane"]["frame"]["origin"], [0.0, -0.02, 0.01])

    def test_split_body_emits_referenced_sketch_tool(self):
        emitted = {}

        def fake_ensure(name):
            if name == "Sketch563":
                emitted[name] = "n547"
                return "n547"
            return None

        node = thin_ir_mapper._split_body_node(
            {"name": "Split3", "type": "Split"},
            {"tools": ["Sketch563", "Surface-Sweep26"]},
            {"Surface-Sweep26": "n535"},
            ensure_curve_or_sketch_id=fake_ensure,
        )
        self.assertEqual(node["type"], "split_body")
        self.assertEqual(node["tools"], ["n547", "n535"])

    def test_external_refaxis_revolve_synthesizes_centerline(self):
        sk_node = {
            "id": "n1",
            "type": "sketch",
            "ref": {"datum": "right", "offset": -0.025},
            "profile": [
                {"kind": "line", "x1": 0.010, "y1": -0.008, "x2": 0.010, "y2": -0.010},
                {"kind": "line", "x1": 0.010, "y1": -0.010, "x2": 0.0095, "y2": -0.010},
            ],
        }
        axis = thin_ir_mapper._revolve_axis(sk_node, "Surface-Revolve5")
        self.assertEqual(axis["x1"], 0.0)
        self.assertEqual(axis["x2"], 0.0)
        self.assertTrue(any(p.get("construction") is True for p in sk_node["profile"]))

    def test_curved_from_type_surface_projects_onto_sketch_normal(self):
        sk_node = {
            "id": "n1",
            "type": "sketch",
            "ref": {"datum": "top"},
            "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
            "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "r": 0.005}],
        }
        # Normal of Top plane = xdir x ydir = [0, 1, 0]; point y = -0.015 -> offset -0.015
        thin_ir_mapper._apply_extrude_from_condition(
            sk_node,
            {"from_type": "surface", "from_plane_point": [0.0, -0.015, 0.007]},
            "Boss-Extrude2",
        )
        self.assertAlmostEqual(sk_node["frame"]["origin"][1], -0.015, places=6)

    def test_off_origin_body_cirpattern_lowers_to_move_copy_body(self):
        node = thin_ir_mapper._circular_pattern_node(
            {"name": "CirPattern1", "type": "CirPattern"},
            {
                "count": 4,
                "angle_deg": 360.0,
                "equal_spacing": True,
                "body_names": ["Fillet62"],
                "axis_origin": [-0.049, 0.0, -0.0217],
                "axis_dir": [0.0, 1.0, 0.0],
            },
            {"Fillet62": "n812"},
        )
        self.assertEqual(node["type"], "move_copy_body")
        self.assertTrue(node["copy"])
        self.assertEqual(node["num_copies"], 3)
        self.assertEqual(node["rot_origin"], [-0.049, 0.0, -0.0217])
        self.assertEqual(node["rot_deg"], [0.0, 90.0, 0.0])

    def test_schema_allows_solid_body_in_trim_and_knit(self):
        graph = {
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "rectangle", "cx": 0.01, "cy": 0.01, "width": 0.02, "height": 0.02}],
                },
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "depth": 0.01},
                {
                    "id": "n3",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.03, "y2": 0.0}],
                },
                {"id": "n4", "type": "surface_extrude", "sketch": "n3", "depth": 0.03},
                {
                    "id": "n5",
                    "type": "trim_surface",
                    "mutual": False,
                    "trim_tool": "n2",
                    "keep_or_remove": "keep",
                    "pick_points": [[0.01, 0.01, 0.01]],
                },
                {"id": "n6", "type": "knit_surface", "surfaces": ["n4", "n2"]},
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertEqual(errs, [], f"unexpected schema errors: {errs}")


if __name__ == "__main__":
    unittest.main()
