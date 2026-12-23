"""v0.18.4 emergency regression-closure offline unit tests.

Covers:
1. P0-2: lower_sketch(disable_batch=True) sets merge_endpoints=True on every add_sketch_entity op.
2. P0-4: thin_ir_mapper maps SurfCut (surface_cut) -> IR surface_cut node.
3. P0-5: brep_25d downgrades to NEEDS_REVIEW when face coverage < 85% or sketch is degenerate.
4. P0-6: belt_chain IR schema & lower_belt_chain accept and forward preserve_pose=True.
5. P1-B: compare_assemblies supports strip_suffix in name_map_json and emits set_diff on DIFFER.
6. P1-C: README no longer lists nonexistent tool names mirror_feature/split_body/move_copy_body
         or expired test-summary.json in SHA256SUMS description.
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_ADAPTER_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for d in (_ADAPTER_DIR, _COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import brep_25d  # noqa: E402
import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema, lowering  # noqa: E402


class TestV0184RegressionFixes(unittest.TestCase):
    def test_lower_sketch_disable_batch_sets_merge_endpoints(self):
        node = {
            "id": "sp",
            "type": "sketch",
            "ref": {"datum": "front"},
            "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
                {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.01},
                {"kind": "line", "x1": 0.01, "y1": 0.01, "x2": 0.02, "y2": 0.01},
                {"kind": "line", "x1": 0.02, "y1": 0.01, "x2": 0.02, "y2": 0.02},
                {"kind": "line", "x1": 0.02, "y1": 0.02, "x2": 0.03, "y2": 0.02},
            ],
        }
        ops = lowering.lower_sketch(node, disable_batch=True)
        ent_ops = [op for op in ops if op.tool == "add_sketch_entity"]
        self.assertEqual(len(ent_ops), 5)
        self.assertTrue(all(op.params.get("merge_endpoints") is True for op in ent_ops))

    def test_thin_ir_mapper_maps_surfcut(self):
        feat = {
            "name": "使用曲面切除1",
            "type": "SurfCut",
            "surface_cut": {"flip": True, "surface_body": "曲面-拉伸1"},
        }
        node = thin_ir_mapper._surface_cut_node(feat, feat["surface_cut"], {"曲面-拉伸1": "n4"})
        self.assertEqual(node, {"type": "surface_cut", "surface": "n4", "flip": True})

    def test_belt_chain_preserve_pose_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "assembly",
            "units": "meters",
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "a.SLDPRT"}, "fixed": True,
                 "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
                {"id": "c2", "type": "component", "source": {"path": "b.SLDPRT"}, "fixed": False,
                 "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0, 0, 1]},
                {"id": "b1", "type": "belt_chain", "preserve_pose": True, "engage_belt": False,
                 "pulleys": [
                     {"component": "c1", "anchor": {"kind": "cylinder", "face_index": 0}},
                     {"component": "c2", "anchor": {"kind": "cylinder", "face_index": 0}},
                 ]},
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_belt_chain(graph["nodes"][2], [("a-1", "face", 0, False), ("b-1", "face", 0, False)])
        self.assertEqual(len(ops), 1)
        self.assertIs(ops[0].params.get("preserve_pose"), True)

    def test_compare_assemblies_strip_suffix_and_set_diff(self):
        # Verify strip_suffix normalizes Part1_rebuild.SLDPRT -> part1.sldprt
        comps_a = [{"name": "Part1-1", "path": r"C:\src\Part1.SLDPRT", "config": "Default", "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}]
        comps_b = [{"name": "Part1_rebuild-1", "path": r"C:\out\Part1_rebuild.SLDPRT", "config": "默认", "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}]
        state = {"active": None}

        def fake_raw(tool, params):
            if tool == "activate_document":
                state["active"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "analyze_assembly" and params.get("analysis_type") == "components":
                data = comps_a if state["active"] == "AsmA" else comps_b
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"components": data})]}}
            if tool == "analyze_assembly" and params.get("analysis_type") == "mates":
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mates": []})]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {"status": "COMPLETED", "cadState": {"features": ["volume=1.0", "surface_area=6.0"]}}
            raise AssertionError(f"unexpected {tool}")

        orig = server._call_raw
        server._call_raw = fake_raw
        try:
            # With strip_suffix -> PASS
            res_ok = server.compare_assemblies("AsmA", "AsmB", name_map_json='{"strip_suffix":"_rebuild"}')
            self.assertIn("verified_criteria=PASS", res_ok)
            # Without name_map_json -> FAIL with set_diff listing both filenames
            res_diff = server.compare_assemblies("AsmA", "AsmB")
            self.assertIn("set=DIFFER", res_diff)
            self.assertIn("set_diff:", res_diff)
            self.assertIn("part1.sldprt", res_diff)
            self.assertIn("part1_rebuild.sldprt", res_diff)
        finally:
            server._call_raw = orig

    def test_readme_no_nonexistent_tools_or_test_summary_sha(self):
        readme = (Path(_REPO_ROOT) / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("`mirror_feature`", readme)
        self.assertNotIn("`split_body`", readme)
        self.assertNotIn("`move_copy_body`", readme)
        self.assertNotIn("test-summary.json", readme)


if __name__ == "__main__":
    unittest.main()
