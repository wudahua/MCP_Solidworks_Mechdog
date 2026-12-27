"""v0.27.2 regression tests: SW2026 feedback fixes (8.3 paths, compliance & surface_only
gates, assembly rotation_order & mate truncation, split_line FlatPattern, edge_flange_finish
DispatchWrapper, base_flange width, feature_map paging, ref.plane normal mismatch, httpx quiet)."""
from __future__ import annotations

import json
import logging
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "adapters" / "claude") not in sys.path:
    sys.path.insert(0, str(REPO / "adapters" / "claude"))
if str(REPO / "cad-planner") not in sys.path:
    sys.path.insert(0, str(REPO / "cad-planner"))

from adapters.claude import server, thin_ir_mapper
from compiler.solidworks.pycompiler import compiler, lowering
from step_reverse import pipeline


class TestV0272SW2026FeedbackFixes(unittest.TestCase):
    def test_httpx_httpcore_loggers_quieted(self):
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").level, logging.WARNING)

    def test_norm_long_path_handles_nonexistent_leaf(self):
        with tempfile.TemporaryDirectory() as td:
            nonexist = os.path.join(td, "sub_new", "out.SLDPRT")
            res = server._norm_long_path(nonexist)
            self.assertEqual(os.path.basename(res), "out.SLDPRT")
            self.assertTrue(os.path.isabs(res))
            self.assertEqual(server._norm_long_path(""), "")
            res_p = pipeline._norm_long_path(nonexist)
            self.assertEqual(os.path.basename(res_p), "out.SLDPRT")

    def test_step_to_sldprt_uses_get_health_not_undefined_client(self):
        src = pathlib.Path(server.__file__).read_text(encoding="utf-8")
        self.assertNotIn("_client.health()", src)
        self.assertIn("h_info = get_health()", src)

    def test_server_py_has_no_undefined_global_names(self):
        import ast
        import builtins

        src = pathlib.Path(server.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src, filename="server.py")

        def target_names(t):
            if isinstance(t, ast.Name):
                return {t.id}
            if isinstance(t, (ast.Tuple, ast.List)):
                out = set()
                for e in t.elts:
                    out |= target_names(e)
                return out
            if isinstance(t, ast.Starred):
                return target_names(t.value)
            return set()

        def pattern_names(p):
            out = set()
            for ch in ast.walk(p):
                if isinstance(ch, ast.MatchAs) and ch.name:
                    out.add(ch.name)
                elif isinstance(ch, ast.MatchStar) and ch.name:
                    out.add(ch.name)
                elif isinstance(ch, ast.MatchMapping) and ch.rest:
                    out.add(ch.rest)
            return out

        def collect_defs(nodes):
            found = set()
            for n in nodes:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    found.add(n.name)
                elif isinstance(n, (ast.Import, ast.ImportFrom)):
                    for alias in n.names:
                        if alias.name != "*":
                            found.add(alias.asname or alias.name.split(".")[0])
                elif isinstance(n, (ast.Assign,)):
                    for t in n.targets:
                        found |= target_names(t)
                elif isinstance(n, (ast.AnnAssign, ast.AugAssign)):
                    found |= target_names(n.target)
                elif isinstance(n, (ast.For, ast.AsyncFor)):
                    found |= target_names(n.target)
                    found |= collect_defs(n.body) | collect_defs(n.orelse)
                elif isinstance(n, (ast.With, ast.AsyncWith)):
                    for item in n.items:
                        if item.optional_vars:
                            found |= target_names(item.optional_vars)
                    found |= collect_defs(n.body)
                elif isinstance(n, ast.If):
                    found |= collect_defs(n.body) | collect_defs(n.orelse)
                elif isinstance(n, ast.Try):
                    found |= collect_defs(n.body) | collect_defs(n.orelse) | collect_defs(n.finalbody)
                    for h in n.handlers:
                        if h.name:
                            found.add(h.name)
                        found |= collect_defs(h.body)
                elif isinstance(n, ast.While):
                    found |= collect_defs(n.body) | collect_defs(n.orelse)
                elif isinstance(n, ast.Match):
                    for case in n.cases:
                        found |= pattern_names(case.pattern) | collect_defs(case.body)
            return found

        def collect_all_local_defs(func_node):
            local = set()
            args = func_node.args
            for a in args.posonlyargs + args.args + args.kwonlyargs:
                local.add(a.arg)
            if args.vararg:
                local.add(args.vararg.arg)
            if args.kwarg:
                local.add(args.kwarg.arg)

            def walk_body(node):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not func_node:
                    local.add(node.name)
                    return
                if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    return
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        if alias.name != "*":
                            local.add(alias.asname or alias.name.split(".")[0])
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    local.add(node.id)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    local.add(node.name)
                elif isinstance(node, ast.NamedExpr):
                    local.update(target_names(node.target))
                for ch in ast.iter_child_nodes(node):
                    walk_body(ch)

            for stmt in func_node.body:
                walk_body(stmt)
            return local

        builtin_names = set(dir(builtins)) | {
            "__file__", "__name__", "__doc__", "__package__", "__spec__",
            "__builtins__", "__cached__", "__annotations__",
        }
        mod_defs = collect_defs(tree.body)
        missing = []

        def visit(node, scopes):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.decorator_list:
                    visit(d, scopes)
                for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                    visit(d, scopes)
                for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                    if a.annotation:
                        visit(a.annotation, scopes)
                if node.args.vararg and node.args.vararg.annotation:
                    visit(node.args.vararg.annotation, scopes)
                if node.args.kwarg and node.args.kwarg.annotation:
                    visit(node.args.kwarg.annotation, scopes)
                if node.returns:
                    visit(node.returns, scopes)
                local = collect_all_local_defs(node)
                for s in node.body:
                    visit(s, scopes + [local])
            elif isinstance(node, ast.ClassDef):
                for b in node.bases:
                    visit(b, scopes)
                for kw in node.keywords:
                    visit(kw.value, scopes)
                for d in node.decorator_list:
                    visit(d, scopes)
                cdefs = collect_defs(node.body)
                for s in node.body:
                    visit(s, scopes + [cdefs])
            elif isinstance(node, ast.Lambda):
                for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                    visit(d, scopes)
                largs = {a.arg for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs}
                if node.args.vararg:
                    largs.add(node.args.vararg.arg)
                if node.args.kwarg:
                    largs.add(node.args.kwarg.arg)
                visit(node.body, scopes + [largs])
            elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                cur = list(scopes)
                for gen in node.generators:
                    visit(gen.iter, cur)
                    cur.append(target_names(gen.target))
                    for cond in gen.ifs:
                        visit(cond, cur)
                if isinstance(node, ast.DictComp):
                    visit(node.key, cur)
                    visit(node.value, cur)
                else:
                    visit(node.elt, cur)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id not in builtin_names and not any(node.id in s for s in scopes):
                    missing.append((node.lineno, node.id))
            else:
                for ch in ast.iter_child_nodes(node):
                    visit(ch, scopes)

        for stmt in tree.body:
            visit(stmt, [mod_defs])
        self.assertEqual(missing, [], f"Undefined global names in server.py: {missing}")

    def test_compare_parts_feature_level_strict_catches_sw2026_dumb_step(self):
        state = {"active": None}

        def fake_raw(tool, params):
            if tool == "activate_document":
                state["active"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [
                            "volume=2.4e-05", "surface_area=0.0052", "cx=0", "cy=0", "cz=0",
                            "Ixx=1e-5", "Iyy=1e-5", "Izz=1e-5", "Ixy=0", "Ixz=0", "Iyz=0",
                        ]
                    },
                }
            if tool == "analyze_model" and params.get("analysis_type") == "features":
                feats = [
                    {"name": "注释区域1", "type": "AnnotationViewFeat"},
                    {"name": "前视基准面", "type": "RefPlane"},
                    {"name": "原点", "type": "OriginProfileFeature"},
                    {"name": "Configuration Table", "type": "NativeConfigurationTableFeature"},
                    {"name": "part.STEP<1>", "type": "MBimport"},
                ]
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"features": feats})]}}
            raise AssertionError(f"unexpected {tool}")

        with mock.patch.object(server, "_call_raw", side_effect=fake_raw):
            res = server.compare_parts("Orig", "StepDumb", verification_policy="feature_level_strict")
        self.assertIn("verified_criteria=COMPLIANCE_FAIL(base_body_only)", res)
        self.assertIn("parametric=0 has_base_body=true base_body_only=true", res)
        self.assertIn("compliance_warning=contains_base_body", res)

    def test_compare_parts_feature_level_strict_label_on_real_parametric(self):
        state = {"active": None}

        def fake_raw(tool, params):
            if tool == "activate_document":
                state["active"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [
                            "volume=2.4e-05", "surface_area=0.0052", "cx=0", "cy=0", "cz=0",
                            "Ixx=1e-5", "Iyy=1e-5", "Izz=1e-5", "Ixy=0", "Ixz=0", "Iyz=0",
                        ]
                    },
                }
            if tool == "analyze_model" and params.get("analysis_type") == "features":
                feats = [
                    {"name": "Extrude1", "type": "Extrusion"},
                    {"name": "Cut1", "type": "ICE", "suppressed": True},
                    {"name": "AnnotationView1", "type": "AnnotationViewFeat"},
                ]
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"features": feats})]}}
            raise AssertionError(f"unexpected {tool}")

        with mock.patch.object(server, "_call_raw", side_effect=fake_raw):
            res = server.compare_parts("Orig", "Param", verification_policy="feature_level_strict")
        self.assertIn("verified_criteria=PASS_FEATURE_LEVEL_STRICT", res)
        self.assertIn("parametric=1 has_base_body=false base_body_only=false", res)

    def test_compare_parts_surface_only_strict_extended_no_fail_surface_only(self):
        state = {"active": None}

        def fake_raw(tool, params):
            if tool == "activate_document":
                state["active"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [
                            "bodies=0", "surface_bodies=1", "faces=2", "edges=7", "vertices=6",
                            "surface_area=0.004", "bbox_dx=0.05", "bbox_dy=0.05", "bbox_dz=0.01",
                        ]
                    },
                }
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {"status": "FAILED", "error": {"code": "NO_SOLID_BODY", "message": "no solid bodies"}}
            raise AssertionError(f"unexpected {tool}")

        with mock.patch.object(server, "_call_raw", side_effect=fake_raw):
            res = server.compare_parts("SurfA", "SurfB", verification_policy="strict_extended")
        self.assertIn("verified_criteria=PASS_SURFACE_ONLY", res)
        self.assertNotIn("FAIL_SURFACE_ONLY", res)
        self.assertIn("six_criteria: NOT_APPLICABLE(surface_only)", res)

    def test_recognize_features_no_features_created_not_bare_completed(self):
        payload = json.dumps({"engine": "featureworks", "status_hint": "NO_FEATURES_CREATED", "recognized_count": 0})
        fake_resp = {"status": "COMPLETED", "stateVersion": 2, "cadState": {"activeDocument": "Part1", "features": [payload]}}
        with mock.patch.object(server, "_call_raw", return_value=fake_resp):
            out = server.recognize_features()
        self.assertTrue(out.startswith("NO_FEATURES_CREATED | "), f"unexpected prefix: {out[:60]}")

    def test_assembly_save_analysis_rotation_order_and_mate_truncation(self):
        with tempfile.TemporaryDirectory() as td:
            asm_path = os.path.join(td, "test.SLDASM")
            with open(asm_path, "wb") as fh:
                fh.write(b"dummy")

            def fake_raw(tool, params):
                if tool == "analyze_assembly" and params.get("analysis_type") == "components":
                    obj = {"components": [{"name": "P-1", "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}]}
                    return {"status": "COMPLETED", "cadState": {"features": [json.dumps(obj)]}}
                if tool == "analyze_assembly" and params.get("analysis_type") == "mates":
                    obj = {"total_mate_count": 29, "returned_count": 25, "has_more": False, "mates": [{"name": f"M{i}"} for i in range(25)]}
                    return {"status": "COMPLETED", "cadState": {"features": [json.dumps(obj)]}}
                if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                    return {"status": "COMPLETED", "cadState": {"features": ["volume=1.0", "surface_area=6.0", "cx=0", "cy=0", "cz=0", "mass_prop_accuracy_level=2"]}}
                raise AssertionError(f"unexpected {tool} {params}")

            with mock.patch.object(server, "_call_raw", side_effect=fake_raw):
                server._save_assembly_analysis(asm_path, "abc123", recursive=False)

            art_path = os.path.join(td, ".solidpilot", "test.SLDASM.analysis.json")
            art = json.loads(pathlib.Path(art_path).read_text(encoding="utf-8"))
            self.assertEqual(art["recipe"]["components"]["transform_rotation_order"], "row_major")
            self.assertEqual(art["recipe"]["components"]["components"][0]["rotation_order"], "row_major")
            self.assertEqual(art["recipe"]["mates"]["returned_count"], 25)
            self.assertEqual(art["recipe"]["mates"]["total_mate_count"], 29)
            self.assertTrue(art["recipe"]["mates"].get("truncated"))
            self.assertTrue(any("MATE_LIST_TRUNCATED" in n for n in art["notes"]))
            self.assertEqual(art["recipe"]["mass_properties"]["mass_prop_accuracy_level"], 2)

    def test_pipeline_geometry_fail_never_reports_l4(self):
        fake_server = mock.MagicMock()
        fake_server.submit_feature_graph.return_value = "COMPLETED | IR built 2/2 nodes"
        fake_server.compare_parts.return_value = "COMPLETED | verified_criteria=FAIL | dV=1780.8665%"
        fake_server._call_raw.return_value = {"status": "COMPLETED", "cadState": {"activeDocument": "Part1"}}
        with tempfile.NamedTemporaryFile(suffix=".step", delete=False) as tf:
            tmp_step = tf.name
        with tempfile.NamedTemporaryFile(suffix=".SLDPRT", delete=False) as rf:
            tmp_ref = rf.name
        try:
            with mock.patch.object(pipeline, "analyze_step_with_quiddity", return_value={"face_count": 10, "face_accounting": {"accounted_count": 10}}), \
                 mock.patch.object(pipeline, "fuse_brep_and_quiddity", return_value={"route": "quiddity_prismatic", "ir_draft": {"nodes": [{"id": "n1"}]}, "node_count": 1, "warnings": []}), \
                 mock.patch.object(pipeline, "audit_native_tree", return_value={"native_feature_count": 2, "imported_body_count": 0, "first_editable_dim": "D1"}), \
                 mock.patch.object(pipeline, "verify_gate_e_editability", return_value={"status": "PASS"}):
                rep = pipeline.run_step_to_sldprt(fake_server, tmp_step, reference_sldprt=tmp_ref, sketch_mode="frozen")
            self.assertEqual(rep["achieved_level"], "FAIL_GEOMETRY")
            self.assertFalse(rep["face_accounting"].get("geometry_verified", True))
        finally:
            os.remove(tmp_step)
            os.remove(tmp_ref)

    def test_thin_ir_mapper_ignores_config_comments_and_design_table(self):
        self.assertIn("ConfigCommentsFolder", thin_ir_mapper._IGNORED_TYPES)
        self.assertIn("DesignTableFeature", thin_ir_mapper._IGNORED_TYPES)

    def test_axis_aligned_ref_plane_uses_datum_offset_and_normal_mismatch_fails(self):
        sk_yz = {
            "id": "sk_yz",
            "type": "sketch",
            "ref": {"plane": {"origin": [-0.5, 0.0, 0.0], "xdir": [0.0, 1.0, 0.0], "ydir": [0.0, 0.0, 1.0]}},
            "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
        }
        ops = lowering.lower_sketch(sk_yz)
        self.assertEqual(ops[0].tool, "add_reference_geometry")
        self.assertEqual(ops[0].params.get("ref_plane_name"), "Right Plane")
        self.assertAlmostEqual(ops[0].params.get("offset"), -0.5)

        declared = {"origin": [-0.5, 0.0, 0.0], "xdir": [0.0, 1.0, 0.0], "ydir": [0.0, 0.0, 1.0]}
        measured = {"origin": [0.5, 0.0, 0.0], "xdir": [0.0, 1.0, 0.0], "ydir": [0.0, 0.0, 1.0]}
        with self.assertRaises(compiler.FeatureError) as ctx:
            compiler._sketch_frame_transform(declared, measured)
        self.assertEqual(ctx.exception.code, "FRAME_PLANE_MISMATCH")

    def test_csharp_v0272_source_contracts(self):
        service_cs = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.cs").read_text(encoding="utf-8")
        surface_cs = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Surface.cs").read_text(encoding="utf-8")
        sheet_cs = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.SheetMetal.cs").read_text(encoding="utf-8")
        analyze_cs = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")

        self.assertIn("mcp_version", service_cs)
        self.assertIn("exe_sha256", service_cs)
        self.assertIn("close_all_unsaved", service_cs)
        self.assertIn("closed_all_count=", service_cs)
        self.assertIn("NormalizeLongPath(filePath.Replace('/', '\\\\'))", service_cs)
        self.assertIn("SaveAs3(targetPath,", service_cs)

        self.assertIn("GetLastAddedFeature", surface_cs)
        self.assertIn("GetLastFeatureAdded()", surface_cs)

        self.assertIn("efEdgeWrap = new DispatchWrapper[]", sheet_cs)
        self.assertIn("efSketchWrap = new DispatchWrapper[]", sheet_cs)
        self.assertIn("Avoid inheriting stale session/template defaults", sheet_cs)

        self.assertNotIn("startIdx = baselineIdx;", analyze_cs)
        self.assertIn('if (hasMore) root["next_offset"] = (endIdx + 1) - origStartIdx;', analyze_cs)


if __name__ == "__main__":
    unittest.main()
