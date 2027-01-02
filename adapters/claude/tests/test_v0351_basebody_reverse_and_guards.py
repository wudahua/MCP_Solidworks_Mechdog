"""Offline regression tests for v0.34.1 BaseBody reverse-engineering & guard fixes."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PLANNER_DIR = os.path.join(_REPO_ROOT, "cad-planner")
for _p in (_ADAPTER_DIR, _PLANNER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import brep_25d  # noqa: E402
import response_mapper  # noqa: E402
import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from capability.registry import build_capability_registry  # noqa: E402


class TestHybridBaseBodyEnrichment(unittest.TestCase):
    def test_build_auto_ir_enriches_hybrid_basebody_failure(self):
        features = {
            "features": [
                {"name": "前视基准面", "type": "RefPlane"},
                {"name": "输入3", "type": "BaseBody"},
                {
                    "name": "凸台-拉伸1",
                    "type": "ICE",
                    "extrude": {"operation": "boss", "end": "blind", "depth": 0.002},
                },
                {
                    "name": "圆角2",
                    "type": "Fillet",
                    "fillet": {
                        "radius": 0.0005,
                        "edges_unavailable": True,
                        "edges_unavailable_reason": "rollback_budget_skipped",
                    },
                },
            ]
        }
        res = thin_ir_mapper.build_auto_ir(features, lambda _n: {}, lambda _g: [])
        self.assertIsNotNone(res)
        self.assertIsNone(res["graph"])
        self.assertEqual(res["verification"]["status"], "failed")
        detail = res["verification"]["detail"]
        self.assertEqual(detail["imported_features"], [{"name": "输入3", "type": "BaseBody", "tree_index": 1}])
        skel = detail["partial_skeleton"]
        self.assertEqual(skel["mapped_count"], 2)
        self.assertEqual(skel["gap_count"], 1)
        self.assertEqual(skel["gaps"][0]["reason"], "IMPORTED_NON_PARAMETRIC")
        self.assertEqual(detail["missing_anchor_features"], [
            {"name": "圆角2", "type": "Fillet", "reason": "rollback_budget_skipped"}
        ])
        steps_text = " ".join(detail["recommended_next_steps"])
        self.assertIn('to_feature="输入3"', steps_text)
        self.assertIn('dry_run=True', steps_text)
        self.assertIn("rollback_budget_s=60", steps_text)


class TestBrep25DDiagnostics(unittest.TestCase):
    def test_unsupported_breakdown_draft_and_diagnosis_hint(self):
        # Simple solid with 2 axial caps + 1 drafted planar face (~1 deg) + 1 bspline face with spline edge
        faces = [
            {
                "i": 0,
                "planar": True,
                "kind": "plane",
                "area": 0.01,
                "normal": [0.0, 0.0, 1.0],
                "point": [0.0, 0.0, 0.01],
                "loops": [
                    {
                        "is_outer": True,
                        "edges": [
                            {"kind": "line", "start": [0, 0, 0.01], "end": [0.1, 0, 0.01]},
                            {"kind": "line", "start": [0.1, 0, 0.01], "end": [0.1, 0.1, 0.01]},
                            {"kind": "line", "start": [0.1, 0.1, 0.01], "end": [0, 0.1, 0.01]},
                            {"kind": "line", "start": [0, 0.1, 0.01], "end": [0, 0, 0.01]},
                        ],
                    },
                    {
                        "is_outer": False,
                        "edges": [
                            {"kind": "spline", "start": [0.01, 0.01, 0.01], "end": [0.02, 0.02, 0.01]},
                        ],
                    },
                ],
            },
            {
                "i": 1,
                "planar": True,
                "kind": "plane",
                "area": 0.01,
                "normal": [0.0, 0.0, -1.0],
                "point": [0.0, 0.0, 0.0],
                "loops": [
                    {
                        "is_outer": True,
                        "edges": [
                            {"kind": "line", "start": [0, 0, 0.0], "end": [0.1, 0, 0.0]},
                            {"kind": "line", "start": [0.1, 0, 0.0], "end": [0.1, 0.1, 0.0]},
                            {"kind": "line", "start": [0.1, 0.1, 0.0], "end": [0, 0.1, 0.0]},
                            {"kind": "line", "start": [0, 0.1, 0.0], "end": [0, 0, 0.0]},
                        ],
                    }
                ],
            },
            {
                "i": 2,
                "planar": True,
                "kind": "plane",
                "area": 0.001,
                "normal": [0.0, 0.999848, 0.017452],
                "point": [0.05, 0.1, 0.005],
                "loops": [],
            },
            {
                "i": 3,
                "planar": False,
                "kind": "bspline",
                "area": 0.0005,
                "point": [0.05, 0.05, 0.005],
                "loops": [],
            },
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="draft_test")
        self.assertEqual(res["unsupported_edge_count"], 1)
        self.assertEqual(res["unsupported_edge_breakdown"], {"spline": 1})
        self.assertEqual(res["drafted_planar_face_count"], 1)
        self.assertEqual(res["face_kind_counts"], {"plane": 3, "bspline": 1})
        self.assertIsNotNone(res["diagnosis_hint"])
        self.assertIn("drafted planar face", res["diagnosis_hint"])
        self.assertIn("spline=1", res["diagnosis_hint"])


class TestServerParamForwardingAndSurface(unittest.TestCase):
    def test_delete_and_edit_dry_run_forwarding_and_backward_compat(self):
        captured = []

        def fake_call(tool, params):
            captured.append((tool, params))
            return "COMPLETED | ok"

        with mock.patch.object(server, "_call", side_effect=fake_call):
            server.delete_feature("输入3", dry_run=True)
            server.delete_feature("Fillet3", delete_absorbed=True, delete_children=False)
            server.edit_feature("输入3", action="suppress", dry_run=True)
            server.edit_feature("输入3", action="delete", dry_run=False)

        self.assertEqual(captured[0], ("delete_feature", {
            "feature_name": "输入3", "delete_absorbed": True, "delete_children": False, "dry_run": True
        }))
        # Backward compat: dry_run omitted when False
        self.assertEqual(captured[1], ("delete_feature", {
            "feature_name": "Fillet3", "delete_absorbed": True, "delete_children": False
        }))
        self.assertEqual(captured[2], ("edit_feature", {
            "feature_name": "输入3", "action": "suppress", "new_name": "", "dry_run": True
        }))
        self.assertEqual(captured[3], ("edit_feature", {
            "feature_name": "输入3", "action": "delete", "new_name": "",
            "delete_absorbed": False, "delete_children": False,
        }))

    def test_recognize_features_rollback_to_feature_forwarding(self):
        captured = []

        def fake_call_raw(tool, params):
            captured.append((tool, params))
            return {"status": "COMPLETED", "stateVersion": 2, "cadState": {"features": ['{"status_hint":"COMPLETE"}']}}

        with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw):
            server.recognize_features(rollback_to_feature="输入3")
            server.recognize_features()

        self.assertEqual(captured[0][1]["rollback_to_feature"], "输入3")
        self.assertNotIn("rollback_to_feature", captured[1][1])

    def test_analyze_model_decompose_25d_forwards_to_feature(self):
        captured = []

        def fake_call_raw(tool, params):
            captured.append((tool, params))
            return {
                "status": "COMPLETED",
                "stateVersion": 1,
                "cadState": {"activeDocument": "test.SLDPRT", "features": [json.dumps({"faces": [], "has_more": False})]},
            }

        with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw):
            out = json.loads(server.analyze_model("decompose_25d", to_feature="输入3"))

        self.assertEqual(captured[0][1]["analysis_type"], "loops")
        self.assertEqual(captured[0][1]["to_feature"], "输入3")
        self.assertEqual(out["rolled_back_to"], "输入3")

    def test_response_mapper_surfaces_verified_false(self):
        out = response_mapper.map_response({
            "status": "COMPLETED",
            "verified": False,
            "stateVersion": 5,
            "cadState": {"activeDocument": "x.SLDPRT", "features": ["deleted=输入3", "DAMAGE_WARNING=split"]},
            "result_geometry": {"downstream_damage_detected": True},
        })
        self.assertIn("verified=false", out)
        self.assertIn("DAMAGE_WARNING=split", out)

    def test_capability_registry_and_server_info(self):
        reg = build_capability_registry(_REPO_ROOT)
        names = {c["capability"] for c in reg["capabilities"]}
        self.assertIn("imported_basebody_reverse", names)
        with mock.patch.object(server, "get_health", return_value={
            "status": "UP", "comAttached": True, "modal_dialog_blocking": True,
            "modal_dialogs": [{"title": "Warning", "text": "CAM"}],
        }):
            info = json.loads(server.server_info())
        self.assertEqual(info["role"], "cad_modeling_and_reverse_engineering")
        self.assertIn("Solidworks_AssetMate_MechDog", info["companion_servers"])
        self.assertTrue(info["modal_dialog_blocking"])
        self.assertEqual(len(info["modal_dialogs"]), 1)

    def test_csharp_source_guards_present(self):
        fw_path = os.path.join(_REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.FeatureWorks.cs")
        ft_path = os.path.join(_REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs")
        an_path = os.path.join(_REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs")
        sw_path = os.path.join(_REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.cs")

        with open(fw_path, encoding="utf-8") as fh:
            fw = fh.read()
        with open(ft_path, encoding="utf-8") as fh:
            ft = fh.read()
        with open(an_path, encoding="utf-8") as fh:
            an = fh.read()
        with open(sw_path, encoding="utf-8") as fh:
            sw = fh.read()

        self.assertIn("wizard_holes_degraded", fw)
        self.assertIn("HYBRID_TREE_DOWNSTREAM_NATIVE_FEATURES", fw)
        self.assertIn("rollback_to_feature", fw)
        self.assertIn("AnalyzeFeatureDependencies", ft)
        self.assertIn("BuildDeleteImpactAudit", ft)
        self.assertIn("downstream_damage_detected", ft)
        self.assertIn("rollback_budget_s", an)
        self.assertIn("missing_anchor_features", an)
        self.assertIn('root["rollback_skipped"] = true;', an)
        self.assertIn("if (isCut) rev = !rev;", an)
        self.assertIn("InspectModalDialogs", sw)

    def test_modify_dimension_fail_closed_and_crosscad_v131_lock(self):
        ft_path = os.path.join(_REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs")
        req_path = os.path.join(_REPO_ROOT, "requirements.txt")
        with open(ft_path, encoding="utf-8") as fh:
            ft = fh.read()
        with open(req_path, encoding="utf-8") as fh:
            req = fh.read()

        self.assertIn("SetSystemValue3", ft)
        self.assertIn("DIMENSION_VALUE_REJECTED", ft)
        self.assertIn("DIMENSION_REBUILD_FAILED", ft)
        self.assertIn("DIMENSION_DRIVEN", ft)
        self.assertIn("INVALID_DIMENSION_VALUE", ft)
        self.assertIn("CollectErrorFeatures", ft)
        self.assertIn("CrossCAD-IR.git@0cb6515bfc054290b5e79dcd9318bb594b6570cf", req)

    def test_sheet_metal_cut_basis_and_body_lineage_fallback(self):
        ft_path = os.path.join(_REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs")
        sf_path = os.path.join(_REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Surface.cs")
        with open(ft_path, encoding="utf-8") as fh:
            ft = fh.read()
        with open(sf_path, encoding="utf-8") as fh:
            sf = fh.read()
        self.assertIn("bool dir = (isSheetMetal && allowDirectionRecovery) ? reverse : !reverse;", ft)
        self.assertIn("b.GetFeatures() as object[]", sf)
        self.assertIn("if (matchCount == 1 && matched != null)", sf)

    def test_benchmark_and_calibration_scripts_no_hardcoded_paths_and_safe_close(self):
        import importlib.util
        import tempfile

        bench_path = os.path.join(_REPO_ROOT, "scripts", "step_industrial_benchmark.py")
        cal_path = os.path.join(_REPO_ROOT, "scripts", "calibrate_p2b_profile13_sw.py")
        with open(bench_path, encoding="utf-8") as fh:
            bench_src = fh.read()
        with open(cal_path, encoding="utf-8") as fh:
            cal_src = fh.read()

        self.assertNotIn(r"D:\MCP_Solidworks_Mechdog", bench_src)
        self.assertNotIn(r"D:\\MCP_Solidworks_Mechdog", bench_src)
        self.assertNotIn("v0.33.0-sw2024", bench_src)
        self.assertNotIn(r"D:\MCP_Solidworks_Mechdog", cal_src)
        self.assertNotIn(r"C:\Users\wudah", cal_src)

        spec = importlib.util.spec_from_file_location("step_industrial_benchmark_under_test", bench_path)
        bench = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench)

        closed: list[dict] = []
        docs_payload = [
            {"title": "user_unsaved.SLDPRT", "name": "user_unsaved.SLDPRT", "path": "", "dirty": True},
            {"title": "bench_temp.SLDPRT", "name": "bench_temp.SLDPRT", "path": r"C:\tmp\bench_temp.SLDPRT", "dirty": False},
        ]

        def fake_call_raw(tool, params):
            if tool == "list_documents":
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"documents": docs_payload})]}}
            if tool == "close_document":
                closed.append(dict(params))
                return {"status": "COMPLETED"}
            raise AssertionError(f"Unexpected tool: {tool}")

        with mock.patch.object(bench.server, "_call_raw", side_effect=fake_call_raw):
            bench._PRESERVE_OPEN_DOCS = True
            bench._PREEXISTING_DOC_KEYS.clear()
            bench._PREEXISTING_DOC_KEYS.update(bench._doc_keys(docs_payload[0]))
            bench._close_all_docs()

        self.assertEqual(closed, [{"document": "bench_temp.SLDPRT", "save": False}])

        with tempfile.TemporaryDirectory() as td:
            stp = os.path.join(td, "ok.STEP")
            with open(stp, "w", encoding="utf-8") as fh:
                fh.write("ISO-10303-21;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n")
            from pathlib import Path
            self.assertTrue(bench._wait_step_file_ready(Path(stp), timeout_s=2.0, stable_interval_s=0.02))

    def test_delete_impact_audit_covers_body_loss_mass_loss_and_removed_children(self):
        ft_path = os.path.join(
            _REPO_ROOT,
            "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Features.cs",
        )
        with open(ft_path, encoding="utf-8") as fh:
            ft = fh.read()
        for token in (
            "PresentFeatures",
            "body_loss_detected",
            "mass_lost",
            "downstream_features_removed",
            "downstream_features_suppressed",
            "unintended_children_removed",
            "unintended_children_suppressed",
            "solid body loss",
            "mass properties lost",
            'BuildDeleteImpactAudit(beforeSnap, afterSnap, depReport, deleteChildren, "delete")',
            "BuildDeleteImpactAudit(beforeSnap, afterSnap, depReport, delChildren, action)",
        ):
            self.assertIn(token, ft)


if __name__ == "__main__":
    unittest.main()
