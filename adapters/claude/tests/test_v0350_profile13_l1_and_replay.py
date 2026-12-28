"""v0.35.0 offline unit tests for CrossCAD-IR Profile 1.3 (draft 8caf995) L1 & normalization rules."""

from __future__ import annotations

import json
import math
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler import ir_schema  # noqa: E402
import server  # noqa: E402


class TestV0350Profile13L1AndReplay(unittest.TestCase):
    def test_supported_schemas_and_server_info_include_v13(self) -> None:
        self.assertIn("crosscad-ir/1.3", ir_schema.SUPPORTED_EXTERNAL_SCHEMAS)
        info = json.loads(server.server_info())
        self.assertEqual(info["crosscad"]["profiles_supported"], ["1.0", "1.1", "1.2", "1.3"])
        self.assertEqual(info["crosscad"]["export_default"], "1.2")

    def test_v13_draft_valid_and_negative_rules(self) -> None:
        valid = {
            "schema_version": "crosscad-ir/1.3",
            "profile_version": "1.3.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.04, "height": 0.04}],
                },
                {"id": "ext1", "type": "extrude", "sketch": "sk1", "operation": "boss", "depth": 0.03},
                {
                    "id": "draft1",
                    "type": "draft",
                    "neutral_plane": {"datum": "front", "offset": 0.0},
                    "pull_direction": [0.0, 0.0, 1.0],
                    "angle": math.radians(5.0),
                    "faces": [{"kind": "plane", "near": [0.02, 0.0, 0.015], "dir": [1.0, 0.0, 0.0]}],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(valid), [])
        norm = ir_schema.normalize_crosscad_ir(valid)
        self.assertIs(norm["nodes"][2]["reverse"], False)

        bad_angle = json.loads(json.dumps(valid))
        bad_angle["nodes"][2]["angle"] = math.pi / 2.0
        self.assertTrue(ir_schema.validate(bad_angle))

        bad_pull = json.loads(json.dumps(valid))
        bad_pull["nodes"][2]["pull_direction"] = [0.0, 0.0, 2.0]
        self.assertTrue(ir_schema.validate(bad_pull))

    def test_v13_rib_normal_no_double_flip_and_parallel_diagonal(self) -> None:
        # Per RFC-001 SW sign-off: thickness_direction points directly to the thickened side
        # and must NOT be double-flipped when thickness_side='side2'.
        def _mk_rib(rib_node: dict, line: dict | None = None) -> dict:
            seg = line or {"kind": "line", "x1": -0.027, "y1": 0.0, "x2": 0.027, "y2": 0.0}
            return {
                "schema_version": "crosscad-ir/1.3",
                "profile_version": "1.3.0",
                "units": "meters",
                "extrude_direction_basis": "sketch_frame",
                "nodes": [
                    {
                        "id": "sk_rib",
                        "type": "sketch",
                        "ref": {"datum": "front", "offset": 0.0},
                        "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                        "profile": [seg],
                    },
                    rib_node,
                ],
            }

        # def_thk = n_sk x t_w = (0,0,1) x (1,0,0) = (0,1,0)
        g_s1 = _mk_rib(
            {
                "id": "r1",
                "type": "rib",
                "sketch": "sk_rib",
                "thickness": 0.004,
                "direction": "normal_to_sketch",
                "thickness_side": "side1",
                "material_direction": [0.0, 0.0, -1.0],
                "thickness_direction": [0.0, -1.0, 0.0],
            }
        )
        g_s2 = _mk_rib(
            {
                "id": "r1",
                "type": "rib",
                "sketch": "sk_rib",
                "thickness": 0.004,
                "direction": "normal_to_sketch",
                "thickness_side": "side2",
                "material_direction": [0.0, 0.0, -1.0],
                "thickness_direction": [0.0, -1.0, 0.0],
            }
        )
        self.assertEqual(ir_schema.validate(g_s1), [])
        self.assertEqual(ir_schema.validate(g_s2), [])
        n1 = ir_schema.normalize_crosscad_ir(g_s1)["nodes"][1]
        n2 = ir_schema.normalize_crosscad_ir(g_s2)["nodes"][1]
        self.assertIs(n1["reverse_thickness_dir"], True)
        self.assertIs(n2["reverse_thickness_dir"], True)
        self.assertIs(n1["reverse_material_dir"], False)

        # Parallel diagonal rib
        g_par = _mk_rib(
            {
                "id": "r_par",
                "type": "rib",
                "sketch": "sk_rib",
                "thickness": 0.004,
                "direction": "parallel_to_sketch",
                "thickness_side": "both",
                "material_direction": [0.0, 1.0, 0.0],
            }
        )
        self.assertEqual(ir_schema.validate(g_par), [])
        np_ = ir_schema.normalize_crosscad_ir(g_par)["nodes"][1]
        self.assertIs(np_["is_norm_to_sketch"], False)
        self.assertIs(np_["two_sided"], True)
        self.assertIs(np_["reverse_material_dir"], False)

        # Negative cases: missing direction, missing thickness_direction, missing material_direction
        g_no_dir = _mk_rib({"id": "r_bad", "type": "rib", "sketch": "sk_rib", "thickness": 0.004})
        self.assertTrue(ir_schema.validate(g_no_dir))

        g_no_td = _mk_rib(
            {
                "id": "r_bad2",
                "type": "rib",
                "sketch": "sk_rib",
                "thickness": 0.004,
                "direction": "normal_to_sketch",
                "thickness_side": "side1",
            }
        )
        self.assertTrue(ir_schema.validate(g_no_td))

        g_no_md = _mk_rib(
            {
                "id": "r_bad3",
                "type": "rib",
                "sketch": "sk_rib",
                "thickness": 0.004,
                "direction": "parallel_to_sketch",
            }
        )
        self.assertTrue(ir_schema.validate(g_no_md))

    def test_v13_sheet_metal_sketch_frame_thickens_positive_and_edge_flange_maps(self) -> None:
        g = {
            "schema_version": "crosscad-ir/1.3",
            "profile_version": "1.3.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk_base",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.08, "height": 0.05}],
                },
                {
                    "id": "wall_1",
                    "type": "sheet_metal",
                    "sketch": "sk_base",
                    "thickness": 0.002,
                    "bend_radius": 0.002,
                    "k_factor": 0.5,
                },
                {
                    "id": "flange_1",
                    "type": "edge_flange",
                    "edges": [{"kind": "line", "near": [0.04, 0.0, 0.002], "dir": [0.0, 1.0, 0.0], "length": 0.05}],
                    "length": 0.025,
                    "bend_radius": 0.002,
                    "angle": 1.5707963268,
                    "bend_position": "material_outside",
                    "length_type": "outer_virtual_sharp",
                },
            ],
        }
        self.assertEqual(ir_schema.validate(g), [])
        norm = ir_schema.normalize_crosscad_ir(g)
        self.assertIs(norm["nodes"][1]["reverse_thickness"], True)
        self.assertEqual(norm["nodes"][2]["position"], "material_outside")
        self.assertAlmostEqual(norm["nodes"][2]["radius"], 0.002)

        # Explicit reverse_thickness must NOT be overwritten
        g_exp = json.loads(json.dumps(g))
        g_exp["nodes"][1]["reverse_thickness"] = False
        self.assertIs(ir_schema.normalize_crosscad_ir(g_exp)["nodes"][1]["reverse_thickness"], False)

    def test_v13_surface_offset_forbids_closed_true(self) -> None:
        base = {
            "schema_version": "crosscad-ir/1.3",
            "profile_version": "1.3.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.04, "height": 0.04}],
                },
                {"id": "sp1", "type": "surface_planar", "sketch": "sk1"},
                {
                    "id": "so1",
                    "type": "surface_offset",
                    "surface": "sp1",
                    "distance": 0.005,
                    "closed": False,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(base), [])

        bad = json.loads(json.dumps(base))
        bad["nodes"][2]["closed"] = True
        self.assertTrue(ir_schema.validate(bad))


if __name__ == "__main__":
    unittest.main()
