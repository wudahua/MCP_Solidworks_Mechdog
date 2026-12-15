"""Offline regression tests for Phase 6 (v0.4.0):
- revolve_type (mid_plane / two_direction + angle2) IR validation and lowering
- sweep thin wall (thin / thin_thickness / thin_type) IR validation and lowering
- create_component_pattern, delete_feature, sheet_metal_feature (miter_flange/closed_corner/convert_to_sheet_metal),
  surface_finish_feature (split_body), and set_part_material (density_override) parameter forwarding
"""
import math
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
for _p in (_ADAPTER_DIR, os.path.join(_REPO_ROOT, "compiler", "solidworks")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from pycompiler import ir_schema, lowering  # noqa: E402


class TestPhase6(unittest.TestCase):
    def test_revolve_mid_plane_and_two_direction_schema_and_lowering(self):
        base_sketch = {
            "id": "s1",
            "type": "sketch",
            "ref": {"datum": "front"},
            "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.05, "construction": True},
                {"kind": "circle", "cx": 0.02, "cy": 0.025, "diameter": 0.01},
            ],
        }
        rev_mid = {
            "id": "r1",
            "type": "revolve",
            "sketch": "s1",
            "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.05},
            "angle": math.pi / 2.0,
            "revolve_type": "mid_plane",
        }
        g_mid = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": [base_sketch, rev_mid]}
        self.assertEqual(ir_schema.validate(g_mid), [])
        ops_mid = lowering.lower_revolve(rev_mid)
        self.assertEqual(ops_mid[0].params["revolve_type"], "mid_plane")
        self.assertAlmostEqual(ops_mid[0].params["angle"], 90.0, places=4)

        rev_two = dict(rev_mid, revolve_type="two_direction", angle2=math.pi / 3.0)
        g_two = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": [base_sketch, rev_two]}
        self.assertEqual(ir_schema.validate(g_two), [])
        ops_two = lowering.lower_revolve(rev_two)
        self.assertEqual(ops_two[0].params["revolve_type"], "two_direction")
        self.assertAlmostEqual(ops_two[0].params["angle2"], 60.0, places=4)

        # Missing angle2 on two_direction fails validation
        rev_bad = dict(rev_mid, revolve_type="two_direction")
        errs = ir_schema.validate({"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": [base_sketch, rev_bad]})
        self.assertTrue(any("angle2" in e for e in errs))

    def test_sweep_thin_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "path1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0}],
                },
                {
                    "id": "prof1",
                    "type": "sketch",
                    "ref": {"datum": "right"},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}],
                },
                {
                    "id": "sw1",
                    "type": "sweep",
                    "sketch": "prof1",
                    "path": "path1",
                    "thin": True,
                    "thin_type": "one_direction",
                    "thin_thickness": 0.002,
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_sweep(graph["nodes"][2])
        self.assertTrue(ops[0].params["thin"])
        self.assertEqual(ops[0].params["thin_type"], "one_direction")
        self.assertAlmostEqual(ops[0].params["thin_thickness"], 0.002)

    def test_adapter_forwarding_for_phase6_tools(self):
        captured = []
        orig = server._call
        server._call = lambda tool, params: captured.append((tool, dict(params))) or "COMPLETED"
        try:
            server.create_component_pattern(
                pattern_type="linear", component_names='["Bolt-1"]', direction="X", spacing=0.05, count=4, skip_instances="[2]"
            )
            server.delete_feature("Fillet3", delete_absorbed=True, delete_children=False)
            server.surface_finish_feature(operation="split_body", tool_names='["Front Plane"]', consume_cut_bodies=True)
            server.set_part_material(density_override=7850.0)
            server.sheet_metal_feature(feature_type="convert_to_sheet_metal", fixed_face_index=2, bend_edge_indices="[4,5]", thickness=0.002)
        finally:
            server._call = orig

        self.assertEqual(captured[0][0], "create_component_pattern")
        self.assertEqual(captured[0][1]["count"], 4)
        self.assertEqual(captured[0][1]["skip_instances"], "[2]")
        self.assertEqual(captured[1], ("delete_feature", {"feature_name": "Fillet3", "delete_absorbed": True, "delete_children": False}))
        self.assertEqual(captured[2], ("surface_finish_feature", {"operation": "split_body", "tool_names": '["Front Plane"]', "consume_cut_bodies": True}))
        self.assertEqual(captured[3][1]["density_override"], 7850.0)
        self.assertEqual(captured[4][1]["feature_type"], "convert_to_sheet_metal")
        self.assertEqual(captured[4][1]["fixed_face_index"], 2)
        self.assertEqual(captured[4][1]["bend_edge_indices"], "[4,5]")


if __name__ == "__main__":
    unittest.main()
