"""v0.8.7 regression tests:
1. thin_ir_mapper preserves fillet.keep_features=False and chamfer.propagate_tangent=False / keep_features=True.
2. lowering forwards keep_features (fillet/chamfer) and propagate_tangent (chamfer).
3. ir_schema validates boolean types for fillet.keep_features and chamfer.propagate_tangent / keep_features.
"""
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if p not in sys.path:
        sys.path.insert(0, p)

import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema, lowering  # noqa: E402


class TestV087FilletChamferOptions(unittest.TestCase):
    def test_1_thin_ir_mapper_and_lowering_passthrough(self):
        f_node = thin_ir_mapper._fillet_node(
            {"name": "Fillet1"},
            {"radius": 0.005, "propagate_tangent": False, "keep_features": False, "edges": [{"mid": [0, 0, 0]}]},
        )
        self.assertIs(f_node["propagate_tangent"], False)
        self.assertIs(f_node["keep_features"], False)
        f_ops = lowering.lower_fillet(f_node, edge_indices=[0])
        self.assertIs(f_ops[0].params["propagate_tangent"], False)
        self.assertIs(f_ops[0].params["keep_features"], False)

        c_node = thin_ir_mapper._chamfer_node(
            {"name": "Chamfer1"},
            {"chamfer_type": "distance_angle", "distance": 0.003, "angle": 0.7854,
             "propagate_tangent": False, "keep_features": True, "edges": [{"mid": [0, 0, 0]}]},
        )
        self.assertIs(c_node["propagate_tangent"], False)
        self.assertIs(c_node["keep_features"], True)
        c_ops = lowering.lower_chamfer(c_node, edge_indices=[0])
        self.assertIs(c_ops[0].params["propagate_tangent"], False)
        self.assertIs(c_ops[0].params["keep_features"], True)

    def test_2_ir_schema_rejects_non_bool_flags(self):
        bad = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "fillet", "radius": 0.005, "select_all_edges": True, "keep_features": "yes"},
                {"id": "n2", "type": "chamfer", "distance": 0.002, "select_all_edges": True, "propagate_tangent": 1, "keep_features": 0},
            ],
        }
        errs = ir_schema.validate(bad)
        self.assertTrue(any("keep_features" in e for e in errs), errs)
        self.assertTrue(any("propagate_tangent" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
