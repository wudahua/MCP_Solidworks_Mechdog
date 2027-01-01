"""Phase 8 Step 8.2 unit tests: sketch design-intent extraction, drift filter, lowering, aggregation, and C# guards."""
from __future__ import annotations

import json
import pathlib
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
COMP_DIR = REPO / "compiler" / "solidworks"
if str(COMP_DIR) not in sys.path:
    sys.path.insert(0, str(COMP_DIR))

from adapters.claude import crosscad_export, thin_ir_mapper  # noqa: E402
from pycompiler import compiler, ir_schema, lowering  # noqa: E402


class TestV0360Phase8Step82SketchIntent(unittest.TestCase):
    def _mock_sketch_detail(self, *, inject_drift: bool = False) -> dict:
        rels = [
            {"type": "coincident", "refs": [{"eid": "e1", "point": "center"}, {"eid": "@origin", "point": "center"}]},
            {"type": "horizontal", "refs": [{"eid": "e2", "point": "whole"}]},
        ]
        dims = [
            {"type": "diameter", "value": 0.012, "unit": "m", "refs": [{"eid": "e1", "point": "whole"}], "driving": True},
            {"type": "length", "value": 0.04, "unit": "m", "refs": [{"eid": "e2", "point": "whole"}], "driving": True},
        ]
        if inject_drift:
            # Violates > 1e-5 m residual
            rels.append({"type": "vertical", "refs": [{"eid": "e2", "point": "whole"}]})
            dims.append({"type": "length", "value": 0.099, "unit": "m", "refs": [{"eid": "e2", "point": "whole"}], "driving": True})
        return {
            "name": "Sketch1",
            "status": "under_defined",
            "is_fully_defined": False,
            "plane": {
                "ref": "Front Plane",
                "offset": 0.0,
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
            },
            "sketch": {
                "segments": [
                    {"kind": "arc/circle", "cx": 0.0, "cy": 0.0, "radius": 0.006, "construction": False},
                    {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.04, "y2": 0.0, "construction": True},
                ]
            },
            "relations": rels,
            "driving_dimensions": dims,
            "intent_extraction_summary": {
                "source_is_fully_defined": False,
                "source_constraint_count": len(rels) + 1,
                "source_dimension_count": len(dims),
                "extracted_constraint_count": len(rels),
                "extracted_dimension_count": len(dims),
                "dropped_external_relations": 1,
                "dropped_unsupported_anchors": 1,
            },
        }

    def test_sketch_node_emits_valid_v143_intent_and_passes_verify_export(self):
        det = self._mock_sketch_detail(inject_drift=False)
        sk_node = thin_ir_mapper._sketch_node({"name": "Sketch1"}, "n1", lambda _n: det)
        self.assertEqual(sk_node["sketch_mode"], "hybrid")
        self.assertEqual(sk_node["profile"][0]["eid"], "e1")
        self.assertEqual(sk_node["profile"][1]["eid"], "e2")
        self.assertEqual(len(sk_node["constraints"]), 2)
        self.assertEqual(len(sk_node["dimensions"]), 2)
        self.assertEqual(sk_node["intent_summary"]["dropped_external_relations"], 1)
        self.assertEqual(sk_node["intent_summary"]["dropped_unsupported_anchors"], 1)

        graph = {"schema_version": "crosscad-ir/1.4", "units": "meters", "nodes": [sk_node]}
        exp = crosscad_export.tighten_ir_to_profile(graph, profile="1.4", strict_intent=True)
        self.assertTrue(exp["ok"], exp)
        self.assertTrue(exp["export_verify"]["ok"], exp["export_verify"])
        self.assertEqual(exp["export_verify"]["intent_audit"]["silent_drop_sketch_ids"], [])

    def test_drift_guard_drops_bad_items_and_keeps_strict_accounting(self):
        det = self._mock_sketch_detail(inject_drift=True)
        sk_node = thin_ir_mapper._sketch_node({"name": "Sketch1"}, "n1", lambda _n: det)
        self.assertEqual(sk_node["intent_summary"]["dropped_drift_constraints"], 1)
        self.assertEqual(sk_node["intent_summary"]["dropped_drift_dimensions"], 1)
        self.assertEqual(len(sk_node["constraints"]), 2)
        self.assertEqual(len(sk_node["dimensions"]), 2)

        graph = {"schema_version": "crosscad-ir/1.4", "units": "meters", "nodes": [sk_node]}
        exp = crosscad_export.tighten_ir_to_profile(graph, profile="1.4", strict_intent=True)
        self.assertTrue(exp["ok"], exp)
        self.assertEqual(exp["export_verify"]["intent_audit"]["silent_drop_sketch_ids"], [])

    def test_ir_schema_normalizer_preserves_hybrid_intent_and_lowering_emits_sandbox(self):
        det = self._mock_sketch_detail(inject_drift=False)
        sk_node = thin_ir_mapper._sketch_node({"name": "Sketch1"}, "n1", lambda _n: det)
        graph = {"schema_version": "crosscad-ir/1.4", "units": "meters", "nodes": [sk_node]}
        norm = ir_schema.normalize_crosscad_ir(graph)
        norm_sk = norm["nodes"][0]
        self.assertEqual(len(norm_sk.get("constraints") or []), 2)
        self.assertEqual(len(norm_sk.get("dimensions") or []), 2)

        ops = lowering.lower_sketch(norm_sk)
        sandbox_ops = [
            op for op in ops
            if op.tool == "add_sketch_constraint" and op.params.get("constraint_type") == "apply_sketch_intent"
        ]
        self.assertEqual(len(sandbox_ops), 1)
        payload = json.loads(sandbox_ops[0].params["intent_json"])
        self.assertEqual(payload["eids"], ["e1", "e2"])
        self.assertEqual(payload["rollback_tol_m"], 1e-6)
        self.assertEqual(len(payload["constraints"]), 2)
        self.assertEqual(len(payload["dimensions"]), 2)

    def test_compiler_aggregates_design_intent_metrics(self):
        class _FakePort:
            def __init__(self):
                self.sv = 0

            def get_state(self):
                return self.sv

            def execute(self, tool, params, sv):
                self.sv += 1
                feats = []
                if tool == "create_sketch":
                    feats = [
                        "Sketch1",
                        'frame={"origin":[0,0,0],"xdir":[1,0,0],"ydir":[0,1,0]}',
                    ]
                elif tool == "add_sketch_constraint" and params.get("constraint_type") == "apply_sketch_intent":
                    feats = [
                        "sketch_status=fully_defined",
                        "is_fully_defined=true",
                        'design_intent_metrics={"sketch_status":"fully_defined","is_fully_defined":true,"constraints_attempted":2,"constraints_retained":2,"constraints_rolled_back":0,"dimensions_attempted":2,"dimensions_retained":1,"dimensions_rolled_back":1,"auxiliary_added":0}',
                    ]
                out = {
                    "status": "COMPLETED",
                    "stateVersion": self.sv,
                    "cadState": {"stateVersion": self.sv, "activeDocument": "Part1", "features": feats},
                }
                if tool == "create_sketch":
                    out["result_geometry"] = {
                        "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
                    }
                return out

        det = self._mock_sketch_detail(inject_drift=False)
        sk_node = thin_ir_mapper._sketch_node({"name": "Sketch1"}, "n1", lambda _n: det)
        graph = {
            "schema_version": "crosscad-ir/1.4",
            "extrude_direction_basis": "sketch_frame",
            "units": "meters",
            "nodes": [sk_node],
        }
        res = compiler.compile_and_run(_FakePort(), graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        self.assertEqual(res.design_intent_metrics["sketches_with_intent"], 1)
        self.assertEqual(res.design_intent_metrics["fully_defined_sketches"], 1)
        self.assertEqual(res.design_intent_metrics["constraints_retained"], 2)
        self.assertEqual(res.design_intent_metrics["dimensions_retained"], 1)
        self.assertEqual(res.design_intent_metrics["dimensions_rolled_back"], 1)
        self.assertIn("intent=c:2/2,d:1/2,fd:1/1", res.summary())

    def test_csharp_source_guards_for_phase8_step82(self):
        analyze_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("ExtractSketchDesignIntent", analyze_src)
        self.assertIn("GetAttachedEntities3", analyze_src)
        self.assertIn("dropped_unsupported_anchors", analyze_src)
        self.assertIn("intent_extraction_summary", analyze_src)

        sketch_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Sketch.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("ApplySketchIntentSandboxed", sketch_src)
        self.assertIn("const double FrozenMaxDispM = 1e-6;", sketch_src)
        self.assertIn("DeleteRelation", sketch_src)
        self.assertIn("design_intent_metrics=", sketch_src)

    def test_circle_center_line_distance_and_distance_pass_verify_export(self):
        det = {
            "name": "Sketch1",
            "status": "under_defined",
            "is_fully_defined": False,
            "plane": {
                "ref": "Front Plane",
                "offset": 0.0,
                "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
            },
            "sketch": {
                "segments": [
                    {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.04, "y2": 0.0, "construction": False},
                    {"kind": "arc/circle", "cx": 0.01, "cy": 0.015, "radius": 0.004, "construction": False},
                    {"kind": "arc/circle", "cx": 0.03, "cy": 0.015, "radius": 0.004, "construction": False},
                ]
            },
            "relations": [],
            "driving_dimensions": [
                {
                    "type": "line_distance",
                    "value": 0.015,
                    "unit": "m",
                    "refs": [{"eid": "e1", "point": "whole"}, {"eid": "e2", "point": "center"}],
                    "driving": True,
                },
                {
                    "type": "distance",
                    "value": 0.02,
                    "unit": "m",
                    "refs": [{"eid": "e2", "point": "center"}, {"eid": "e3", "point": "center"}],
                    "driving": True,
                },
            ],
            "intent_extraction_summary": {
                "source_is_fully_defined": False,
                "source_constraint_count": 0,
                "source_dimension_count": 2,
                "extracted_constraint_count": 0,
                "extracted_dimension_count": 2,
                "dropped_external_relations": 0,
            },
        }
        sk_node = thin_ir_mapper._sketch_node({"name": "Sketch1"}, "n1", lambda _n: det)
        self.assertEqual(sk_node["intent_summary"]["dropped_drift_dimensions"], 0)
        self.assertEqual(len(sk_node["dimensions"]), 2)

        graph = {"schema_version": "crosscad-ir/1.4", "units": "meters", "nodes": [sk_node]}
        exp = crosscad_export.tighten_ir_to_profile(graph, profile="1.4", strict_intent=True)
        self.assertTrue(exp["ok"], exp)
        self.assertTrue(exp["export_verify"]["ok"], exp["export_verify"])
        self.assertEqual(exp["export_verify"]["intent_audit"]["silent_drop_sketch_ids"], [])


if __name__ == "__main__":
    unittest.main()
