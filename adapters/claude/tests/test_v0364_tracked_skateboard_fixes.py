"""v0.36.4 regression tests for Tracked Skateboard (`全地形履带滑板车`) P1/P2/P3/P4/P6/P7 fixes."""
from __future__ import annotations

import json
import math
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = pathlib.Path(__file__).resolve().parents[3]
ADAPTER_DIR = REPO / "adapters" / "claude"
for p in (str(REPO), str(ADAPTER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from adapters.claude import crosscad_export, server, thin_ir_mapper  # noqa: E402


class TestV0364TrackedSkateboardFixes(unittest.TestCase):
    def test_p1_sketch_cs_keeps_addtodb_true_and_arc_presnap_threshold(self):
        src = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Sketch.cs"
        ).read_text(encoding="utf-8")
        self.assertNotIn("smAll.AddToDB = !mergeEndpoints;", src)
        self.assertIn("smAll.AddToDB = true;", src)
        self.assertIn('SketchAddConstraints("sgMERGEPOINTS")', src)
        self.assertIn("Math.Abs(r1 - r2) > 1e-8 && Math.Abs(r1 - r2) <= 1e-4", src)

    def test_p2_auto_generated_nonzero_offset_flipped_frame_converts_reversed(self):
        g_auto = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "auto_generated": True,
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": -0.025},
                    "frame": {"origin": [0.0, 0.0, -0.025], "xdir": [-1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                },
                {
                    "id": "n2",
                    "type": "extrude",
                    "sketch": "n1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "reversed": False,
                },
            ],
        }
        res_auto = crosscad_export.tighten_ir_to_profile(g_auto, profile="1.4", strict_intent=True)
        self.assertTrue(res_auto["ok"], res_auto)
        self.assertTrue(res_auto["ir"]["nodes"][1]["reversed"])

        # Hand-authored (auto_generated omitted) keeps legacy non-zero offset behavior unchanged
        g_hand = json.loads(json.dumps(g_auto))
        g_hand.pop("auto_generated", None)
        res_hand = crosscad_export.tighten_ir_to_profile(g_hand, profile="1.4", strict_intent=True)
        self.assertTrue(res_hand["ok"], res_hand)
        self.assertFalse(res_hand["ir"]["nodes"][1]["reversed"])

    def test_p3_sweep_twist_readback_mapper_and_export_fail_closed(self):
        analyze_src = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("def.TwistControlType", analyze_src)
        self.assertIn("def.GetTwistAngle()", analyze_src)
        self.assertIn('sj["twist_verified"] = true;', analyze_src)

        def _ensure_curve(cname):
            return "n1" if cname == "草图1" else "n2"

        node = thin_ir_mapper._solid_sweep_node(
            {"name": "扫描1", "type": "Sweep", "dimensions": []},
            {
                "profile_sketch": "草图2",
                "path_sketch": "草图1",
                "twist_control_type": "constant_twist_along_path",
                "twist_angle": 43.98229715,
                "twist_verified": True,
            },
            _ensure_curve,
        )
        self.assertEqual(node["twist_ctrl"], "constant_twist_along_path")
        self.assertAlmostEqual(node["twist_angle"], 43.98229715, places=6)

        # Legacy sweep carrying D4@ twist dimension without metadata must fail closed
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError):
            thin_ir_mapper._solid_sweep_node(
                {"name": "扫描1", "type": "Sweep", "dimensions": [{"name": "D4@扫描1@spring.Part", "value_si": 43.982297}]},
                {"profile_sketch": "草图2", "path_sketch": "草图1"},
                _ensure_curve,
            )

        # Layer 1 export must fail closed on twisted sweep instead of silently stripping twist
        g_tw = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.05}],
                },
                {
                    "id": "n2",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
                    "profile": [{"kind": "circle", "cx": 0.01, "cy": 0.0, "diameter": 0.004}],
                },
                {
                    "id": "n3",
                    "type": "sweep",
                    "sketch": "n2",
                    "path": "n1",
                    "twist_ctrl": "constant_twist_along_path",
                    "twist_angle": 2.0 * math.pi * 7.0,
                },
            ],
        }
        res_tw = crosscad_export.tighten_ir_to_profile(g_tw, profile="1.4", strict_intent=True)
        self.assertFalse(res_tw["ok"])
        self.assertTrue(any(g.get("code") == "GAP_UNSUPPORTED_SUBMODE" and g.get("node_id") == "n3" for g in res_tw["gaps"]))

    def test_p4_pattern_revolve_and_thin_thickness2_hygiene(self):
        # 1) Redundant revolve_type='one_direction' stripped; circular_pattern.geometry_pattern=True moved to extensions.solidworks
        g_clean = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [
                        {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.02, "y2": 0.0},
                        {"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.02, "y2": 0.02},
                        {"kind": "line", "x1": 0.02, "y1": 0.02, "x2": 0.01, "y2": 0.02},
                        {"kind": "line", "x1": 0.01, "y1": 0.02, "x2": 0.01, "y2": 0.0},
                    ],
                },
                {
                    "id": "n2",
                    "type": "revolve",
                    "sketch": "n1",
                    "operation": "boss",
                    "revolve_type": "one_direction",
                    "angle": 2.0 * math.pi,
                    "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02},
                },
                {
                    "id": "n3",
                    "type": "circular_pattern",
                    "feature": "n2",
                    "axis": {"datums": ["front", "right"]},
                    "count": 3,
                    "angle_deg": 360.0,
                    "equal_spacing": True,
                    "geometry_pattern": True,
                },
                {
                    "id": "n4",
                    "type": "linear_pattern",
                    "feature": "n2",
                    "direction": [1.0, 0.0, 0.0],
                    "spacing": 0.03,
                    "count": 2,
                    "flip": True,
                },
            ],
        }
        rc = crosscad_export.tighten_ir_to_profile(g_clean, profile="1.4", strict_intent=True)
        self.assertTrue(rc["ok"], rc)
        self.assertNotIn("revolve_type", rc["ir"]["nodes"][1])
        self.assertTrue(rc["ir"]["nodes"][2]["extensions"]["solidworks"]["geometry_pattern"])
        self.assertEqual(rc["ir"]["nodes"][3]["direction"], [-1.0, -0.0, -0.0])
        self.assertNotIn("flip", rc["ir"]["nodes"][3])

        # 2) Fail-closed on curve_pattern.tangent_to_curve=True & offset_curve=True
        g_cp = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                g_clean["nodes"][0],
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
                {
                    "id": "n3",
                    "type": "curve_pattern",
                    "curve": "n1",
                    "feature": "n2",
                    "count": 4,
                    "equal_spacing": True,
                    "tangent_to_curve": True,
                    "offset_curve": True,
                    "flip": False,
                    "geometry_pattern": False,
                },
            ],
        }
        rcp = crosscad_export.tighten_ir_to_profile(g_cp, profile="1.4", strict_intent=True)
        self.assertFalse(rcp["ok"])
        paths = {g.get("path") for g in rcp["gaps"]}
        self.assertIn("nodes.n3.tangent_to_curve", paths)
        self.assertIn("nodes.n3.offset_curve", paths)

        # 3) Fail-closed on extrude.thin_thickness2 / two_direction
        g_thin = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                g_clean["nodes"][0],
                {
                    "id": "n2",
                    "type": "extrude",
                    "sketch": "n1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "reversed": False,
                    "thin": True,
                    "thin_type": "two_direction",
                    "thin_thickness": 0.002,
                    "thin_thickness2": 0.003,
                },
            ],
        }
        rt = crosscad_export.tighten_ir_to_profile(g_thin, profile="1.4", strict_intent=True)
        self.assertFalse(rt["ok"])
        self.assertTrue(any(g.get("path") == "nodes.n2.thin_thickness2" for g in rt["gaps"]))

    def test_p6_assembly_readmates_and_auto_ir_block(self):
        asm_src = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Assembly.cs"
        ).read_text(encoding="utf-8")
        self.assertIn('ej["is_datum_plane"] = true;', asm_src)
        self.assertIn('ej["params_source"] = "face_closest_point";', asm_src)

        def fake_call_raw(tool, params):
            if tool == "analyze_assembly" and params.get("analysis_type") == "components":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [
                            json.dumps(
                                {
                                    "component_count": 2,
                                    "components": [
                                        {
                                            "name": "partA-1",
                                            "path": r"C:\tmp\partA.SLDPRT",
                                            "fixed": True,
                                            "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.0, 0.0, 1.0],
                                        },
                                        {
                                            "name": "partB-1",
                                            "path": r"C:\tmp\partB.SLDPRT",
                                            "fixed": False,
                                            "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.2, 0.0, 0.0, 1.0],
                                        },
                                    ],
                                }
                            )
                        ]
                    },
                }
            if tool == "analyze_assembly" and params.get("analysis_type") == "mates":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [
                            json.dumps(
                                {
                                    "mate_count": 2,
                                    "total_mate_count": 2,
                                    "has_more": False,
                                    "mates": [
                                        {
                                            "name": "Coincident1",
                                            "type": "coincident",
                                            "alignment": "aligned",
                                            "entities": [
                                                {"component": "partA-1", "kind": "plane", "is_datum_plane": True, "params": [0.1, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0]},
                                                {"component": "partB-1", "kind": "plane", "params": [0.22, 0.01, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0]},
                                            ],
                                        },
                                        {
                                            "name": "BeltGear1",
                                            "type": "gear",
                                            "derived_from": "belt",
                                            "entities": [
                                                {"component": "partA-1", "kind": "cylinder", "params": [0.1, 0.0, 0.0, 0.0, 0.0, 1.0, 0.02]},
                                                {"component": "partB-1", "kind": "cylinder", "params": [0.2, 0.0, 0.0, 0.0, 0.0, 1.0, 0.02]},
                                            ],
                                        },
                                    ],
                                }
                            )
                        ]
                    },
                }
            return {"status": "COMPLETED", "cadState": {"features": []}}

        with tempfile.TemporaryDirectory() as td:
            asm_file = pathlib.Path(td) / "demo.SLDASM"
            asm_file.write_bytes(b"placeholder")
            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server._save_assembly_analysis(str(asm_file), "deadbeef" * 8)
            self.assertIn("COMPLETED", out)
            art = json.loads((pathlib.Path(td) / ".mechdog" / "demo.SLDASM.analysis.json").read_text(encoding="utf-8"))
            self.assertIsInstance(art["ir"], dict)
            self.assertEqual(art["ir"]["status"], "unverified")
            g = art["ir"]["graph"]
            self.assertEqual([n["type"] for n in g["nodes"]], ["component", "component", "mate"])
            mate = g["nodes"][2]
            self.assertEqual(mate["sides"][0]["anchor"]["kind"], "datum_plane")
            self.assertTrue(mate["sides"][0]["anchor"]["origin_anchor_verified"])
            self.assertEqual(mate["sides"][1]["anchor"]["near"], [0.02, 0.01, 0.0])
            self.assertEqual(art["ir"]["omitted_mates"], [{"name": "BeltGear1", "type": "gear", "reason": "derived_from_belt"}])

    def test_p7_ref_axis_readback_and_resolution(self):
        analyze_src = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("TryReadRefAxis(feat, type, fj);", analyze_src)
        self.assertIn("ra?.GetRefAxisParams()", analyze_src)

        sk = {"frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}}
        ax_z = thin_ir_mapper._resolve_named_ref_axis(
            "基准轴1",
            sk,
            {"基准轴1": {"origin": [0.0, 0.0, -0.05], "direction": [0.0, 0.0, 1.0]}},
        )
        self.assertEqual(ax_z, {"datums": ["top", "right"]})

        ax_2d = thin_ir_mapper._resolve_named_ref_axis(
            "AxisOff",
            sk,
            {"AxisOff": {"origin": [0.02, 0.0, 0.0], "direction": [0.0, 1.0, 0.0]}},
        )
        self.assertEqual(ax_2d, {"x1": 0.02, "y1": 0.0, "x2": 0.02, "y2": 0.05})


if __name__ == "__main__":
    unittest.main()
