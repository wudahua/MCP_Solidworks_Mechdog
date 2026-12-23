"""v0.18.2 regression tests: curve_pattern non-batched path sketch, torus/cone flip detection, suppressed feature skip."""
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
ADAPTER_DIR = os.path.join(REPO_ROOT, "adapters", "claude")
COMPILER_DIR = os.path.join(REPO_ROOT, "compiler", "solidworks")
for d in (ADAPTER_DIR, COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import thin_ir_mapper
from pycompiler import lowering


class TestV0182EmergencyFixes(unittest.TestCase):
    def test_lower_sketch_disable_batch_emits_individual_entities(self):
        sk = {
            "id": "n1",
            "type": "sketch",
            "ref": {"datum": "front"},
            "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0},
                {"kind": "line", "x1": 0.05, "y1": 0.0, "x2": 0.05, "y2": 0.05},
                {"kind": "line", "x1": 0.05, "y1": 0.05, "x2": 0.0, "y2": 0.05},
                {"kind": "line", "x1": 0.0, "y1": 0.05, "x2": 0.0, "y2": 0.0},
            ],
        }
        ops_batched = lowering.lower_sketch(sk, disable_batch=False)
        self.assertTrue(any(op.tool == "add_sketch_entities" for op in ops_batched))
        ops_unbatched = lowering.lower_sketch(sk, disable_batch=True)
        self.assertFalse(any(op.tool == "add_sketch_entities" for op in ops_unbatched))
        self.assertEqual(sum(1 for op in ops_unbatched if op.tool == "add_sketch_entity"), 4)

    def test_thin_ir_mapper_skips_suppressed_features_and_records_list(self):
        sk_detail = {
            "plane": {"ref": "Front Plane", "offset": 0.0, "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
            "sketch": {
                "segments": [
                    {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.04, "y2": 0.0},
                    {"kind": "line", "x1": 0.04, "y1": 0.0, "x2": 0.04, "y2": 0.03},
                    {"kind": "line", "x1": 0.04, "y1": 0.03, "x2": 0.0, "y2": 0.03},
                    {"kind": "line", "x1": 0.0, "y1": 0.03, "x2": 0.0, "y2": 0.0},
                ]
            },
        }
        recipe = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", **sk_detail},
                {"name": "Boss-Extrude1", "type": "Extrusion", "extrude": {"operation": "boss", "end": "blind", "depth": 0.01}},
                {"name": "Chamfer7", "type": "Chamfer", "suppressed": True},
            ]
        }
        ir_block = thin_ir_mapper.build_auto_ir(recipe, read_sketch=lambda _: sk_detail, validate=lambda _: [])
        graph = ir_block.get("graph")
        self.assertIsNotNone(graph, ir_block)
        self.assertEqual(graph.get("skipped_suppressed_features"), ["Chamfer7 (Chamfer)"])


if __name__ == "__main__":
    unittest.main()
