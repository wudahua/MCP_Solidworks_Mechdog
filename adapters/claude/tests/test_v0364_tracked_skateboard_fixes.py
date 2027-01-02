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

import crosscad_ir  # noqa: E402
from adapters.claude import crosscad_export, crosscad_package, server, thin_ir_mapper  # noqa: E402


class TestV0364TrackedSkateboardFixes(unittest.TestCase):
    def test_v145_version_and_requirements_locked(self):
        self.assertEqual(crosscad_ir.__version__, "1.4.6")
        req = (REPO / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("CrossCAD-IR.git@0cb6515bfc054290b5e79dcd9318bb594b6570cf", req)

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

        # 3) Extrude thin_thickness2 aligned with CrossCAD-IR @v1.4.5:
        #    positive two_direction passes with UNCALIBRATED_EXTRUDE_SUBMODE warning; missing/invalid fails closed.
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
        self.assertTrue(rt["ok"], rt)
        self.assertEqual(rt["ir"]["nodes"][1]["thin_thickness2"], 0.003)
        self.assertTrue(
            any("UNCALIBRATED" in w or "thin" in w.lower() for w in rt["warnings"]),
            rt["warnings"],
        )
        g_thin_bad = json.loads(json.dumps(g_thin))
        g_thin_bad["nodes"][1].pop("thin_thickness2")
        rt_bad = crosscad_export.tighten_ir_to_profile(g_thin_bad, profile="1.4", strict_intent=True)
        self.assertFalse(rt_bad["ok"])

        # 4) @v1.4.5 extra guards: align_to_curve, revolve_type='blind', sweep orientation & 1e-12 threshold
        g_align_true = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                g_clean["nodes"][0],
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
                {"id": "n3", "type": "curve_pattern", "curve": "n1", "feature": "n2", "count": 4, "equal_spacing": True, "align_to_curve": True},
            ],
        }
        ra_t = crosscad_export.tighten_ir_to_profile(g_align_true, profile="1.4", strict_intent=True)
        self.assertFalse(ra_t["ok"])
        self.assertTrue(any(g.get("path") == "nodes.n3.align_to_curve" for g in ra_t["gaps"]))

        g_align_false = json.loads(json.dumps(g_align_true))
        g_align_false["nodes"][2]["align_to_curve"] = False
        ra_f = crosscad_export.tighten_ir_to_profile(g_align_false, profile="1.4", strict_intent=True)
        self.assertTrue(ra_f["ok"], ra_f)
        self.assertNotIn("align_to_curve", ra_f["ir"]["nodes"][2])

        g_rev_blind = json.loads(json.dumps(g_clean))
        g_rev_blind["nodes"][1]["revolve_type"] = "blind"
        g_rev_blind["nodes"] = g_rev_blind["nodes"][:2]
        rr_b = crosscad_export.tighten_ir_to_profile(g_rev_blind, profile="1.4", strict_intent=True)
        self.assertTrue(rr_b["ok"], rr_b)
        self.assertNotIn("revolve_type", rr_b["ir"]["nodes"][1])

        for bad_sweep_extra, expect_path in (
            ({"orientation": "twist_along_path"}, "nodes.n3.orientation"),
            ({"twist_angle": 1e-11}, "nodes.n3.twist_angle"),
        ):
            g_sw = {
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
                    {"id": "n3", "type": "sweep", "sketch": "n2", "path": "n1", **bad_sweep_extra},
                ],
            }
            rsw = crosscad_export.tighten_ir_to_profile(g_sw, profile="1.4", strict_intent=True)
            self.assertFalse(rsw["ok"])
            self.assertTrue(any(g.get("path") == expect_path for g in rsw["gaps"]), (bad_sweep_extra, rsw["gaps"]))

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
        self.assertIn('string srcTag = "face_closest_point";', asm_src)
        self.assertIn('ej["params_source"] = srcTag;', asm_src)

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
            self.assertEqual([n["type"] for n in g["nodes"]], ["component", "component", "mate", "belt_chain"])
            mate = g["nodes"][2]
            self.assertEqual(mate["sides"][0]["anchor"]["kind"], "datum_plane")
            self.assertTrue(mate["sides"][0]["anchor"]["origin_anchor_verified"])
            self.assertEqual(mate["sides"][1]["anchor"]["near"], [0.02, 0.01, 0.0])
            self.assertEqual(art["ir"]["omitted_mates"], [])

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

        # Floating-point overshoot 360.000000000001 on CirPattern2 clamps cleanly to 360.0
        cp = thin_ir_mapper._circular_pattern_node(
            {"name": "CirPattern2"},
            {
                "count": 40,
                "angle_deg": 360.000000000001,
                "axis_datums": ["top", "right"],
                "features": ["Cut-Extrude1"],
                "equal_spacing": True,
            },
            {"Cut-Extrude1": "n2"},
        )
        self.assertEqual(cp["angle_deg"], 360.0)

    def test_p63_package_exports_omitted_belt_mate_gaps_and_no_ambiguous_origin(self):
        part_ir = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.04}],
                },
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
            ],
        }
        asm_artifact = {
            "identity": {"source_path": r"C:\tmp\scooter.SLDASM", "source_filename": "scooter.SLDASM"},
            "recipe": {
                "mates": {
                    "mates": [
                        {"name": "BeltGear1", "type": "gear", "derived_from": "belt"},
                    ]
                }
            },
            "ir": {
                "status": "unverified",
                "graph": {
                    "schema_version": "0.8.0-mechdog-draft",
                    "document_type": "assembly",
                    "units": "meters",
                    "auto_generated": True,
                    "nodes": [
                        {
                            "id": "c1",
                            "type": "component",
                            "source": {"part_key": "part_a", "path": "parts/part_a.ir.json"},
                            "fixed": True,
                            "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                        },
                        {
                            "id": "c2",
                            "type": "component",
                            "source": {"part_key": "part_a", "path": "parts/part_a.ir.json"},
                            "fixed": False,
                            "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.2, 0, 0, 1],
                        },
                        {
                            "id": "m1",
                            "type": "mate",
                            "mate_type": "coincident",
                            "alignment": "aligned",
                            "sides": [
                                {"component": "c1", "anchor": {"kind": "datum_plane", "near": [0.0, 0.0, 0.0], "dir": [0.0, 0.0, 1.0], "origin_anchor_verified": True}},
                                {"component": "c2", "anchor": {"kind": "plane", "near": [0.01, 0.01, 0.0], "dir": [0.0, 0.0, 1.0]}},
                            ],
                        },
                    ],
                },
                "omitted_mates": [{"name": "BeltGear1", "type": "gear", "reason": "derived_from_belt"}],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            art_path = pathlib.Path(td) / "scooter.analysis.json"
            art_path.write_text(json.dumps(asm_artifact), encoding="utf-8")
            out_dir2 = pathlib.Path(td) / "pkg2"
            res2 = crosscad_package.export_crosscad_package(
                str(out_dir2),
                parts=[{"source_name": "part_a.SLDPRT", "part_key": "part_a", "ir": part_ir, "baseline": {}}],
                assemblies=[{"artifact_path": str(art_path), "part_key": "scooter"}],
                profile="1.4",
                strict_profile=True,
                allow_partial=True,
            )
            self.assertEqual(res2["status"], "EXPORTED")
            compat = json.loads((out_dir2 / "compatibility.json").read_text(encoding="utf-8"))
            manifest = json.loads((out_dir2 / "manifest.json").read_text(encoding="utf-8"))
            asm_c = compat["assemblies"]["scooter"]
            self.assertTrue(asm_c["partial"])
            self.assertTrue(any(g.get("reason") == "derived_from_belt" and g.get("node_id") == "BeltGear1" for g in asm_c["gaps"]))
            self.assertTrue(any(g.get("reason") == "derived_from_belt" and g.get("scope") == "scooter" for g in manifest["gaps"]))
            asm_ir = json.loads((out_dir2 / "assemblies" / "scooter.ir.json").read_text(encoding="utf-8"))
            vrep = crosscad_ir.verify_export(asm_ir, profile="1.4", strict_fields=True)
            self.assertTrue(vrep["ok"], vrep)
            warn_codes = {w.get("code") for w in (vrep.get("warnings") or []) if isinstance(w, dict)}
            self.assertNotIn("ORIGIN_ANCHOR_AMBIGUOUS", warn_codes)

    def test_item2_fillet_smooth_seam_filter_and_tangent_chain_dedup(self):
        analyze_src = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("TryIsSmoothTangentSeam", analyze_src)
        self.assertIn('flj["filtered_smooth_seam_count"]', analyze_src)
        self.assertIn('flj["deduped_tangent_chain_count"]', analyze_src)

        # Stadium-slot ('link'-like): 4 vertical smooth seams + 2x4 tangent outer loops + 4 hole circles = 16 edges
        L = 0.03
        R = 0.00325
        H = 0.0015
        art_edges = []
        idx = 1

        def _add_art(kind, sp, ep, mid):
            nonlocal idx
            art_edges.append({"i": idx, "kind": kind, "start": sp, "end": ep, "mid": mid})
            idx += 1

        # Bottom outer loop (z=0): 2 lines + 2 arcs
        _add_art("line", [-L, -R, 0.0], [L, -R, 0.0], [0.0, -R, 0.0])
        _add_art("arc", [L, -R, 0.0], [L, R, 0.0], [L + R, 0.0, 0.0])
        _add_art("line", [L, R, 0.0], [-L, R, 0.0], [0.0, R, 0.0])
        _add_art("arc", [-L, R, 0.0], [-L, -R, 0.0], [-L - R, 0.0, 0.0])
        # Top outer loop (z=H): 2 lines + 2 arcs (intentionally flip 1 line to test orientation-invariant join)
        _add_art("line", [-L, -R, H], [L, -R, H], [0.0, -R, H])
        _add_art("arc", [L, -R, H], [L, R, H], [L + R, 0.0, H])
        _add_art("line", [-L, R, H], [L, R, H], [0.0, R, H])
        _add_art("arc", [-L, R, H], [-L, -R, H], [-L - R, 0.0, H])

        seam_edges = [
            {"near": [sx, sy, H / 2.0], "kind": "line", "dihedral_deg": 180.0}
            for sx in (-L, L)
            for sy in (-R, R)
        ]
        loop_edges = [{"near": e["mid"], "kind": e["kind"]} for e in art_edges]
        circle_edges = [
            {"near": [cx, 0.0, cz], "kind": "circle"}
            for cx in (-L, L)
            for cz in (0.0, H)
        ]
        all_16 = seam_edges + loop_edges + circle_edges
        self.assertEqual(len(all_16), 16)

        def _make_graph(prop_tan: bool):
            return {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": [
                    {
                        "id": "n1",
                        "type": "sketch",
                        "ref": {"datum": "front"},
                        "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                        "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                    },
                    {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": H, "reversed": False},
                    {
                        "id": "n3",
                        "type": "fillet",
                        "radius": 0.0001,
                        "propagate_tangent": prop_tan,
                        "edges": json.loads(json.dumps(all_16)),
                    },
                ],
            }

        art = {"recipe": {"edges": art_edges}}
        # propagate_tangent=True: 16 -> 6 (4 seams dropped + 2x3 tangent chain duplicates dropped; 4 circles kept)
        r_true = crosscad_export.tighten_ir_to_profile(_make_graph(True), profile="1.4", artifact=art, strict_intent=True)
        self.assertTrue(r_true["ok"], r_true)
        self.assertEqual(len(r_true["ir"]["nodes"][2]["edges"]), 6)

        # propagate_tangent=False: 16 -> 12 (only 4 smooth seams dropped; all 12 sharp edges kept)
        r_false = crosscad_export.tighten_ir_to_profile(_make_graph(False), profile="1.4", artifact=art, strict_intent=True)
        self.assertTrue(r_false["ok"], r_false)
        self.assertEqual(len(r_false["ir"]["nodes"][2]["edges"]), 12)


if __name__ == "__main__":
    unittest.main()
