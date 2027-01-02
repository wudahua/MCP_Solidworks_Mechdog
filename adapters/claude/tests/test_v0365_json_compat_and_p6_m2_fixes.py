"""Regression tests for v0.36.4 field reports (strict JSON compat, candela draft_outward,
Belt1-4 auto-IR CurvePattern, P6 off-origin face anchors & belt_chain, M5/M6 C# guards)."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
ADAPTER_DIR = REPO / "adapters" / "claude"
for p in (str(REPO), str(ADAPTER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import crosscad_ir  # noqa: E402
from adapters.claude import crosscad_export, crosscad_package, server, thin_ir_mapper  # noqa: E402


def _load_module(name: str, rel_path: str):
    path = REPO / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestV0365JsonCompatAndP6M2Fixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.verifier = _load_module("step_reverse_verifier_test", "cad-planner/step_reverse/verifier.py")
        cls.smoke = _load_module("live_smoke_suite_test", "scripts/live_smoke_suite.py")

    def test_step_reverse_verifier_parses_strict_json_and_legacy_text(self):
        strict_mp = json.dumps({
            "status": "COMPLETED",
            "analysis_type": "mass_properties",
            "state_version": 4,
            "document": "part.SLDPRT",
            "sketch": None,
            "data": {"volume": 4.8e-6, "surface_area": 0.002},
        })
        self.assertAlmostEqual(self.verifier._parse_mass_volume(strict_mp), 4.8e-6)
        self.assertAlmostEqual(
            self.verifier._parse_mass_volume("COMPLETED | features=['volume=1.25e-05']"),
            1.25e-5,
        )
        self.assertIsNone(self.verifier._parse_mass_volume('{"status":"COMPLETED","data":{}}'))

    def test_live_smoke_parsers_handle_strict_json_and_legacy_features(self):
        geom_json = json.dumps({
            "status": "COMPLETED",
            "analysis_type": "geometry",
            "state_version": 2,
            "document": "p.SLDPRT",
            "sketch": None,
            "data": {"bodies": 2, "faces": 12},
        })
        self.assertEqual(self.smoke._parse_json_feature(geom_json)["bodies"], 2)

        bodies_json = json.dumps({
            "status": "COMPLETED",
            "analysis_type": "bodies",
            "state_version": 3,
            "document": "p.SLDPRT",
            "sketch": None,
            "data": {"surface_body_count": 2, "surface_bodies": [{"area": 0.001}, {"area": 0.002}]},
        })
        self.assertEqual(len(self.smoke._parse_json_feature(bodies_json)["surface_bodies"]), 2)

        mp_json = json.dumps({
            "status": "COMPLETED",
            "analysis_type": "mass_properties",
            "state_version": 4,
            "document": "p.SLDPRT",
            "sketch": None,
            "data": {"volume": 9.1e-6},
        })
        self.assertAlmostEqual(self.smoke._parse_volume(mp_json), 9.1e-6)
        self.assertAlmostEqual(self.smoke._parse_volume("COMPLETED | features=['volume=3.2e-05']"), 3.2e-5)

        legacy = "COMPLETED | state_version=5 | features=['{\"hide_sketches_and_planes\": true, \"hidden_sketches\": 2}']"
        self.assertEqual(self.smoke._parse_json_feature(legacy)["hidden_sketches"], 2)

    def test_analyze_model_docstring_and_schema_document_strict_json(self):
        srv_src = (REPO / "adapters" / "claude" / "server.py").read_text(encoding="utf-8")
        self.assertIn('{"status":"COMPLETED","analysis_type":"...","state_version":<int>,"document":"...","sketch":<str|null>,"data":<dict|list>}', srv_src)
        schemas = json.loads((REPO / "execution" / "solidworks" / "contracts" / "tool-schemas.json").read_text(encoding="utf-8"))
        out_desc = schemas["analyze_model"]["output"]
        self.assertIn("strict standard JSON", out_desc)
        self.assertIn("next_offset", out_desc)

    def test_candela_draft_outward_always_explicit_bool(self):
        node = thin_ir_mapper._extrude_node(
            {"name": "凸台-拉伸3", "type": "ICE"},
            {
                "operation": "boss",
                "end": "blind",
                "depth": 0.035,
                "reversed": True,
                "draft_angle": 0.069812995547,
            },
        )
        self.assertIs(node["draft_outward"], False)

        g = {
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
                {**node, "id": "n2", "sketch": "n1"},
            ],
        }
        exp = crosscad_export.tighten_ir_to_profile(g, profile="1.4", strict_intent=True)
        self.assertTrue(exp["ok"], exp)
        self.assertIs(exp["ir"]["nodes"][1]["draft_outward"], False)
        vrep = crosscad_ir.verify_export(exp["ir"], profile="1.4", strict_fields=True)
        self.assertTrue(vrep["ok"], vrep)

        snode = thin_ir_mapper._surface_extrude_node(
            {"name": "SurfExt1"},
            {"depth": 0.01, "draft_angle_deg": 2.0},
        )
        self.assertIs(snode["draft_outward"], False)

    def test_curve_pattern_auto_ir_mapping_and_v145_fail_closed(self):
        features = [
            {
                "name": "Sketch2",
                "type": "BeltProfileFeature",
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {"segments": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.1, "y2": 0.0}]},
            },
            {
                "name": "Extrude-Thin1",
                "type": "ExtruThin",
                "parent_sketch": "Sketch2",
                "extrude": {
                    "operation": "boss",
                    "end": "mid_plane",
                    "depth": 0.025,
                    "thin": True,
                    "thin_type": "one_direction",
                    "thin_thickness": 0.003,
                },
            },
            {
                "name": "Sketch3",
                "type": "ProfileFeature",
                "plane": {"ref": "Top Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 0, -1]}},
                "sketch": {"segments": [
                    {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
                    {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.01},
                    {"kind": "line", "x1": 0.01, "y1": 0.01, "x2": 0.0, "y2": 0.01},
                    {"kind": "line", "x1": 0.0, "y1": 0.01, "x2": 0.0, "y2": 0.0},
                ]},
            },
            {
                "name": "Boss-Extrude1",
                "type": "ICE",
                "effective_type": "Boss",
                "parent_sketch": "Sketch3",
                "extrude": {"operation": "boss", "end": "blind", "depth": 0.005, "reversed": False},
            },
            {
                "name": "CrvPattern1",
                "type": "CurvePattern",
                "curve_pattern": {
                    "count": 56,
                    "equal_spacing": True,
                    "spacing": 0.05,
                    "tangent_to_curve": True,
                    "offset_curve": False,
                    "flip": False,
                    "geometry_pattern": False,
                    "curve": "Sketch2",
                    "features": ["Boss-Extrude1"],
                },
            },
        ]
        # Direct helper test for _curve_pattern_node
        cp_node = thin_ir_mapper._curve_pattern_node(
            features[4],
            features[4]["curve_pattern"],
            {"Sketch2": "n1", "Boss-Extrude1": "n4"},
            lambda _nm: "n1",
        )
        self.assertEqual(cp_node["type"], "curve_pattern")
        self.assertEqual(cp_node["curve"], "n1")
        self.assertEqual(cp_node["feature"], "n4")
        self.assertTrue(cp_node["tangent_to_curve"])

        # Body-level CurvePattern (Belt3-27 曲线阵列2: body_pattern=True, body_names=['倒角4'])
        cp_body = thin_ir_mapper._curve_pattern_node(
            {"name": "曲线阵列2", "type": "CurvePattern"},
            {
                "count": 57,
                "equal_spacing": True,
                "spacing": 1e-8,
                "flip": False,
                "tangent_to_curve": True,
                "offset_curve": True,
                "geometry_pattern": False,
                "curve": "草图1",
                "body_pattern": True,
                "body_count": 1,
                "body_names": ["倒角4"],
            },
            {"草图1": "n1", "倒角4": "n11"},
            lambda _nm: "n1",
        )
        self.assertEqual(cp_body["bodies"], ["n11"])
        self.assertNotIn("feature", cp_body)
        self.assertNotIn("features", cp_body)
        self.assertNotIn("spacing", cp_body)
        self.assertTrue(cp_body["tangent_to_curve"])
        self.assertTrue(cp_body["offset_curve"])
        sys.path.insert(0, str(REPO / "compiler" / "solidworks"))
        from pycompiler import ir_schema as _ir_schema  # noqa: PLC0415
        val_errs = _ir_schema.validate({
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
                {"id": "n11", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
                {"id": "n12", **cp_body},
            ],
        })
        self.assertEqual(val_errs, [])
        from pycompiler import lowering as _lowering  # noqa: PLC0415
        ops = _lowering.lower_curve_pattern(cp_body, "草图1", body_names=["倒角4"])
        self.assertEqual(json.loads(ops[0].params["bodies_json"]), ["倒角4"])

        # Layer 1 export must still fail closed honestly on tangent_to_curve=True
        g = {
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
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
                {"id": "n3", **{**cp_node, "curve": "n1", "feature": "n2"}},
            ],
        }
        exp = crosscad_export.tighten_ir_to_profile(g, profile="1.4", strict_intent=True)
        self.assertFalse(exp["ok"])
        self.assertTrue(any(gap.get("code") == "GAP_UNSUPPORTED_SUBMODE" and gap.get("node_id") == "n3" for gap in exp["gaps"]))

    def test_p6_belt_chain_lock_to_sketch_and_verified_zero_anchors(self):
        comps = {
            "components": [
                {"name": "p1-1", "path": r"C:\tmp\p1.SLDPRT", "fixed": True, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.0, 0.0, 1.0]},
                {"name": "p2-1", "path": r"C:\tmp\p2.SLDPRT", "fixed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.2, 0.0, 0.0, 1.0]},
                {"name": "p3-1", "path": r"C:\tmp\p3.SLDPRT", "fixed": False, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.3, 0.0, 0.0, 1.0]},
            ]
        }
        mates = {
            "mates": [
                {
                    "name": "CoincPin",
                    "type": "coincident",
                    "alignment": "aligned",
                    "entities": [
                        {"component": "p1-1", "kind": "plane", "params_source": "face_closest_point", "params": [0.1, 0.0, 0.0, 0.0, 0.0, -1.0, 0.0, 0.0]},
                        {"component": "p2-1", "kind": "plane", "params_source": "face_closest_point_off_origin", "params": [0.21, 0.0, 0.0, 0.0, 0.0, -1.0, 0.0, 0.0]},
                    ],
                },
                {
                    "name": "ConcCircle",
                    "type": "concentric",
                    "entities": [
                        {"component": "p1-1", "kind": "circle", "origin_geom_verified": True, "params": [0.1, 0.0, 0.0, 0.0, 0.0, 1.0, 0.015, 0.0]},
                        {"component": "p2-1", "kind": "cylinder", "params": [0.2, 0.02, 0.0, 0.0, 0.0, 1.0, 0.015, 0.0]},
                    ],
                },
                {
                    "name": "BeltMate1",
                    "type": "gear",
                    "derived_from": "belt",
                    "entities": [
                        {"component": "p1-1", "kind": "cylinder", "params": [0.1, 0.02, 0.0, 0.0, 0.0, 1.0, 0.03, 0.0]},
                        {"component": "p2-1", "kind": "cylinder", "params": [0.2, 0.02, 0.0, 0.0, 0.0, 1.0, 0.03, 0.0]},
                    ],
                },
                {
                    "name": "BeltMate2",
                    "type": "gear",
                    "derived_from": "belt",
                    "entities": [
                        {"component": "p2-1", "kind": "cylinder", "params": [0.2, 0.02, 0.0, 0.0, 0.0, 1.0, 0.03, 0.0]},
                        {"component": "p3-1", "kind": "cylinder", "params": [0.3, 0.02, 0.0, 0.0, 0.0, 1.0, 0.03, 0.0]},
                    ],
                },
                {
                    "name": "LockToSketchMate1",
                    "type": "lock_to_sketch",
                    "entities": [
                        {"component": None, "kind": "line", "params": [0, 0, 0, 1, 0, 0, 0, 0]},
                    ],
                },
            ]
        }
        ir_block = server._build_assembly_ir_from_recipe(comps, mates, [])
        self.assertIsNotNone(ir_block)
        nodes = ir_block["graph"]["nodes"]
        bcs = [n for n in nodes if n["type"] == "belt_chain"]
        self.assertEqual(len(bcs), 1)
        self.assertEqual(len(bcs[0]["pulleys"]), 3)
        self.assertEqual(ir_block["omitted_mates"], [{"name": "LockToSketchMate1", "type": "lock_to_sketch", "reason": "unsupported_mate_type"}])
        exp = crosscad_export.tighten_ir_to_profile(ir_block["graph"], profile="1.4", allow_partial=True)
        self.assertTrue(exp["ok"], exp)
        self.assertEqual([o["type"] for o in exp["omitted_nodes"]], ["belt_chain"])

    def test_real_dtv_complete_recipe_tightens_with_zero_fake_anchors(self):
        real_path = pathlib.Path(r"D:\WorkBuddy Space 20261021\逆向-全地形履带滑板车\.mechdog\dtv_complete.SLDASM.analysis.json")
        if not real_path.is_file():
            self.skipTest("dtv_complete.SLDASM.analysis.json not present on this machine")
        art = json.loads(real_path.read_text(encoding="utf-8"))
        comps = art["recipe"]["components"]
        mates = art["recipe"]["mates"]
        pfs = (art.get("relationships") or {}).get("part_files") or []
        ir_block = server._build_assembly_ir_from_recipe(comps, mates, pfs)
        self.assertIsNotNone(ir_block)
        bcs = [n for n in ir_block["graph"]["nodes"] if n["type"] == "belt_chain"]
        self.assertEqual([len(bc["pulleys"]) for bc in bcs], [2, 2, 6, 6])
        self.assertEqual(
            [om["reason"] for om in ir_block["omitted_mates"]],
            ["unsupported_mate_type"] * 4,
        )
        exp = crosscad_export.tighten_ir_to_profile(ir_block["graph"], profile="1.4", allow_partial=True)
        self.assertTrue(exp["ok"], exp)
        self.assertEqual(len(exp["omitted_nodes"]), 4)
        self.assertTrue(all(o["type"] == "belt_chain" for o in exp["omitted_nodes"]))

    def test_csharp_guards_present(self):
        analyze_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        asm_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Assembly.cs"
        ).read_text(encoding="utf-8")
        feat_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs"
        ).read_text(encoding="utf-8")
        self.assertIn('ej["draft_outward"] = flipSide ? !ed2.GetDraftOutward(true) : ed2.GetDraftOutward(true);', analyze_src)
        self.assertIn("BeltProfileFeature", analyze_src)
        self.assertIn("sheetBodies >= 25 || totalBodies >= 100", analyze_src)
        self.assertIn("f0.IGetSurface() == null || f1.IGetSurface() == null", analyze_src)
        self.assertIn("face_closest_point_off_origin", asm_src)
        self.assertIn('ej["origin_geom_verified"] = true;', asm_src)
        self.assertIn("SWEEP_PROFILE_OFF_PATH", feat_src)
        self.assertIn("PrincipalAxisStrict(nx, ny, nz)", analyze_src)
        self.assertIn("const double near1 = 0.999999, near0 = 1e-4;", analyze_src)
        self.assertIn('pj["face_anchor"] = new JArray', analyze_src)

    def test_tilted_plane_0p3_deg_does_not_collapse_to_top_datum(self):
        tilted_frame = {
            "origin": [0.001135541, -0.217315993, 0.0],
            "xdir": [0.99998634842, 0.005225224689, 0.0],
            "ydir": [0.0, 0.0, -1.0],
        }
        segs = [
            {"kind": "line", "x1": 0.23316803, "y1": -0.04, "x2": 0.24816803, "y2": -0.04},
            {"kind": "line", "x1": 0.23316803, "y1": 0.04, "x2": 0.24816803, "y2": 0.04},
        ]
        # 1) Legacy artifact mis-labeled "Top Plane" with face_anchor -> uses ref.face.near == face_anchor
        detail_fa = {
            "plane": {
                "ref": "Top Plane",
                "offset": -0.217316,
                "support_kind": "face",
                "face_anchor": [0.340141, -0.215545, 0.0],
                "frame": tilted_frame,
            },
            "sketch": {"segments": segs},
        }
        n_fa = thin_ir_mapper._sketch_node({"name": "Sketch3"}, "n3", lambda _nm: detail_fa)
        self.assertNotIn("datum", n_fa["ref"])
        self.assertEqual(n_fa["ref"], {"face": {"near": [0.340141, -0.215545, 0.0], "kind": "plane"}})

        # 2) Without face_anchor -> projects 2D sketch midpoint through frame onto the tilted face
        detail_mid = {
            "plane": {"ref": "Top Plane", "offset": -0.217316, "frame": tilted_frame},
            "sketch": {"segments": segs},
        }
        n_mid = thin_ir_mapper._sketch_node({"name": "Sketch3"}, "n3", lambda _nm: detail_mid)
        self.assertNotIn("datum", n_mid["ref"])
        self.assertEqual(n_mid["ref"]["face"]["kind"], "plane")
        near = n_mid["ref"]["face"]["near"]
        self.assertAlmostEqual(near[0], 0.001135541 + 0.24066803 * 0.99998634842, places=6)
        self.assertAlmostEqual(near[1], -0.217315993 + 0.24066803 * 0.005225224689, places=6)
        self.assertAlmostEqual(near[2], 0.0, places=6)

        # 3) Tilted ref_plane still emits ref.plane
        detail_rp = {
            "plane": {"ref": "Top Plane", "support_kind": "ref_plane", "frame": tilted_frame},
            "sketch": {"segments": segs},
        }
        n_rp = thin_ir_mapper._sketch_node({"name": "Sketch3"}, "n3", lambda _nm: detail_rp)
        self.assertIn("plane", n_rp["ref"])
        self.assertNotIn("face", n_rp["ref"])


if __name__ == "__main__":
    unittest.main()
