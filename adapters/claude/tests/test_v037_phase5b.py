"""Offline regression tests for Phase 5B (v0.3.7):
- fillet propagate_tangent validation and lowering
- extrude up_to_next and through_all_both validation and lowering
- resolver.py full-circle antipodal rim matching and nearest_3 error diagnostics
- thin_ir_mapper ICE Boss/Cut resolution, up_to_next/through_all_both, UNSUPPORTED_END_CONDITION, partial_nodes
"""
import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
for _p in (_ADAPTER_DIR, os.path.join(_REPO_ROOT, "compiler", "solidworks")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema, lowering, resolver  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402


class _FakeEdgesPort:
    def __init__(self, edges):
        self._edges = edges

    def execute(self, tool, params, state_version):
        return {
            "status": "COMPLETED",
            "stateVersion": state_version,
            "cadState": {"features": [json.dumps({"edge_count": len(self._edges), "edges": self._edges})]},
        }


class TestPhase5B(unittest.TestCase):
    def test_fillet_propagate_tangent_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.02},
                {
                    "id": "f1",
                    "type": "fillet",
                    "radius": 0.003,
                    "propagate_tangent": False,
                    "edges": [{"near": [0.05, 0.0, 0.02]}],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_fillet(graph["nodes"][1], [4, 2])
        self.assertEqual(ops[0].params["propagate_tangent"], False)
        self.assertEqual(ops[0].params["edge_indices"], "[2,4]")

        bad = dict(graph, nodes=[graph["nodes"][0], {**graph["nodes"][1], "propagate_tangent": "no"}])
        errs = ir_schema.validate(bad)
        self.assertTrue(any("propagate_tangent" in e for e in errs))

    def test_extrude_up_to_next_and_through_all_both_schema_and_lowering(self):
        for end_name, flag_key in (("up_to_next", "up_to_next"), ("through_all_both", "through_all_both")):
            graph = {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": [
                    {"id": "b1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.02},
                    {
                        "id": "s1",
                        "type": "sketch",
                        "ref": {"datum": "front"},
                        "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
                    },
                    {"id": "c1", "type": "extrude", "sketch": "s1", "operation": "cut", "end": end_name},
                ],
            }
            self.assertEqual(ir_schema.validate(graph), [])
            ops = lowering.lower_extrude(graph["nodes"][2])
            self.assertTrue(ops[0].params.get(flag_key))

    def test_resolver_circle_antipodal_rim_match_and_nearest3_diagnostic(self):
        # Circle centered at (0, 0, 0.01), radius 0.005, axis (0,0,1); SW reported mid at (+0.005, 0, 0.01)
        edges = [
            {
                "i": 7,
                "kind": "circle",
                "mid": [0.005, 0.0, 0.01],
                "length": 0.031416,
                "center": [0.0, 0.0, 0.01],
                "radius": 0.005,
                "axis": [0.0, 0.0, 1.0],
            },
            {
                "i": 2,
                "kind": "line",
                "start": [0.0, 0.0, 0.0],
                "end": [0.02, 0.0, 0.0],
                "mid": [0.01, 0.0, 0.0],
            },
        ]
        port = _FakeEdgesPort(edges)
        # Antipodal point (-0.005, 0, 0.01) is 10mm away from mid, but ON the circle rim!
        idx, _meta = resolver.resolve_edges_by_anchor(port, 0, [{"near": [-0.005, 0.0, 0.01]}], node_id="f1")
        self.assertEqual(idx, [7])

        # Completely unmatched point must report nearest_3 edges in the error message
        with self.assertRaises(FeatureError) as ctx:
            resolver.resolve_edges_by_anchor(port, 0, [{"near": [0.5, 0.5, 0.5]}], node_id="f1")
        self.assertIn("nearest_3=", str(ctx.exception))
        self.assertIn("i=7", str(ctx.exception))

    def test_thin_ir_mapper_ice_operation_and_unsupported_end_condition(self):
        # ICE boss extrude with operation='boss' resolves cleanly instead of VOCABULARY_GAP
        feat_boss = {"name": "Boss-Extrude2", "type": "ICE", "effective_type": "Boss"}
        node = thin_ir_mapper._extrude_node(feat_boss, {"operation": "boss", "end": "through_next"})
        self.assertEqual(node["operation"], "boss")
        self.assertEqual(node["end"], "up_to_next")

        # Unknown end condition raises UNSUPPORTED_END_CONDITION (not misleading target-reference msg)
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._extrude_node(
                {"name": "Cut-Extrude3", "type": "Cut"},
                {"end": "end_99", "end_native": {"code": 99, "name": "swEndCondUnknown_99"}},
            )
        self.assertEqual(ctx.exception.reason, "UNSUPPORTED_END_CONDITION")
        self.assertIn("swEndCondUnknown_99", str(ctx.exception))

        # _failed_ir always carries partial_nodes list
        failed = thin_ir_mapper._failed_ir("UNSUPPORTED_END_CONDITION", "bad end")
        self.assertEqual(failed["verification"]["detail"]["partial_nodes"], [])


if __name__ == "__main__":
    unittest.main()
