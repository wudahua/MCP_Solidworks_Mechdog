"""Unit tests for Commit 9:
- Task 03: end2/depth2 validation, through_all+end2=through_all lowering,
  world_direction conflict check, bidirectional reversed warning,
  overlapping contour detector, region selection count verification,
  and missing explicit reversed summary diagnostic.
- Task 04: fillet end-cap bridge guard presence & watch_targets cap.
- Task 05.1: RUNNING-safe 512 receipt eviction in ToolController.cs.
- Task 10: ReadEdges/ReadFaces next_offset, pagination_hint, and large_model_hint.
"""
import os
import sys
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
_CLAUDE_DIR = _TESTS_DIR.parent
_REPO_ROOT = _CLAUDE_DIR.parent.parent
_COMPILER_DIR = _REPO_ROOT / "compiler" / "solidworks"
for _p in (str(_CLAUDE_DIR), str(_COMPILER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compile_and_run  # noqa: E402
from pycompiler.compiler import _detect_overlapping_sketch_contours  # noqa: E402
from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.lowering import lower_extrude  # noqa: E402


class _MockPort:
    def __init__(self, *, selected_region_count=None):
        self.sv = 1
        self.selected_region_count = selected_region_count

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        if not tool.startswith("analyze_"):
            self.sv += 1
        rg = {}
        if tool == "create_sketch":
            rg = {"frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}}
        elif tool == "extrude_feature":
            rg = {"volume": 0.1}
            if self.selected_region_count is not None:
                rg["selected_region_count"] = self.selected_region_count
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {
                "activeDocument": "Part1",
                "activeSketch": "草图1" if tool == "create_sketch" else None,
                "features": [f"feat_{self.sv}"],
            },
            "result_geometry": rg,
        }


class TestTask03ExtrudeDiagnostics(unittest.TestCase):
    def test_end2_validation_and_through_all_both_lowering(self):
        base_sk = {"id": "n1", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "circle", "diameter": 0.1}]}
        # end2='blind' without depth2 -> invalid
        g_missing = {"units": "meters", "nodes": [base_sk, {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.1, "end2": "blind"}]}
        self.assertTrue(any("requires positive 'depth2'" in e for e in validate(g_missing)))
        # end2 conflicts with through_all_both
        g_conf = {"units": "meters", "nodes": [base_sk, {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "cut", "end": "through_all_both", "end2": "through_all"}]}
        self.assertTrue(any("'end2' conflicts" in e for e in validate(g_conf)))
        # end2='through_all' with depth2 -> conflict
        g_d2_conf = {"units": "meters", "nodes": [base_sk, {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "cut", "end": "through_all", "end2": "through_all", "depth2": 0.05}]}
        self.assertTrue(any("'depth2' conflicts with end2" in e for e in validate(g_d2_conf)))
        # end='through_all' + end2='through_all' -> lowers to through_all_both
        ops = lower_extrude({"operation": "cut", "end": "through_all", "end2": "through_all"})
        self.assertTrue(ops[0].params.get("through_all_both"))
        # Invalid world_direction
        g_wd = {"units": "meters", "nodes": [base_sk, {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.1, "world_direction": [0, 0, 0]}]}
        self.assertTrue(any("world_direction" in e for e in validate(g_wd)))

    def test_world_direction_conflict_and_bidirectional_reversed_warning(self):
        graph_conflict = {
            "units": "meters",
            "sketch_normal_reference": "ir_frame",
            "nodes": [
                {
                    "id": "n1", "type": "sketch", "ref": {"datum": "front"},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.1}],
                },
                {
                    "id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss",
                    "end": "blind", "depth": 0.05, "reversed": False, "world_direction": [0, 0, -1],
                },
            ],
        }
        res_c = compile_and_run(_MockPort(), graph_conflict)
        self.assertEqual(res_c.status, "COMPLETED" if False else "FAILED")
        self.assertEqual(res_c.error["code"], "EXTRUDE_DIRECTION_CONFLICT")

        graph_bidir = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "circle", "diameter": 0.1}]},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "cut", "end": "through_all_both", "reversed": True},
            ],
        }
        res_b = compile_and_run(_MockPort(), graph_bidir)
        self.assertEqual(res_b.status, "COMPLETED")
        self.assertTrue(any("DIRECTION_CONFLICT_IGNORED" in w for w in res_b.warnings))

    def test_overlapping_contours_and_missing_direction_advisory(self):
        profile = [
            {"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 2.0},
            {"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.5, "height": 0.5},
        ]
        self.assertEqual(_detect_overlapping_sketch_contours(profile), [(0, 1)])
        graph = {
            "schema_version": "crosscad-ir/1.0",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}, "profile": profile},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "cut", "end": "through_all"},
            ],
        }
        res = compile_and_run(_MockPort(), graph)
        self.assertEqual(res.status, "COMPLETED")
        self.assertTrue(any("OVERLAPPING_CONTOURS_EVEN_ODD_ADVISORY" in w for w in res.warnings))
        self.assertTrue(any("MISSING_EXTRUDE_DIRECTION_ADVISORY" in w for w in res.warnings))

    def test_region_selection_mismatch_detected(self):
        graph = {
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "circle", "diameter": 0.2}, {"kind": "circle", "cx": 0.5, "cy": 0.0, "diameter": 0.2}]},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "cut", "end": "through_all", "region_indices": [0, 1]},
            ],
        }
        res_bad = compile_and_run(_MockPort(selected_region_count=1), graph)
        self.assertEqual(res_bad.status, "FAILED")
        self.assertEqual(res_bad.error["code"], "REGION_SELECTION_MISMATCH")

        res_ok = compile_and_run(_MockPort(selected_region_count=2), graph)
        self.assertEqual(res_ok.status, "COMPLETED")
        self.assertEqual(res_ok.node_log[1]["region_selection_verified"], {"requested": 2, "selected": 2})


class TestStaticCSharpGuards(unittest.TestCase):
    def test_tool_controller_running_safe_eviction(self):
        src = (_REPO_ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Controllers" / "ToolController.cs").read_text(encoding="utf-8")
        self.assertIn("IsRunningReceipt", src)
        self.assertIn("!IsRunningReceipt(cur)", src)

    def test_analyze_pagination_cursor_and_hints(self):
        src = (_REPO_ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn('root["next_offset"]', src)
        self.assertIn('root["pagination_hint"]', src)
        self.assertIn('root["large_model_hint"]', src)

    def test_features_endcap_bridge_guard_and_region_count(self):
        src = (_REPO_ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs").read_text(encoding="utf-8")
        self.assertIn("BordersPriorFilletFace", src)
        self.assertIn("g1_chain_crosses_prior_endcap_to_unscheduled_edge", src)
        self.assertIn("FALLBACK_PROPAGATE_REQUIRED", src)
        self.assertIn('resGeom["selected_region_count"]', src)


if __name__ == "__main__":
    unittest.main()
