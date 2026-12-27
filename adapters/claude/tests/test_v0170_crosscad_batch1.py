"""Offline unit & contract tests for v0.17.0 Batch 1 (S7, S4, S5, S6)."""
from __future__ import annotations

import json
import os
import sys
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "compiler", "solidworks"))
sys.path.insert(0, os.path.join(REPO, "adapters", "claude"))

from pycompiler import compiler, ir_schema, lowering  # noqa: E402
import server as mcp_server  # noqa: E402


class _MockPort:
    def __init__(self, fail_batch: bool = False):
        self.calls = []
        self.fail_batch = fail_batch
        self.sv = 0

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, params))
        if tool == "add_sketch_entities" and self.fail_batch:
            return {"status": "FAILED", "stateVersion": self.sv, "error": {"code": "MOCK_BATCH_FAIL", "message": "batch unsupported"}}
        self.sv += 1
        cad_state = {"activeDocument": "MockPart", "features": ["Feat%d" % self.sv]}
        if tool == "create_sketch":
            cad_state["activeSketch"] = "Sketch1"
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": cad_state,
            "result_geometry": {"frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}},
        }


class TestV0170CrossCadBatch1(unittest.TestCase):
    def test_s7_sketch_batching_and_fallback(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                    "profile": [
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0},
                        {"kind": "line", "x1": 0.05, "y1": 0.0, "x2": 0.05, "y2": 0.04},
                        {"kind": "line", "x1": 0.05, "y1": 0.04, "x2": 0.0, "y2": 0.04},
                        {"kind": "line", "x1": 0.0, "y1": 0.04, "x2": 0.0, "y2": 0.0},
                    ],
                },
            ],
        }
        ops = lowering.lower_sketch(graph["nodes"][0])
        batch_ops = [o for o in ops if o.tool == "add_sketch_entities"]
        self.assertEqual(len(batch_ops), 1)
        self.assertEqual(len(batch_ops[0].params["segments"]), 4)

        # Happy path: 1 batch call instead of 4 individual calls
        p_ok = _MockPort(fail_batch=False)
        res_ok = compiler.compile_and_run(p_ok, graph)
        self.assertEqual(res_ok.status, "COMPLETED")
        self.assertEqual([c[0] for c in p_ok.calls], ["create_sketch", "add_sketch_entities", "exit_sketch"])

        # Fallback path: if batch fails, replays 4 individual add_sketch_entity calls
        p_fb = _MockPort(fail_batch=True)
        res_fb = compiler.compile_and_run(p_fb, graph)
        self.assertEqual(res_fb.status, "COMPLETED")
        self.assertEqual([c[0] for c in p_fb.calls], ["create_sketch", "add_sketch_entities"] + ["add_sketch_entity"] * 4 + ["exit_sketch"])

    def test_s4_crosscad_ir_1_0_normalization_and_docs(self):
        ext_graph = {
            "schema_version": "crosscad-ir/1.0",
            "nodes": [
                {
                    "id": "sk1", "type": "sketch", "ref": {"datum": "front"},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "radius": 0.02}],
                },
                {"id": "e1", "type": "extrude", "operation": "boss", "sketch": "sk1", "depth": 0.05},
            ],
        }
        norm = ir_schema.normalize_crosscad_ir(ext_graph)
        self.assertEqual(norm["units"], "meters")
        self.assertAlmostEqual(norm["nodes"][0]["profile"][0]["diameter"], 0.04)
        valid_graph = dict(ext_graph, units="meters")
        self.assertEqual(ir_schema.validate(valid_graph), [])

        with open(os.path.join(REPO, "cad-planner", "contracts", "feature-graph.schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        self.assertIn("hem", schema["feature_types"])
        self.assertIn("trim_surface", schema["feature_types"])

    def test_s6_baseline_spec_and_4_tier_verdict(self):
        baseline = {
            "topology": {"bodies": 3, "faces": 40, "edges": 88, "vertices": 52},
            "bbox_meters": {"min": [-0.07, -0.05, -0.13], "max": [0.07, 0.0, 0.02]},
            "mass_properties": {
                "volume_m3": 3.0e-5,
                "surface_area_m2": 0.025,
                "center_of_mass_m": [0.0, -0.02, -0.03],
                "inertia_com_kg_m2": {"Ixx": 8.0e-5, "Iyy": 1.6e-4, "Izz": 9.0e-5, "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0},
            },
            "per_body_volumes_m3_sorted": [3.5e-6, 3.5e-6, 2.3e-5],
            "acceptance_thresholds": {"volume_rel_diff_max": 0.01, "area_rel_diff_max": 0.01},
        }
        spec = mcp_server._baseline_to_validation_spec(baseline)
        self.assertAlmostEqual(spec["expected"]["volume_m3"], 3.0e-5)
        self.assertAlmostEqual(spec["expected"]["bounding_box"]["dx"], 0.14)

        ok_report = {"metrics": [{"metric": "faces", "status": "PASS"}, {"metric": "volume_m3", "status": "PASS"}]}
        mass_kv = {"Ixx": 8.0e-5, "Iyy": 1.6e-4, "Izz": 9.0e-5, "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0}
        bodies_ok = {"bodies": [{"volume": 2.3e-5}, {"volume": 3.5e-6}, {"volume": 3.5e-6}]}
        tier1, _ = mcp_server._evaluate_crosscad_tier(baseline, ok_report, mass_kv, bodies_ok)
        self.assertEqual(tier1, "strict_topology_pass")

        topo_diff_report = {"metrics": [{"metric": "faces", "status": "FAIL"}, {"metric": "volume_m3", "status": "PASS"}]}
        tier2, _ = mcp_server._evaluate_crosscad_tier(baseline, topo_diff_report, mass_kv, bodies_ok)
        self.assertEqual(tier2, "geometry_equivalent")

        bad_inertia = dict(mass_kv, Ixx=5.0e-5)
        tier3, _ = mcp_server._evaluate_crosscad_tier(baseline, ok_report, bad_inertia, bodies_ok)
        self.assertEqual(tier3, "failed")


if __name__ == "__main__":
    unittest.main()
