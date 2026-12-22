import os
import sys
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
from pycompiler.lowering import lower_sketch  # noqa: E402


class TestV0914SketchParametricDimension(unittest.TestCase):
    def test_lower_sketch_constraints_dimensions_and_fully_define(self):
        node = {
            "id": "s1",
            "type": "sketch",
            "ref": {"datum": "top"},
            "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}],
            "constraints": [{"type": "horizontal", "entity_index": 0}],
            "dimensions": [
                {"entity_index": 0, "value": 0.1},
                {"entity_index": 1, "entity_index2": 3, "value": 0.06, "label_offset_x": 0.01},
            ],
            "fully_define": True,
        }
        ops = lower_sketch(node)
        tools = [op.tool for op in ops]
        self.assertEqual(
            tools,
            [
                "create_sketch",
                "add_sketch_entity",
                "add_sketch_constraint",
                "add_dimension",
                "add_dimension",
                "add_sketch_constraint",
            ],
        )
        self.assertEqual(ops[2].params, {"constraint_type": "horizontal", "entity_index1": 0})
        self.assertEqual(ops[3].params, {"entity_index": 0, "value": 0.1})
        self.assertEqual(ops[4].params, {"entity_index": 1, "entity_index2": 3, "value": 0.06, "label_offset_x": 0.01})
        self.assertEqual(ops[5].params, {"constraint_type": "fully_define"})

    def test_lower_sketch_graph_level_auto_dimension_default_and_override(self):
        node = {
            "id": "s1",
            "type": "sketch",
            "ref": {"datum": "right"},
            "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.05}],
        }
        ops_auto = lower_sketch(node, auto_dimension_default=True)
        self.assertEqual(ops_auto[-1].tool, "add_sketch_constraint")
        self.assertEqual(ops_auto[-1].params, {"constraint_type": "auto_dimension"})

        node_opt_out = dict(node, auto_dimension=False)
        ops_off = lower_sketch(node_opt_out, auto_dimension_default=True)
        self.assertEqual([op.tool for op in ops_off], ["create_sketch", "add_sketch_entity"])

    def test_server_add_dimension_and_constraint_forward_entity_indices(self):
        with mock.patch.object(server, "_call", return_value="COMPLETED") as mcall:
            server.add_dimension(entity_index=2, entity_index2=4, value=0.025)
            tool, params = mcall.call_args[0]
            self.assertEqual(tool, "add_dimension")
            self.assertEqual(params["entity_index"], 2)
            self.assertEqual(params["entity_index2"], 4)
            self.assertEqual(params["value"], 0.025)

            server.add_sketch_constraint("fully_define")
            tool2, params2 = mcall.call_args[0]
            self.assertEqual(tool2, "add_sketch_constraint")
            self.assertEqual(params2["constraint_type"], "fully_define")

    def test_submit_feature_graph_sketch_mode_forwarding(self):
        base_graph = '{"schema_version":"0.8.0-mechdog-draft","units":"meters","nodes":[]}'
        with mock.patch.object(server, "_run_graph", return_value=("COMPLETED | IR built 0/0 nodes", True, 1)) as mrun:
            server.submit_feature_graph(base_graph, sketch_mode="fully_defined")
            g1 = mrun.call_args[0][0]
            self.assertTrue(g1.get("fully_define_sketches"))
            self.assertNotIn("auto_dimension_sketches", g1)

            server.submit_feature_graph(base_graph, sketch_mode="auto_dimension")
            g2 = mrun.call_args[0][0]
            self.assertTrue(g2.get("auto_dimension_sketches"))
            self.assertNotIn("fully_define_sketches", g2)

            server.submit_feature_graph(base_graph, sketch_mode="frozen")
            g3 = mrun.call_args[0][0]
            self.assertNotIn("fully_define_sketches", g3)
            self.assertNotIn("auto_dimension_sketches", g3)


if __name__ == "__main__":
    unittest.main()
