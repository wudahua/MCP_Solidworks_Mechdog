"""Offline unit tests for RFC-003 (Profile 1.4.0) SW-side primitives and Option 3 density sync."""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler import ir_schema, lowering  # noqa: E402
import server  # noqa: E402


def _base_v14(nodes: list[dict], **extra) -> dict:
    g = {
        "schema_version": "crosscad-ir/1.4",
        "profile_version": "1.4.0",
        "units": "meters",
        "extrude_direction_basis": "sketch_frame",
        "nodes": nodes,
    }
    g.update(extra)
    return g


class TestRFC003Profile14Primitives(unittest.TestCase):
    def test_p0_a5_1_driving_radius_validation_and_lowering(self) -> None:
        g = _base_v14([
            {
                "id": "sk_path",
                "type": "sketch",
                "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                "auto_dimension": True,
                "profile": [
                    {
                        "kind": "arc_3point",
                        "driving_radius": True,
                        "lock_center": True,
                        "lock_angles": True,
                        "x1": 0.08,
                        "y1": 0.0,
                        "xm": 0.06928203230275509,
                        "ym": 0.04,
                        "x2": 0.04,
                        "y2": 0.06928203230275509,
                    }
                ],
            }
        ])
        self.assertEqual(ir_schema.validate(g), [])

        ops = lowering.lower_sketch(g["nodes"][0], auto_dimension_default=True)
        tools = [o.tool for o in ops]
        self.assertNotIn("auto_dimension", [o.params.get("constraint_type") for o in ops if o.tool == "add_sketch_constraint"])
        self.assertEqual(tools.count("add_dimension"), 1)
        dim_op = [o for o in ops if o.tool == "add_dimension"][0]
        self.assertAlmostEqual(dim_op.params["value"], 0.08, places=6)
        c_types = [o.params.get("constraint_type") for o in ops if o.tool == "add_sketch_constraint"]
        self.assertEqual(c_types, ["lock_arc_polar"])
        lap = [o for o in ops if o.tool == "add_sketch_constraint"][0]
        self.assertTrue(lap.params["lock_center"])
        self.assertTrue(lap.params["lock_angles"])

        # arc with mismatched redundant radius must fail
        g_bad_r = _base_v14([
            {
                "id": "sk_a",
                "type": "sketch",
                "profile": [
                    {
                        "kind": "arc",
                        "cx": 0.0, "cy": 0.0, "x1": 0.08, "y1": 0.0, "x2": 0.0, "y2": 0.08,
                        "dir": 1, "driving_radius": True, "radius": 0.09,
                    }
                ],
            }
        ])
        self.assertTrue(ir_schema.validate(g_bad_r))

        g_ok_r = json.loads(json.dumps(g_bad_r))
        g_ok_r["nodes"][0]["profile"][0]["radius"] = 0.08
        self.assertEqual(ir_schema.validate(g_ok_r), [])

    def test_p0_a5_2_sketch_ref_attach_validation_and_lowering(self) -> None:
        g = _base_v14([
            {
                "id": "sk_sweep_path",
                "type": "sketch",
                "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                "profile": [
                    {
                        "kind": "arc_3point",
                        "x1": 0.08, "y1": 0.0, "xm": 0.0692820323, "ym": 0.04, "x2": 0.04, "y2": 0.0692820323,
                    }
                ],
            },
            {
                "id": "sk_prof",
                "type": "sketch",
                "ref": {"attach": {"kind": "curve_normal", "curve": "sk_sweep_path", "at": "start"}},
                "frame": {"origin": [0.08, 0.0, 0.0], "xdir": [0, 0, 1], "ydir": [1, 0, 0]},
                "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
            },
            {
                "id": "sk_arm",
                "type": "sketch",
                "ref": {"attach": {"kind": "point_on_curve", "curve": "sk_sweep_path", "at": 0.75, "normal_offset": 0.005}},
                "frame": {"origin": [0.06, 0.056, 0.0], "xdir": [0, 1, 0], "ydir": [0, 0, 1]},
                "profile": [{"kind": "rectangle", "width": 0.01, "height": 0.01}],
            },
        ])
        self.assertEqual(ir_schema.validate(g), [])

        ops_cn = lowering.lower_sketch(g["nodes"][1], attach_curve_name="草图1")
        self.assertEqual(ops_cn[0].tool, "add_reference_geometry")
        self.assertEqual(ops_cn[0].params["type"], "point")
        self.assertEqual(ops_cn[0].params["percentage"], 0.0)
        self.assertEqual(ops_cn[1].params["mode"], "curve_normal")
        self.assertEqual(ops_cn[2].tool, "create_sketch")
        self.assertEqual(ops_cn[2].params["plane"], lowering.FROM_PREV_FEATURE)

        ops_poc = lowering.lower_sketch(g["nodes"][2], attach_curve_name="草图1")
        self.assertEqual(ops_poc[0].params["percentage"], 0.75)
        self.assertEqual(ops_poc[1].params["mode"], "parallel_through_point")
        self.assertAlmostEqual(ops_poc[1].params["offset"], 0.005, places=9)
        self.assertIn("target_normal_json", ops_poc[1].params)
        self.assertNotIn("orient_xdir_json", ops_poc[1].params)
        anc_ops_cn = [o for o in ops_cn if o.tool == "add_sketch_constraint"]
        self.assertEqual(len(anc_ops_cn), 1)
        self.assertEqual(anc_ops_cn[0].params["constraint_type"], "anchor_to_ref_point")
        self.assertEqual(anc_ops_cn[0].params["entity_name1"], "<<ATTACH_POINT>>")
        anc_ops_poc = [o for o in ops_poc if o.tool == "add_sketch_constraint"]
        self.assertEqual(len(anc_ops_poc), 1)
        self.assertEqual(anc_ops_poc[0].params["constraint_type"], "anchor_to_ref_point")

        # Tilted point_on_curve plane emits orient_xdir_json/orient_ydir_json/target_normal_json
        tilted = {
            "id": "sk_win",
            "type": "sketch",
            "ref": {"attach": {"kind": "point_on_curve", "curve": "sk_sweep_path", "at": 0.375, "normal_offset": 0.015}},
            "frame": {
                "origin": [0.08776855558857224, 0.03635492607468353, 0.0],
                "xdir": [-0.3826834323650898, 0.9238795325112867, 0.0],
                "ydir": [0.0, 0.0, 1.0],
            },
            "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
        }
        ops_tilt = lowering.lower_sketch(tilted, attach_curve_name="草图1")
        self.assertIn("orient_xdir_json", ops_tilt[1].params)
        self.assertIn("orient_ydir_json", ops_tilt[1].params)
        self.assertIn("target_normal_json", ops_tilt[1].params)
        self.assertNotIn("ref_plane_name", ops_tilt[1].params)

        # compiler placeholder substitution for <<ATTACH_POINT>>
        from pycompiler import compiler as sw_compiler  # noqa: E402
        filled = sw_compiler._fill_placeholders(
            anc_ops_cn[0], None, {}, "sk_prof", "sketch", attach_point_name="点1"
        )
        self.assertEqual(filled["entity_name1"], "点1")

        # Negative cases
        bad_off = json.loads(json.dumps(g))
        bad_off["nodes"][1]["ref"]["attach"]["normal_offset"] = 0.01
        self.assertTrue(ir_schema.validate(bad_off))

        bad_at = json.loads(json.dumps(g))
        bad_at["nodes"][1]["ref"]["attach"]["at"] = 1.5
        self.assertTrue(ir_schema.validate(bad_at))

        bad_curve = json.loads(json.dumps(g))
        bad_curve["nodes"][1]["ref"]["attach"]["curve"] = "missing_curve"
        self.assertTrue(ir_schema.validate(bad_curve))

    def test_p0_a2_cosmetic_thread_and_hole_thread(self) -> None:
        g = _base_v14([
            {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.03},
            {
                "id": "h1",
                "type": "hole",
                "point": [0.0, 0.0, 0.03],
                "axis": [0.0, 0.0, -1.0],
                "diameter": 0.0085,
                "depth": 0.015,
                "thread": {
                    "designation": "M10x1.5",
                    "major_diameter": 0.010,
                    "pitch": 0.0015,
                    "depth": 0.012,
                    "standard": "ISO_METRIC",
                    "handedness": "right",
                },
            },
            {
                "id": "th1",
                "type": "cosmetic_thread",
                "placement": "external",
                "face": {"kind": "cylinder", "near": [0.005, 0.0, 0.01], "radius": 0.005},
                "start_face": {"kind": "plane", "near": [0.0, 0.0, 0.02]},
                "designation": "M10x1.5",
                "major_diameter": 0.010,
                "minor_diameter": 0.008376,
                "pitch": 0.0015,
                "depth": 0.012,
            },
        ])
        self.assertEqual(ir_schema.validate(g), [])

        ops_h = lowering.lower_hole_3d(g["nodes"][1], face_index=0)
        self.assertEqual([o.tool for o in ops_h], ["create_hole_wizard", "create_cosmetic_thread"])
        self.assertAlmostEqual(ops_h[1].params["thread_diameter"], 0.010)
        self.assertAlmostEqual(ops_h[1].params["depth"], 0.012)

        ops_ct = lowering.lower_cosmetic_thread(g["nodes"][2], face_index=3, start_near=[0.0, 0.0, 0.02])
        self.assertEqual(ops_ct[0].tool, "create_cosmetic_thread")
        self.assertAlmostEqual(ops_ct[0].params["thread_diameter"], 0.008376)

        # Negative cases
        bad_maj = json.loads(json.dumps(g))
        bad_maj["nodes"][1]["thread"]["major_diameter"] = 0.008
        self.assertTrue(ir_schema.validate(bad_maj))

        bad_td = json.loads(json.dumps(g))
        bad_td["nodes"][1]["thread"]["depth"] = 0.02
        self.assertTrue(ir_schema.validate(bad_td))

        bad_thr = json.loads(json.dumps(g))
        del bad_thr["nodes"][1]["thread"]["depth"]
        bad_thr["nodes"][1]["thread"]["through_thread"] = True
        self.assertTrue(ir_schema.validate(bad_thr))

        bad_fake = json.loads(json.dumps(g))
        bad_fake["nodes"][2]["face"] = {"kind": "cylinder", "near": [0, 0, 0]}
        self.assertTrue(ir_schema.validate(bad_fake))

        bad_xor = json.loads(json.dumps(g))
        bad_xor["nodes"][2]["through"] = True
        self.assertTrue(ir_schema.validate(bad_xor))

        bad_mnr = json.loads(json.dumps(g))
        bad_mnr["nodes"][2]["minor_diameter"] = 0.010
        self.assertTrue(ir_schema.validate(bad_mnr))

        # Blind cosmetic_thread missing start_face must fail (Stage 2 parity)
        bad_no_sf = json.loads(json.dumps(g))
        del bad_no_sf["nodes"][2]["start_face"]
        self.assertTrue(ir_schema.validate(bad_no_sf))

    def test_p1_a1_hole_points_array_validation_and_lowering(self) -> None:
        g = _base_v14([
            {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
            {
                "id": "hp",
                "type": "hole",
                "points": [[-0.02, -0.01, 0.02], [0.02, -0.01, 0.02], [0.0, 0.015, 0.02]],
                "axis": [0.0, 0.0, -1.0],
                "diameter": 0.006,
                "through": True,
            },
        ])
        self.assertEqual(ir_schema.validate(g), [])

        ops_datum = lowering.lower_hole_3d(g["nodes"][1], principal_datum="front")
        self.assertEqual(ops_datum[0].tool, "create_sketch")
        self.assertEqual(sum(1 for o in ops_datum if o.tool == "add_sketch_entity"), 3)
        self.assertEqual(ops_datum[-1].tool, "extrude_feature")

        ops_hw = lowering.lower_hole_3d(g["nodes"][1], face_index=2, principal_datum="front")
        self.assertEqual(ops_hw[0].tool, "create_hole_wizard")
        self.assertEqual(len(ops_hw[0].params["points"]), 3)

        # Mutually exclusive with point
        bad_both = json.loads(json.dumps(g))
        bad_both["nodes"][1]["point"] = [0.0, 0.0, 0.02]
        self.assertTrue(ir_schema.validate(bad_both))

        # Non-coplanar along axis must fail
        bad_nc = json.loads(json.dumps(g))
        bad_nc["nodes"][1]["points"][1][2] = 0.021
        self.assertTrue(ir_schema.validate(bad_nc))


class TestOption3MaterialDensitySync(unittest.TestCase):
    def test_density_only_material_validation_and_lowering(self) -> None:
        g = _base_v14(
            [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
            material={"density_kg_m3": 7800.0},
        )
        self.assertEqual(ir_schema.validate(g), [])
        ops = lowering.lower_material(g["material"])
        self.assertEqual(ops[0].tool, "set_part_material")
        self.assertEqual(ops[0].params, {"density_override": 7800.0})

        g_bad = _base_v14(
            [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
            material={"density_kg_m3": -1.0},
        )
        self.assertTrue(ir_schema.validate(g_bad))

    def test_rebuild_from_ir_sync_material_density(self) -> None:
        artifact = {
            "mass_properties": {"density_kg_m3": 7800.0},
            "ir": {
                "verification": {"status": "verified"},
                "graph": {
                    "schema_version": "0.8.0-mechdog-draft",
                    "units": "meters",
                    "nodes": [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
                },
            },
        }
        captured = {}

        def _fake_run_graph(graph, *args, **kwargs):
            captured["material"] = graph.get("material")
            return "COMPLETED | IR built 1/1 nodes", True, 1

        with tempfile.NamedTemporaryFile("w", suffix=".analysis.json", delete=False, encoding="utf-8") as fh:
            json.dump(artifact, fh)
            tmp_path = fh.name
        try:
            with mock.patch.object(server, "_run_graph", side_effect=_fake_run_graph):
                res = server.rebuild_from_ir(tmp_path, sync_material_density=True)
            self.assertIn("COMPLETED", res)
            self.assertEqual(captured["material"], {"density_kg_m3": 7800.0})
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    def test_compare_parts_density_normalized_passes_strict_extended(self) -> None:
        calls = []

        def _fake_call_raw(tool, params):
            calls.append((tool, params))
            if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                doc_dens = 7800.0 if len([c for c in calls if c[1].get("analysis_type") == "mass_properties"]) == 1 else 1000.0
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [
                            "volume=1e-5",
                            "surface_area=0.004",
                            "cx=0.0", "cy=0.0", "cz=0.0",
                            "density=1.0",
                            f"document_density={doc_dens}",
                            "Ixx=1e-9", "Iyy=2e-9", "Izz=3e-9",
                            "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
                        ]
                    },
                }
            return {"status": "COMPLETED", "cadState": {"features": []}}

        ref_a = {"kind": "title", "value": "A.SLDPRT", "title": "A.SLDPRT"}
        ref_b = {"kind": "title", "value": "B.SLDPRT", "title": "B.SLDPRT"}
        with mock.patch.object(server, "_compare_references", return_value=(ref_a, ref_b)), \
             mock.patch.object(server, "_read_compare_identity", side_effect=lambda r, l: {"label": l, "title": r["title"], "path": "", "sha256": "", "same_stem_sequential": False}), \
             mock.patch.object(server, "_assert_distinct_compare_documents"), \
             mock.patch.object(server, "_call_raw", side_effect=_fake_call_raw):
            out = server.compare_parts("A.SLDPRT", "B.SLDPRT", verification_policy="strict_extended", density_normalized=True)
        mp_calls = [p for t, p in calls if t == "analyze_model" and p.get("analysis_type") == "mass_properties"]
        self.assertEqual(len(mp_calls), 2)
        self.assertEqual(mp_calls[0].get("density"), 1.0)
        self.assertEqual(mp_calls[1].get("density"), 1.0)
        self.assertIn("verified_criteria=PASS_STRICT_EXTENDED", out)
        self.assertIn("density_normalized=true", out)


if __name__ == "__main__":
    unittest.main()
