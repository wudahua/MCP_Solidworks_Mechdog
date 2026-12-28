"""Unit tests for Commit 7:
- Decision 4: auto-bypass of raw IR sketch dimensions/constraints in frozen mode
- Decision 1: declarative patch ledger (`apply_ir_patch` & `server.submit_feature_graph(patch_file=...)`)
- Task 11: package root / `base_dir` resolution (including `ir_` prefix sibling fallback),
  cross-batch `external_refs` / `prior_context` persistence, safe dependency slicing,
  and failure `last_completed_feature` + `suspected_unaccounted_features` reporting.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_CLAUDE_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.abspath(os.path.join(_CLAUDE_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_CLAUDE_DIR, _COMPILER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from pycompiler import (  # noqa: E402
    analyze_node_dependencies,
    apply_ir_patch,
    compile_and_run,
    plan_safe_slices,
    resolve_package_component_paths,
)
from pycompiler.ir_schema import normalize_crosscad_ir, validate  # noqa: E402


class _FakePort:
    def __init__(self, *, fail_at_tool=None, trailing_features=None):
        self.sv = 10
        self.calls = []
        self.fail_at_tool = fail_at_tool
        self.trailing_features = trailing_features or []
        self.supports_live_reconcile = True
        self._plane_origins = {}

    def get_state(self):
        return self.sv

    def get_server_info(self):
        return {"stateVersion": self.sv, "server_instance": "srv-1"}

    def probe_resume_model(self, state_version=None, is_assembly=False):
        return {
            "active_document": "Part1",
            "state_version": self.sv,
            "server_instance": "srv-1",
            "active_sketch": None,
            "features": list(self.trailing_features),
        }

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params or {})))
        if self.fail_at_tool and tool == self.fail_at_tool:
            return {
                "status": "FAILED",
                "stateVersion": self.sv,
                "error": {"code": "FEATURE_CREATION_FAILED", "message": "boom"},
            }
        if not tool.startswith("analyze_"):
            self.sv += 1
        feat_name = None
        ask = None
        if tool == "create_sketch":
            ask = f"草图{self.sv}"
            feat_name = ask
        elif tool == "extrude_feature":
            feat_name = f"凸台-拉伸{self.sv}"
        elif tool == "add_edge_feature":
            feat_name = f"圆角{self.sv}"
        elif tool == "add_reference_geometry":
            feat_name = f"基准面{self.sv}"
            dist = float(params.get("distance") or params.get("offset") or 0.0)
            self._plane_origins[feat_name] = [0.0, 0.0, dist]
        sk_origin = [0, 0, 0]
        if tool == "create_sketch":
            sk_origin = self._plane_origins.get(params.get("plane"), [0, 0, 0])
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "server_instance": "srv-1",
            "cadState": {
                "activeDocument": "Part1",
                "activeSketch": ask,
                "features": [feat_name] if feat_name else [],
            },
            "result_geometry": {
                "frame": {"origin": list(sk_origin), "xdir": [1, 0, 0], "ydir": [0, 1, 0]}
            } if tool == "create_sketch" else {},
        }

    def execute_with_id(self, tool, params, state_version, on_op_id=None):
        if on_op_id:
            on_op_id("op-fake-1")
        return self.execute(tool, params, state_version)


class TestFrozenSketchBypass(unittest.TestCase):
    def test_crosscad_frozen_bypasses_sketch_constraints_and_dimensions(self):
        graph = {
            "schema_version": "crosscad-ir/1.0",
            "units": "meters",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.05}],
                    "constraints": [{"type": "coincident", "refs": [{"eid": "e1"}]}],
                    "dimensions": [{"entity_index": 0, "value": 0.1}],
                },
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.02},
            ],
        }
        norm = normalize_crosscad_ir(graph)
        self.assertNotIn("constraints", norm["nodes"][0])
        self.assertNotIn("dimensions", norm["nodes"][0])
        self.assertEqual(len(norm["_bypassed_sketch_constraints"]), 1)
        self.assertEqual(validate(graph), [])
        # Original graph must remain unmodified
        self.assertIn("constraints", graph["nodes"][0])

        port = _FakePort()
        res = compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED")
        tools = [t for t, _ in port.calls]
        self.assertNotIn("add_sketch_constraint", tools)
        self.assertNotIn("add_dimension", tools)
        self.assertEqual(len(res.bypassed_sketch_constraints), 1)
        self.assertTrue(any("FROZEN_SKETCH_CONSTRAINTS_BYPASSED" in w for w in res.warnings))

    def test_opt_in_fully_defined_preserves_constraints(self):
        graph = {
            "schema_version": "crosscad-ir/1.0",
            "units": "meters",
            "fully_define_sketches": True,
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.05}],
                    "constraints": [{"type": "horizontal", "entity_index": 0}],
                    "dimensions": [{"entity_index": 0, "value": 0.1}],
                }
            ],
        }
        norm = normalize_crosscad_ir(graph)
        self.assertIn("constraints", norm["nodes"][0])
        self.assertIn("dimensions", norm["nodes"][0])
        self.assertNotIn("_bypassed_sketch_constraints", norm)

    def test_real_raw_out_ir_idler_wheel_validates_and_bypasses(self):
        idler_path = r"C:\Users\Administrator\Downloads\挖掘机履带底盘Out_IR\parts\exc_idler_wheel.ir.json"
        if not os.path.isfile(idler_path):
            self.skipTest("Out_IR package not present")
        with open(idler_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        self.assertEqual(validate(raw), [])
        norm = normalize_crosscad_ir(raw)
        for n in norm["nodes"]:
            if n.get("type") == "sketch":
                self.assertNotIn("constraints", n)
                self.assertNotIn("dimensions", n)


class TestPatchLedger(unittest.TestCase):
    def test_apply_ir_patch_single_and_multipart(self):
        graph = {
            "schema_version": "crosscad-ir/1.0",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "top", "offset": 0.0}, "profile": [{"kind": "circle", "diameter": 0.1}]},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.5},
            ],
        }
        patch = {
            "description": "missing depth2",
            "graph": {"prefer_plane": True},
            "nodes": {"n2": {"depth2": 0.25, "_reason": "asymmetric boss"}},
        }
        patched, entries = apply_ir_patch(graph, patch)
        self.assertNotIn("depth2", graph["nodes"][1])
        self.assertTrue(patched["prefer_plane"])
        self.assertEqual(patched["nodes"][1]["depth2"], 0.25)
        self.assertNotIn("_reason", patched["nodes"][1])
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1]["reason"], "asymmetric boss")

        pkg_patch = {"parts": {"exc_demo": patch}}
        p2, e2 = apply_ir_patch(graph, pkg_patch, part_key="exc_demo.ir")
        self.assertEqual(p2["nodes"][1]["depth2"], 0.25)
        self.assertEqual(len(e2), 2)
        p3, e3 = apply_ir_patch(graph, pkg_patch, part_key="other_part")
        self.assertEqual(e3, [])
        self.assertNotIn("depth2", p3["nodes"][1])

    def test_missing_patch_node_raises(self):
        graph = {"units": "meters", "nodes": [{"id": "n1", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "circle", "diameter": 0.1}]}]}
        with self.assertRaisesRegex(ValueError, "PATCH_NODE_NOT_FOUND"):
            apply_ir_patch(graph, {"nodes": {"n999": {"depth2": 0.1}}})

    def test_server_submit_feature_graph_patch_file_forwarding(self):
        with tempfile.TemporaryDirectory() as td:
            gf = os.path.join(td, "exc_demo.ir.json")
            pf = os.path.join(td, "exc_demo.patch.json")
            with open(gf, "w", encoding="utf-8") as fh:
                json.dump({
                    "schema_version": "crosscad-ir/1.0",
                    "units": "meters",
                    "nodes": [
                        {"id": "n1", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "circle", "diameter": 0.1}]},
                        {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.1},
                    ],
                }, fh)
            with open(pf, "w", encoding="utf-8") as fh:
                json.dump({"graph": {"prefer_plane": True}, "nodes": {"n2": {"depth2": 0.05}}}, fh)
            with mock.patch.object(server, "_run_graph", return_value=("COMPLETED | IR built 2/2 nodes", True, 1)) as mrun:
                server.submit_feature_graph(graph_file=gf, patch_file=pf)
                g_sent = mrun.call_args[0][0]
                self.assertTrue(g_sent.get("prefer_plane"))
                self.assertEqual(g_sent["nodes"][1]["depth2"], 0.05)
                self.assertEqual(g_sent.get("sketch_mode"), "frozen")
                self.assertEqual(len(g_sent.get("_applied_patches") or []), 2)


class TestPackageResolutionSlicingAndFailureReport(unittest.TestCase):
    def test_base_dir_and_ir_prefix_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            built_dir = os.path.join(td, "built")
            pkg_dir = os.path.join(td, "pkg")
            parts_dir = os.path.join(pkg_dir, "parts")
            asm_dir = os.path.join(pkg_dir, "assemblies")
            os.makedirs(built_dir)
            os.makedirs(parts_dir)
            os.makedirs(asm_dir)

            canon_path = os.path.join(built_dir, "exc_a.SLDPRT")
            ir_pref_path = os.path.join(built_dir, "ir_exc_b.SLDPRT")
            open(canon_path, "w").close()
            open(ir_pref_path, "w").close()

            with open(os.path.join(pkg_dir, "manifest.json"), "w", encoding="utf-8") as fh:
                json.dump({"parts": [{"part_key": "exc_c", "ir_path": "parts/exc_c.ir.json"}]}, fh)
            ir_c = os.path.join(parts_dir, "exc_c.ir.json")
            open(ir_c, "w").close()

            asm_graph = {
                "units": "meters",
                "nodes": [
                    {"id": "n1", "type": "component", "source": {"path": "exc_a.SLDPRT"}, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                    {"id": "n2", "type": "component", "source": {"path": "exc_b.SLDPRT"}, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                    {"id": "n3", "type": "component", "source": {"part_key": "exc_c"}, "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                ],
            }
            resolved = resolve_package_component_paths(asm_graph, base_dir=built_dir, pkg_root=pkg_dir, explicit_base=True)
            self.assertEqual(resolved["nodes"][0]["source"]["path"], os.path.normpath(canon_path))
            self.assertEqual(resolved["nodes"][1]["source"]["path"], os.path.normpath(ir_pref_path))
            self.assertEqual(resolved["nodes"][2]["source"]["path"], os.path.normpath(ir_c))

    def test_safe_slicing_and_prior_context_resume(self):
        graph = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.1}]},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.05},
                {"id": "n3", "type": "sketch", "ref": {"datum": "front", "offset": 0.05}, "profile": [{"kind": "circle", "diameter": 0.02}]},
                {"id": "n4", "type": "extrude", "sketch": "n3", "operation": "cut", "end": "through_all"},
                {"id": "n5", "type": "mirror", "plane": {"datum": "right"}, "features": ["n4"]},
            ],
        }
        dep = analyze_node_dependencies(graph)
        self.assertIn(["n1", "n2"], dep["unsplittable_groups"])
        self.assertIn(["n3", "n4"], dep["unsplittable_groups"])

        slices = plan_safe_slices(graph, max_nodes=2)
        self.assertEqual(len(slices), 3)
        for s in slices:
            self.assertEqual(validate(s), [])
        self.assertIn("n4", slices[2]["external_refs"])

        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "ctx.json")
            p1 = _FakePort()
            r1 = compile_and_run(p1, slices[0], checkpoint_path=ckpt)
            self.assertEqual(r1.status, "COMPLETED")
            r2 = compile_and_run(p1, slices[1], checkpoint_path=ckpt, prior_context=ckpt)
            self.assertEqual(r2.status, "COMPLETED")
            r3 = compile_and_run(p1, slices[2], prior_context=ckpt)
            self.assertEqual(r3.status, "COMPLETED")

    def test_failure_reports_last_completed_and_suspected_unaccounted(self):
        graph = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.1}]},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.05},
                {"id": "n3", "type": "fillet", "radius": 0.005, "edge_indices": [0]},
            ],
        }
        port = _FakePort(
            fail_at_tool="add_edge_feature",
            trailing_features=[
                {"name": "草图11", "type": "ProfileFeature"},
                {"name": "凸台-拉伸13", "type": "Extrusion"},
                {"name": "圆角99", "type": "Fillet"},
            ],
        )
        res = compile_and_run(port, graph)
        self.assertEqual(res.status, "FAILED")
        self.assertEqual(res.error["last_completed_id"], "n2")
        self.assertEqual(res.error["last_completed_feature"], "凸台-拉伸13")
        self.assertEqual(res.error["suspected_unaccounted_features"], ["圆角99"])
        self.assertIn("suspected_unaccounted=['圆角99']", res.summary())

    def test_zero_volume_change_cut_warning_uses_previous_volume(self):
        class _VolPort(_FakePort):
            def __init__(self, volumes):
                super().__init__()
                self._vols = list(volumes)

            def execute(self, tool, params, state_version):
                resp = super().execute(tool, params, state_version)
                if tool == "extrude_feature" and self._vols:
                    resp["result_geometry"] = {"volume": self._vols.pop(0)}
                return resp

        graph = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.1}]},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.05},
                {"id": "n3", "type": "sketch", "ref": {"datum": "front", "offset": 0.05}, "profile": [{"kind": "circle", "diameter": 0.02}]},
                {"id": "n4", "type": "extrude", "sketch": "n3", "operation": "cut", "end": "through_all"},
            ],
        }
        r_ok = compile_and_run(_VolPort([0.5, 0.45]), graph)
        self.assertFalse(any("ZERO_VOLUME_CHANGE_CUT_WARNING" in w for w in r_ok.warnings))
        r_noop = compile_and_run(_VolPort([0.5, 0.5]), graph)
        self.assertTrue(any("ZERO_VOLUME_CHANGE_CUT_WARNING" in w for w in r_noop.warnings))


if __name__ == "__main__":
    unittest.main()
