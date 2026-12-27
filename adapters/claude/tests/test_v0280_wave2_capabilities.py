"""v0.28.0 Wave-2 capability tests:
1. mate_type='screw' (+ pitch) across IR, lowering, server, schema & C#
2. component.instance_name & component_pattern (linear/circular)
3. edge_flange negative gap, relief params & multi-edge custom profile (edges+profiles)
4. quiddity_adapter 3-axis orthogonal slots/pockets & brep_25d Kasa arc fit / loop dedup
5. static 2D sketch contour geometry pre-check (validate_ir & strict_contours)
"""
from __future__ import annotations

import json
import math
import pathlib
import sys
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[3]
for p in (REPO, REPO / "adapters" / "claude", REPO / "cad-planner", REPO / "compiler" / "solidworks"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from adapters.claude import brep_25d, server
from compiler.solidworks.pycompiler import compiler, ir_schema, lowering
from step_reverse import quiddity_adapter


class TestV0280Wave2Capabilities(unittest.TestCase):
    def test_screw_mate_schema_lowering_and_server(self):
        graph = {
            "units": "meters",
            "nodes": [
                {
                    "id": "c1", "type": "component", "source": {"path": "C:/a.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1], "fixed": True,
                },
                {
                    "id": "c2", "type": "component", "source": {"path": "C:/b.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0.01, 0, 1], "fixed": False,
                },
                {
                    "id": "m1", "type": "mate", "mate_type": "screw", "pitch": 0.04,
                    "alignment": "aligned",
                    "sides": [
                        {"component": "c1", "anchor": {"kind": "cylinder", "face_index": 0}},
                        {"component": "c2", "anchor": {"kind": "cylinder", "face_index": 1}},
                    ],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_mate(graph["nodes"][2], [("a-1", "face", 0), ("b-1", "face", 1)])
        self.assertEqual(ops[0].params["mate_type"], "screw")
        self.assertAlmostEqual(ops[0].params["pitch"], 0.04)

        with mock.patch.object(server, "_call", return_value="COMPLETED") as mc:
            server.add_mate("screw", "a-1", 0, "b-1", 1, pitch=0.03)
        self.assertEqual(mc.call_args.args[1]["mate_type"], "screw")
        self.assertAlmostEqual(mc.call_args.args[1]["pitch"], 0.03)

    def test_component_instance_name_and_component_pattern(self):
        graph = {
            "units": "meters",
            "nodes": [
                {
                    "id": "c1", "type": "component", "source": {"path": "C:/bolt.SLDPRT"},
                    "instance_name": "Bolt_Main-1",
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1], "fixed": True,
                },
                {
                    "id": "cp1", "type": "component_pattern", "pattern_type": "linear",
                    "components": ["c1"], "direction": "X", "spacing": 0.025, "count": 4,
                    "direction2": "Y", "spacing2": 0.03, "count2": 2, "skip_instances": [2],
                },
                {
                    "id": "cp2", "type": "component_pattern", "pattern_type": "circular",
                    "components": ["c1"], "axis": "Z", "angle": math.pi, "count": 3,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        c_op = lowering.lower_component(graph["nodes"][0])
        self.assertEqual(c_op[0].params["instance_name"], "Bolt_Main-1")

        lp_op = lowering.lower_component_pattern(graph["nodes"][1], ["Bolt_Main-1"])
        self.assertEqual(lp_op[0].tool, "create_component_pattern")
        self.assertEqual(lp_op[0].params["pattern_type"], "linear")
        self.assertEqual(json.loads(lp_op[0].params["component_names"]), ["Bolt_Main-1"])
        self.assertEqual(lp_op[0].params["count2"], 2)
        self.assertEqual(json.loads(lp_op[0].params["skip_instances"]), [2])

        cp_op = lowering.lower_component_pattern(graph["nodes"][2], ["Bolt_Main-1"])
        self.assertEqual(cp_op[0].params["pattern_type"], "circular")
        self.assertAlmostEqual(cp_op[0].params["spacing_deg"], 180.0, places=4)

        with self.assertRaises(compiler.FeatureError):
            bad_node = dict(graph["nodes"][1], components=["missing_c"])
            compiler._plan_node(None, bad_node, 1, {})

    def test_edge_flange_negative_gap_relief_and_multi_custom_profile(self):
        # MODE B: negative gap + relief params
        mode_b = {
            "units": "meters",
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.1, "height": 0.06}]},
                {"id": "sm1", "type": "sheet_metal", "sketch": "sk1", "thickness": 0.002},
                {
                    "id": "ef1", "type": "edge_flange",
                    "edge": {"near": [0.0, 0.03, -0.002]},
                    "length": 0.02, "gap": -0.0005,
                    "relief_type": "obround", "relief_ratio": 0.4,
                    "relief_width": 0.001, "relief_depth": 0.0015,
                    "use_default_relief": False,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(mode_b), [])
        ops_b = lowering.lower_edge_flange(mode_b["nodes"][2], 5)
        self.assertAlmostEqual(ops_b[0].params["gap_distance"], -0.0005)
        self.assertEqual(ops_b[0].params["relief_type"], "obround")
        self.assertAlmostEqual(ops_b[0].params["relief_ratio"], 0.4)
        self.assertAlmostEqual(ops_b[0].params["relief_width"], 0.001)
        self.assertAlmostEqual(ops_b[0].params["relief_depth"], 0.0015)
        self.assertFalse(ops_b[0].params["use_default_relief"])

        # MODE A: multi-edge custom profile
        mode_a_multi = {
            "units": "meters",
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.1, "height": 0.06}]},
                {"id": "sm1", "type": "sheet_metal", "sketch": "sk1", "thickness": 0.002},
                {
                    "id": "efm", "type": "edge_flange",
                    "edges": [{"near": [0.0, 0.03, -0.002]}, {"near": [0.05, 0.0, -0.002]}],
                    "profiles": [
                        {
                            "frame": {"origin": [0, 0.03, -0.002], "xdir": [1, 0, 0], "ydir": [0, 0, -1]},
                            "profile": [{"kind": "rectangle", "cx": 0, "cy": 0.01, "width": 0.08, "height": 0.02}],
                        },
                        {
                            "frame": {"origin": [0.05, 0, -0.002], "xdir": [0, 1, 0], "ydir": [0, 0, -1]},
                            "profile": [{"kind": "rectangle", "cx": 0, "cy": 0.01, "width": 0.04, "height": 0.02}],
                        },
                    ],
                    "gap": 0.001,
                    "relief_type": "rectangular",
                },
            ],
        }
        self.assertEqual(ir_schema.validate(mode_a_multi), [])
        ops_m = lowering.lower_edge_flange(mode_a_multi["nodes"][2], [5, 7])
        sk_ops = [op for op in ops_m if op.params.get("feature_type") == "edge_flange_sketch"]
        fin_ops = [op for op in ops_m if op.params.get("feature_type") == "edge_flange_finish"]
        exit_ops = [op for op in ops_m if op.tool == "exit_sketch"]
        self.assertEqual(len(sk_ops), 2)
        self.assertEqual(len(fin_ops), 2)
        self.assertEqual(len(exit_ops), 0)
        self.assertEqual(sk_ops[0].params["edge_index"], 5)
        self.assertEqual(fin_ops[0].params["edge_index"], 5)
        self.assertNotIn("edge_index", sk_ops[1].params)
        self.assertAlmostEqual(sk_ops[1].params["ex"], 0.05)
        self.assertAlmostEqual(sk_ops[1].params["ey"], 0.0)
        self.assertAlmostEqual(sk_ops[1].params["ez"], -0.002)
        self.assertAlmostEqual(fin_ops[1].params["ex"], 0.05)
        self.assertAlmostEqual(fin_ops[1].params["gap_distance"], 0.001)
        self.assertEqual(fin_ops[1].params["relief_type"], "rectangular")

    def test_quiddity_non_xy_pockets_slots_and_explicit_frames(self):
        rec = {
            "slots": [
                {"body_key": [-50.0, -20.0, -30.0, 50.0, 20.0, 30.0], "long_axis": "z", "width_axis": "x", "lo": -10.0, "hi": 10.0, "width": 6.0, "w_center": 0.0, "d_lo": -20.0, "d_hi": 20.0},
            ],
            "pockets": [
                {"body_key": [-50.0, -20.0, -30.0, 50.0, 20.0, 30.0], "long_axis": "y", "width_axis": "z", "lo": -8.0, "hi": 8.0, "width": 10.0, "w_center": 0.0, "d_lo": -50.0, "d_hi": -30.0},
            ],
        }
        nodes, warns = quiddity_adapter._build_prismatic_ir_nodes(rec, [], [])
        self.assertEqual(warns, [])
        sketches = [n for n in nodes if n["type"] == "sketch"]
        self.assertEqual(len(sketches), 3)  # base + slot + pocket
        for sk in sketches:
            self.assertIn("frame", sk, f"missing explicit frame on {sk['id']}")
        self.assertEqual(ir_schema.validate({"units": "meters", "nodes": nodes}), [])

    def test_brep_25d_fit_circle_and_clean_section_loops(self):
        # Sample 12 points on a circle centered at (0.01, -0.02) with radius 0.015
        cx, cy, r = 0.01, -0.02, 0.015
        pts = [(cx + r * math.cos(t), cy + r * math.sin(t)) for t in [i * 0.15 for i in range(12)]]
        fit = brep_25d._fit_circle_2d(pts, tol=5e-6)
        self.assertIsNotNone(fit)
        self.assertAlmostEqual(fit[0], cx, places=5)
        self.assertAlmostEqual(fit[1], cy, places=5)
        self.assertAlmostEqual(fit[2], r, places=5)

        loops = [
            [
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.1, "y2": 0.0},
                {"kind": "line", "x1": 0.1, "y1": 0.0, "x2": 0.1, "y2": 0.05},
            ],
            [
                {"kind": "line", "x1": 0.1, "y1": 0.0, "x2": 0.0, "y2": 0.0},  # reversed duplicate chord!
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.05},
            ],
        ]
        cleaned = brep_25d._clean_section_loops(loops)
        total_lines = sum(len(lp) for lp in cleaned)
        self.assertEqual(total_lines, 3)

    def test_static_sketch_contour_precheck_and_strict_mode(self):
        bad_graph = {
            "units": "meters",
            "strict_contours": True,
            "nodes": [
                {
                    "id": "sk_bad", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0},
                        {"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.07, "y2": 0.0},  # collinear overlap
                        {"kind": "line", "x1": 0.0, "y1": -0.02, "x2": 0.04, "y2": 0.02},  # crosses
                        {"kind": "line", "x1": 0.0, "y1": 0.02, "x2": 0.04, "y2": -0.02},  # crosses
                        {"kind": "circle", "cx": 0.01, "cy": 0.01, "diameter": 0.005},
                        {"kind": "circle", "cx": 0.01, "cy": 0.01, "diameter": 0.005},
                    ],
                },
            ],
        }
        warns = ir_schema.check_sketch_geometry_warnings(bad_graph)
        codes = {w["code"] for w in warns}
        self.assertIn("OVERLAPPING_COLLINEAR_SEGMENTS", codes)
        self.assertIn("SELF_INTERSECTING_CONTOUR", codes)
        self.assertIn("DUPLICATE_CIRCLE", codes)

        res = compiler.compile_and_run(None, bad_graph)
        self.assertEqual(res.status, "FAILED")
        self.assertEqual(res.error["code"], "OVERLAPPING_CONTOUR_SEGMENTS")

        val_out = server.validate_ir(graph=json.dumps(bad_graph))
        self.assertIn("geometry_warnings=", val_out)
        self.assertIn("OVERLAPPING_COLLINEAR_SEGMENTS", val_out)

    def test_csharp_v0280_source_contracts(self):
        asm_cs = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Assembly.cs").read_text(encoding="utf-8")
        aw_cs = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.AssemblyWrite.cs").read_text(encoding="utf-8")
        sm_cs = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.SheetMetal.cs").read_text(encoding="utf-8")

        self.assertIn('case "screw": return 17;', asm_cs)
        self.assertIn('if (mtype == 17) mj["pitch"] = dval;', asm_cs)
        self.assertIn("dim.SystemValue = screwPitch;", asm_cs)

        self.assertIn('"instance_name"', aw_cs)
        self.assertIn("comp.ComponentReference = instanceNames[i];", aw_cs)
        self.assertIn('cj["component_reference"] = cref;', asm_cs)
        self.assertIn("comp.ComponentReference", asm_cs)
        self.assertIn("comp.Name2 = instanceNames[i];", aw_cs)

        self.assertIn('p?.Value<double?>("relief_width")', sm_cs)
        self.assertIn('p?.Value<double?>("relief_depth")', sm_cs)
        self.assertIn('p?.Value<string>("sketch_names")', sm_cs)
        self.assertIn("efDef.AutoReliefType = reliefType;", sm_cs)
        self.assertNotIn("if (reqGap.HasValue && reqGap.Value >= 0.0)", sm_cs)


if __name__ == "__main__":
    unittest.main()
