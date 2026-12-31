"""Regression tests for CrossCAD-IR Surface v2.0 §7.2 P0 fail-closed guardrails."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

import crosscad_adapter  # noqa: E402
import crosscad_export  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema  # noqa: E402


def _rect_sketch(nid: str, *, offset: float = 0.0, size: float = 0.02) -> dict:
    h = size / 2.0
    return {
        "id": nid,
        "type": "sketch",
        "ref": {
            "datum": "front",
            "offset": offset,
            "frame": {"origin": [0.0, 0.0, offset], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
        },
        "profile": [
            {"kind": "line", "x1": -h, "y1": -h, "x2": h, "y2": -h},
            {"kind": "line", "x1": h, "y1": -h, "x2": h, "y2": h},
            {"kind": "line", "x1": h, "y1": h, "x2": -h, "y2": h},
            {"kind": "line", "x1": -h, "y1": h, "x2": -h, "y2": -h},
        ],
    }


class TestV0354SurfaceP0Guards(unittest.TestCase):
    def test_csharp_surface_and_solid_loft_continuity_fail_closed(self) -> None:
        surface_cs = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")

        # 1) surface_feature(loft) decouples G1 and rejects G2/curvature/default
        self.assertIn("loftUnsupportedValues", surface_cs)
        self.assertIn("surface_feature(loft) does not support G2/curvature/default continuity", surface_cs)
        self.assertNotIn(
            'if (s == "tangent" || s == "g1" || s == "all_faces" || s == "curvature" || s == "g2")',
            surface_cs,
        )
        self.assertIn(
            'if (s == "tangent" || s == "g1" || s == "all_faces" || s == "tangency_to_face")',
            surface_cs,
        )

        # 2) surface_feature(boundary) fails closed on SetNetBlendCurveData error and refuses fallback
        self.assertIn("surface_feature(boundary) SetNetBlendCurveData(start=", surface_cs)
        self.assertIn("surface_feature(boundary) SetNetBlendCurveData(end=", surface_cs)
        self.assertIn("hasExplicitBoundaryContinuity", surface_cs)
        self.assertIn("refusing to silently fall back to InsertLoftRefSurface2", surface_cs)

        # 3) solid loft in Features.cs rejects face G1/G2 continuity
        features_cs = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Features.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("solidLoftUnsupportedFaceTan", features_cs)
        self.assertIn("extrude_feature(loft) does not support face G1/G2 continuity", features_cs)

    def test_ir_schema_and_l1_surface_offset_reverse_rules(self) -> None:
        g_v14_legacy = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                _rect_sketch("s1"),
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {"id": "o1", "type": "surface_offset", "surface": "p1", "distance": 0.005, "reverse": True, "closed": False},
            ],
        }
        errs_v14 = ir_schema.validate(g_v14_legacy)
        self.assertTrue(any("CROSSCAD_PROFILE_INVALID" in e and "reverse" in e for e in errs_v14), errs_v14)
        rep_v14 = crosscad_adapter.evaluate_l1(g_v14_legacy)
        self.assertFalse(rep_v14["accepted"])
        self.assertIn("CROSSCAD_PROFILE_INVALID", rep_v14["codes"])

        g_v12_conflict = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                _rect_sketch("s1"),
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {
                    "id": "o1",
                    "type": "surface_offset",
                    "surface": "p1",
                    "distance": 0.005,
                    "reversed": True,
                    "reverse": False,
                },
            ],
        }
        errs_conflict = ir_schema.validate(g_v12_conflict)
        self.assertTrue(any("Conflicting surface_offset direction keys" in e for e in errs_conflict), errs_conflict)

    def test_ir_schema_and_l1_continuity_guards_preserve_layer0(self) -> None:
        for ntype, extra_key, extra_val in (
            ("surface_loft", "start_tangency", "g2"),
            ("loft", "end_tangency", "curvature"),
            ("surface_fill", "continuity", "g1"),
        ):
            nodes = [_rect_sketch("s1", offset=0.0), _rect_sketch("s2", offset=0.02)]
            if ntype == "surface_fill":
                nodes.append({"id": "f1", "type": "surface_fill", "boundaries": ["s1"], extra_key: extra_val})
            else:
                nodes.append({"id": "l1", "type": ntype, "profiles": ["s1", "s2"], extra_key: extra_val})
            g = {
                "schema_version": "crosscad-ir/1.4",
                "units": "meters",
                "extrude_direction_basis": "sketch_frame",
                "nodes": nodes,
            }
            errs = ir_schema.validate(g)
            self.assertTrue(any("GAP_EXT_PRECONDITION_FAILED" in e for e in errs), (ntype, errs))
            rep = crosscad_adapter.evaluate_l1(g)
            self.assertFalse(rep["accepted"])
            self.assertIn("GAP_EXT_PRECONDITION_FAILED", rep["codes"])

        # Trivial continuity value 'none' remains accepted in Layer 1; 'g0' does not trigger GAP_EXT_PRECONDITION_FAILED
        g_ok = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                _rect_sketch("s1", offset=0.0),
                _rect_sketch("s2", offset=0.02),
                {"id": "l1", "type": "surface_loft", "profiles": ["s1", "s2"], "start_tangency": "none", "end_tangency": "none"},
            ],
        }
        self.assertEqual(ir_schema.validate(g_ok), [])

        g_g0 = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                _rect_sketch("s1", offset=0.0),
                _rect_sketch("s2", offset=0.02),
                {"id": "l1", "type": "surface_loft", "profiles": ["s1", "s2"], "start_tangency": "g0"},
            ],
        }
        self.assertFalse(any("GAP_EXT_PRECONDITION_FAILED" in e for e in ir_schema.validate(g_g0)))

        # Layer 0 native SW IR keeps allowing normal_to_profile
        g_layer0 = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                _rect_sketch("s1", offset=0.0),
                _rect_sketch("s2", offset=0.02),
                {
                    "id": "l1",
                    "type": "surface_loft",
                    "profiles": ["s1", "s2"],
                    "start_tangency": "normal_to_profile",
                    "end_tangency": "normal_to_profile",
                },
            ],
        }
        self.assertEqual(ir_schema.validate(g_layer0), [])

    def test_export_tighten_thicken_side_offset_reversed_and_continuity(self) -> None:
        raw_thicken = {
            "units": "meters",
            "nodes": [
                _rect_sketch("s1"),
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {"id": "t1", "type": "thicken", "surface": "p1", "thickness": 0.003},
            ],
        }
        res_t = crosscad_export.tighten_ir_to_profile(raw_thicken, profile="1.4")
        self.assertEqual(res_t["gaps"], [])
        t_node = [n for n in res_t["ir"]["nodes"] if n["id"] == "t1"][0]
        self.assertEqual(t_node["side"], "side1")

        raw_bad_side = {
            "units": "meters",
            "nodes": [
                _rect_sketch("s1"),
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {"id": "t1", "type": "thicken", "surface": "p1", "thickness": 0.003, "side": "middle"},
            ],
        }
        res_bad_side = crosscad_export.tighten_ir_to_profile(raw_bad_side, profile="1.4")
        self.assertTrue(any(g["code"] == "CROSSCAD_PROFILE_INVALID" for g in res_bad_side["gaps"]), res_bad_side["gaps"])

        raw_off_mig = {
            "units": "meters",
            "nodes": [
                _rect_sketch("s1"),
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {"id": "o1", "type": "surface_offset", "surface": "p1", "distance": 0.005, "reverse": True},
            ],
        }
        res_off = crosscad_export.tighten_ir_to_profile(raw_off_mig, profile="1.4")
        self.assertEqual(res_off["gaps"], [])
        o_node = [n for n in res_off["ir"]["nodes"] if n["id"] == "o1"][0]
        self.assertNotIn("reverse", o_node)
        self.assertIs(o_node["reversed"], True)
        self.assertIs(o_node["closed"], False)

        raw_off_omitted = {
            "units": "meters",
            "nodes": [
                _rect_sketch("s1"),
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {"id": "o1", "type": "surface_offset", "surface": "p1", "distance": 0.005},
            ],
        }
        res_off2 = crosscad_export.tighten_ir_to_profile(raw_off_omitted, profile="1.4")
        self.assertEqual(res_off2["gaps"], [])
        o_node2 = [n for n in res_off2["ir"]["nodes"] if n["id"] == "o1"][0]
        self.assertIs(o_node2["reversed"], False)

        raw_off_conflict = {
            "units": "meters",
            "nodes": [
                _rect_sketch("s1"),
                {"id": "p1", "type": "surface_planar", "sketch": "s1"},
                {"id": "o1", "type": "surface_offset", "surface": "p1", "distance": 0.005, "reversed": True, "reverse": False},
            ],
        }
        res_off_c = crosscad_export.tighten_ir_to_profile(raw_off_conflict, profile="1.4")
        self.assertTrue(any(g["code"] == "CROSSCAD_PROFILE_INVALID" for g in res_off_c["gaps"]), res_off_c["gaps"])

        raw_loft_g2 = {
            "units": "meters",
            "nodes": [
                _rect_sketch("s1", offset=0.0),
                _rect_sketch("s2", offset=0.02),
                {"id": "l1", "type": "surface_loft", "profiles": ["s1", "s2"], "end_tangency": "g2"},
            ],
        }
        res_l = crosscad_export.tighten_ir_to_profile(raw_loft_g2, profile="1.4")
        self.assertTrue(any(g["code"] == "GAP_EXT_PRECONDITION_FAILED" for g in res_l["gaps"]), res_l["gaps"])

    def test_thin_ir_mapper_explicit_thicken_side_and_offset_reversed(self) -> None:
        t_node = thin_ir_mapper._thicken_node(
            {"name": "Thicken1"},
            {"thickness": 0.002, "parent_features": ["Surf1"]},
            {"Surf1": "n1"},
        )
        self.assertEqual(t_node["side"], "side1")

        o_node = thin_ir_mapper._surface_offset_node(
            {"name": "Offset1"},
            {"distance": 0.005, "parent_surface": "Surf1"},
            {"Surf1": "n1"},
        )
        self.assertIs(o_node["reversed"], False)

        o_node_rev = thin_ir_mapper._surface_offset_node(
            {"name": "Offset2"},
            {"distance": 0.005, "parent_surface": "Surf1", "flip": True},
            {"Surf1": "n1"},
        )
        self.assertIs(o_node_rev["reversed"], True)


class TestV0354OpenSheetP1Metrics(unittest.TestCase):
    def test_csharp_open_sheet_and_strict_knit_contracts(self) -> None:
        analyze_cs = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        for token in (
            "ComputeOpenSheetMetrics",
            "ComputeSingleSheetBodyMetrics",
            "output_kind=open_sheet",
            "area_centroid=",
            "free_edge_count=",
            "boundary_loops=",
            "connected_components=",
            "normal_dir=",
            "normal_stations=",
        ):
            self.assertIn(token, analyze_cs)

        surface_cs = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("hasExplicitTightKnitTol", surface_cs)
        self.assertIn("KNIT_TOLERANCE_EXCEEDED", surface_cs)
        self.assertIn("knit pre-check rejected", surface_cs)

    def test_evaluate_open_sheet_metrics_semantics(self) -> None:
        scripts_dir = str(REPO_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import evaluate_crosscad_rebuild as ev  # noqa: E402

        baseline = {
            "output_kind": "open_sheet",
            "surface_area_m2": 0.0008,
            "tight_bbox_m": {"min": [-0.02, -0.01, 0.005], "max": [0.02, 0.01, 0.005]},
            "area_centroid_m": [0.0, 0.0, 0.005],
            "boundary_loops": 1,
            "connected_components": 1,
            "normal_dir": [0.0, 0.0, 1.0],
        }
        geom_ok = {
            "bodies": 0,
            "surface_bodies": 1,
            "surface_area": 0.0008,
            "bbox_min_x": -0.02,
            "bbox_min_y": -0.01,
            "bbox_min_z": 0.005,
            "bbox_max_x": 0.02,
            "bbox_max_y": 0.01,
            "bbox_max_z": 0.005,
            "area_centroid": [0.0, 0.0, 0.005],
            "boundary_loops": 1,
            "connected_components": 1,
            "normal_dir": [0.0, 0.0, 1.0],
        }
        res_ok = ev.evaluate_model_metrics(baseline, {}, geom_ok)
        self.assertEqual(res_ok["output_kind"], "open_sheet")
        self.assertEqual(res_ok["tier"], "core_strict")
        self.assertEqual(res_ok["open_sheet_metrics"]["solid_count"], 0)
        self.assertIs(res_ok["open_sheet_metrics"]["normal_reversed"], False)

        # Fake solid -> fail
        geom_solid = dict(geom_ok, bodies=1)
        self.assertEqual(ev.evaluate_open_sheet_metrics(baseline, geom_solid)["tier"], "fail")

        # Reversed normal -> fail + normal_reversed=True
        geom_rev = dict(geom_ok, normal_dir=[0.0, 0.0, -1.0])
        res_rev = ev.evaluate_open_sheet_metrics(baseline, geom_rev)
        self.assertEqual(res_rev["tier"], "fail")
        self.assertIs(res_rev["open_sheet_metrics"]["normal_reversed"], True)

        # Missing area_centroid -> unknown (never core_strict)
        geom_no_cg = dict(geom_ok)
        geom_no_cg.pop("area_centroid")
        self.assertEqual(ev.evaluate_open_sheet_metrics(baseline, geom_no_cg)["tier"], "unknown")

        # Loop mismatch -> fail
        geom_bad_loops = dict(geom_ok, boundary_loops=2)
        self.assertEqual(ev.evaluate_open_sheet_metrics(baseline, geom_bad_loops)["tier"], "fail")

    def test_crosscad_evidence_open_sheet_payload_and_kv_parsing(self) -> None:
        import tempfile
        scripts_dir = str(REPO_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import crosscad_evidence as ce  # noqa: E402

        class _MockSrv:
            @staticmethod
            def _analysis_items(resp: dict) -> list[str]:
                return resp["items"]

        parsed = ce._parse_kv_items(
            {"items": ["bodies=0", "surface_area=0.0008", "area_centroid=[0.0,0.0,0.005]", "normal_dir=[0,0,1]"]},
            _MockSrv,
        )
        self.assertEqual(parsed["area_centroid"], [0.0, 0.0, 0.005])
        self.assertEqual(parsed["normal_dir"], [0, 0, 1])

        actual = ce._actual_baseline_from_sw(
            {},
            {
                "bodies": 0,
                "surface_bodies": 1,
                "surface_area": 0.0008,
                "bbox_min_x": -0.02, "bbox_min_y": -0.01, "bbox_min_z": 0.0,
                "bbox_max_x": 0.02, "bbox_max_y": 0.01, "bbox_max_z": 0.0,
                "area_centroid": [0.0, 0.0, 0.0],
                "boundary_loops": 1,
                "connected_components": 1,
                "normal_dir": [0.0, 0.0, 1.0],
            },
            include_inertia=False,
            output_kind="open_sheet",
        )
        self.assertEqual(actual["output_kind"], "open_sheet")
        self.assertEqual(actual["solid_count"], 0)
        self.assertEqual(actual["area_centroid_m"], [0.0, 0.0, 0.0])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fx = root / "fixture.ir.json"
            fx.write_text('{"units":"meters","nodes":[]}\n', encoding="utf-8")
            payload = ce.build_evidence_payload(
                repo_root=root,
                fixture_rel="fixture.ir.json",
                source_cad="hand_authored",
                target_cad_version="SolidWorks 32.4.0",
                server_version="0.35.3",
                crosscad_ir_version="1.4.1",
                verify_mode="final_reload",
                cmp_result={
                    "verdict": "PASS_CORE_STRICT",
                    "metrics": {
                        "volume_rel": None,
                        "surface_area_rel": 0.0,
                        "bbox_abs_m": 0.0,
                        "cg_dist_m": 0.0,
                        "principal_inertia_rel": None,
                        "principal_axis_deg": None,
                    },
                },
                warnings=[],
                gaps=[],
                operator="test",
                output_kind="open_sheet",
                open_sheet_metrics={"solid_count": 0, "boundary_loops": 1, "connected_components": 1, "max_normal_deg": 0.0, "normal_reversed": False},
            )
            self.assertEqual(payload["output_kind"], "open_sheet")
            self.assertEqual(payload["open_sheet_metrics"]["boundary_loops"], 1)


if __name__ == "__main__":
    unittest.main()
