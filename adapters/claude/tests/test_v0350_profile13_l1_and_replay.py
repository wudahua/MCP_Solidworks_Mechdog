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
        self.assertEqual(info["crosscad"]["profiles_supported"], ["1.4", "1.3", "1.2", "1.1", "1.0"])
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

    def test_pr49_revolve_requires_explicit_operation_in_v13_and_exporter_fills_default(self) -> None:
        import crosscad_export

        g = {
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
                    "profile": [{"kind": "rectangle", "cx": 0.02, "cy": 0.0, "width": 0.01, "height": 0.02}],
                },
                {
                    "id": "rev1",
                    "type": "revolve",
                    "sketch": "sk1",
                    "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.04},
                },
            ],
        }
        errs = ir_schema.validate(g)
        self.assertTrue(any("CROSSCAD_PROFILE_INVALID" in e for e in errs), msg=errs)

        g_ok = json.loads(json.dumps(g))
        g_ok["nodes"][1]["operation"] = "boss"
        self.assertEqual(ir_schema.validate(g_ok), [])

        exp = crosscad_export.tighten_ir_to_profile(g, profile="1.3")
        self.assertTrue(exp["ok"], msg=exp)
        self.assertEqual(exp["ir"]["nodes"][1]["operation"], "boss")

    def test_pr49_fillet_chamfer_forbid_topology_keys_in_v13(self) -> None:
        for ntype, bad_key, bad_val in (
            ("fillet", "edge_indices", [0]),
            ("fillet", "select_all_edges", True),
            ("chamfer", "edge_conditions", {"near": [0.01, 0.01, 0.01]}),
        ):
            with self.subTest(ntype=ntype, bad_key=bad_key):
                g_bad = {
                    "schema_version": "crosscad-ir/1.3",
                    "profile_version": "1.3.0",
                    "units": "meters",
                    "extrude_direction_basis": "sketch_frame",
                    "nodes": [
                        {"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02},
                        {
                            "id": "f1",
                            "type": ntype,
                            ("radius" if ntype == "fillet" else "distance"): 0.002,
                            bad_key: bad_val,
                        },
                    ],
                }
                errs = ir_schema.validate(g_bad)
                self.assertTrue(any("TOPOLOGY_INDEX_IN_EXCHANGE" in e for e in errs), msg=errs)

    def test_pr49_surface_revolve_axis_version_gated_and_non_degenerate(self) -> None:
        import crosscad_export

        base = {
            "schema_version": "crosscad-ir/1.1",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.02, "y2": 0.04}],
                },
                {
                    "id": "sr1",
                    "type": "surface_revolve",
                    "sketch": "sk1",
                },
            ],
        }
        # Legacy 1.1 omitting axis remains valid
        self.assertEqual(ir_schema.validate(base), [])

        # Legacy 1.1 with degenerate axis fails
        bad_11_degen = json.loads(json.dumps(base))
        bad_11_degen["nodes"][1]["axis"] = {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.0}
        errs_11 = ir_schema.validate(bad_11_degen)
        self.assertTrue(any("CROSSCAD_PROFILE_INVALID" in e for e in errs_11), msg=errs_11)

        # 1.3 omitting axis fails validator and exporter
        g13_no_axis = json.loads(json.dumps(base))
        g13_no_axis["schema_version"] = "crosscad-ir/1.3"
        g13_no_axis["extrude_direction_basis"] = "sketch_frame"
        errs_no = ir_schema.validate(g13_no_axis)
        self.assertTrue(any("CROSSCAD_PROFILE_INVALID" in e for e in errs_no), msg=errs_no)
        exp_no = crosscad_export.tighten_ir_to_profile(g13_no_axis, profile="1.3")
        self.assertFalse(exp_no["ok"])
        self.assertTrue(any(gap["code"] == "CROSSCAD_PROFILE_INVALID" for gap in exp_no["gaps"]), msg=exp_no)

        # 1.3 with degenerate axis fails validator and exporter
        g13_degen = json.loads(json.dumps(g13_no_axis))
        g13_degen["nodes"][1]["axis"] = {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.0}
        errs_degen = ir_schema.validate(g13_degen)
        self.assertTrue(any("CROSSCAD_PROFILE_INVALID" in e for e in errs_degen), msg=errs_degen)
        exp_degen = crosscad_export.tighten_ir_to_profile(g13_degen, profile="1.3")
        self.assertFalse(exp_degen["ok"])
        self.assertTrue(any(gap["code"] == "CROSSCAD_PROFILE_INVALID" for gap in exp_degen["gaps"]), msg=exp_degen)

        # 1.3 with valid non-degenerate axis passes both validator and exporter
        g13_ok = json.loads(json.dumps(g13_no_axis))
        g13_ok["nodes"][1]["axis"] = {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.04}
        self.assertEqual(ir_schema.validate(g13_ok), [])
        exp_ok = crosscad_export.tighten_ir_to_profile(g13_ok, profile="1.3")
        self.assertTrue(exp_ok["ok"], msg=exp_ok)

    def test_pr49_surface_offset_export_v13(self) -> None:
        import crosscad_export

        g = {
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
                {"id": "so1", "type": "surface_offset", "surface": "sp1", "distance": 0.005},
            ],
        }
        exp_ok = crosscad_export.tighten_ir_to_profile(g, profile="1.3")
        self.assertTrue(exp_ok["ok"], msg=exp_ok)
        self.assertIs(exp_ok["ir"]["nodes"][2]["closed"], False)

        g_bad = json.loads(json.dumps(g))
        g_bad["nodes"][2]["closed"] = True
        exp_bad = crosscad_export.tighten_ir_to_profile(g_bad, profile="1.3")
        self.assertFalse(exp_bad["ok"])
        self.assertTrue(any(gap["code"] == "CROSSCAD_PROFILE_INVALID" for gap in exp_bad["gaps"]), msg=exp_bad)

    def test_auto_dimension_preserves_sketch_feature_name(self) -> None:
        from pycompiler import compiler as cc_compiler

        calls: list[tuple[str, dict]] = []

        class _MockPort:
            def __init__(self) -> None:
                self._sv = 0

            def get_state(self) -> int:
                return self._sv

            def execute(self, tool: str, params: dict, state_version: int) -> dict:
                calls.append((tool, dict(params)))
                self._sv = state_version + 1
                if tool == "create_sketch":
                    n_sk = sum(1 for t, _ in calls if t == "create_sketch")
                    return {
                        "status": "COMPLETED",
                        "stateVersion": self._sv,
                        "cadState": {"stateVersion": self._sv, "activeSketch": f"草图{n_sk}", "features": []},
                        "result_geometry": {"frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                    }
                if tool == "add_sketch_constraint":
                    return {
                        "status": "COMPLETED",
                        "stateVersion": self._sv,
                        "cadState": {
                            "stateVersion": self._sv,
                            "activeSketch": "草图2",
                            "features": ["mode=auto_dimension", "sketch_status=fully_defined", "is_fully_defined=true"],
                        },
                    }
                return {
                    "status": "COMPLETED",
                    "stateVersion": self._sv,
                    "cadState": {"stateVersion": self._sv, "activeSketch": None, "features": [f"{tool}_feat"]},
                }

        graph = {
            "schema_version": "crosscad-ir/1.3",
            "profile_version": "1.3.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "auto_dimension_sketches": True,
            "nodes": [
                {
                    "id": "sk_path",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "arc_3point", "x1": 0.06, "y1": 0.0, "xm": 0.0424264069, "ym": 0.0424264069, "x2": 0.0, "y2": 0.06}],
                },
                {
                    "id": "sk_section",
                    "type": "sketch",
                    "ref": {"datum": "top", "offset": 0.0},
                    "frame": {"origin": [0.06, 0.0, 0.0], "xdir": [0, 0, 1], "ydir": [1, 0, 0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                },
                {"id": "surf_pipe", "type": "surface_sweep", "sketch": "sk_section", "path": "sk_path"},
            ],
        }
        res = cc_compiler.compile_and_run(_MockPort(), graph)
        self.assertEqual(res.status, "COMPLETED", msg=res.to_dict())
        sweep_calls = [p for t, p in calls if t == "surface_feature"]
        self.assertEqual(len(sweep_calls), 1)
        self.assertEqual(sweep_calls[0].get("sketch_name"), "草图2")
        self.assertEqual(sweep_calls[0].get("path_sketch"), "草图1")

    def test_sketch_ref_plane_origin_normal_normalization(self) -> None:
        g_with_frame = {
            "schema_version": "crosscad-ir/1.3",
            "profile_version": "1.3.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"plane": {"origin": [0.06, 0.0, 0.0], "normal": [0.0, 1.0, 0.0]}},
                    "frame": {"origin": [0.06, 0.0, 0.0], "xdir": [0.0, 0.0, 1.0], "ydir": [1.0, 0.0, 0.0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                }
            ],
        }
        norm = ir_schema.normalize_crosscad_ir(g_with_frame)
        self.assertEqual(
            norm["nodes"][0]["ref"]["plane"],
            {"origin": [0.06, 0.0, 0.0], "xdir": [0.0, 0.0, 1.0], "ydir": [1.0, 0.0, 0.0]},
        )

        g_no_frame = {
            "schema_version": "crosscad-ir/1.3",
            "profile_version": "1.3.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk2",
                    "type": "sketch",
                    "ref": {"plane": {"origin": [0.0, 0.0, 0.01], "normal": [0.0, 0.0, 1.0]}},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                }
            ],
        }
        rp = ir_schema.normalize_crosscad_ir(g_no_frame)["nodes"][0]["ref"]["plane"]
        self.assertEqual(rp["origin"], [0.0, 0.0, 0.01])
        self.assertIn("xdir", rp)
        self.assertIn("ydir", rp)
        self.assertNotIn("normal", rp)
        # xdir x ydir == (0, 0, 1)
        nx = rp["xdir"][1] * rp["ydir"][2] - rp["xdir"][2] * rp["ydir"][1]
        ny = rp["xdir"][2] * rp["ydir"][0] - rp["xdir"][0] * rp["ydir"][2]
        nz = rp["xdir"][0] * rp["ydir"][1] - rp["xdir"][1] * rp["ydir"][0]
        self.assertAlmostEqual(nx, 0.0, places=9)
        self.assertAlmostEqual(ny, 0.0, places=9)
        self.assertAlmostEqual(nz, 1.0, places=9)


if __name__ == "__main__":
    unittest.main()
