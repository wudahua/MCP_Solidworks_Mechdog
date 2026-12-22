import json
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
import thin_ir_mapper  # noqa: E402
from pycompiler.compiler import compile_and_run  # noqa: E402


class TestV0916RevolveSurfacePaging(unittest.TestCase):
    def test_thin_ir_revolve_uses_authoritative_axis_with_multiple_construction_lines(self):
        sketch_node = {
            "id": "n1",
            "type": "sketch",
            "profile": [
                {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02, "construction": True},
                {"kind": "line", "x1": -0.01, "y1": 0.01, "x2": 0.01, "y2": 0.01, "construction": True},
                {"kind": "line", "x1": 0.005, "y1": 0.0, "x2": 0.005, "y2": 0.02},
            ],
        }
        # Authoritative axis from ReadRevolve resolves ambiguity even with 2 construction lines
        ax = thin_ir_mapper._revolve_axis(
            sketch_node,
            "Revolve1",
            revolve_block={"axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02}},
        )
        self.assertEqual(ax, {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02})

        # Authoritative external axis_ref
        ax_ref = thin_ir_mapper._revolve_axis(
            sketch_node,
            "Revolve1",
            revolve_block={"axis_ref": "Axis1"},
        )
        self.assertEqual(ax_ref, "Axis1")

        # Without authoritative axis, error reports candidate_axes
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._revolve_axis(sketch_node, "Revolve1")
        self.assertIn("candidate_axes=", str(ctx.exception))

    def test_revolve_axis_transforms_with_preceding_sketch_frame(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "right"},
                    # Custom frame rotated 90 deg vs native Right Plane frame
                    "frame": {"origin": [0, 0, 0], "xdir": [0, 1, 0], "ydir": [0, 0, 1]},
                    "profile": [
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02, "construction": True},
                        {"kind": "line", "x1": 0.005, "y1": 0.0, "x2": 0.005, "y2": 0.02},
                    ],
                },
                {
                    "id": "r1",
                    "type": "revolve",
                    "sketch": "s1",
                    "operation": "boss",
                    "angle": 6.283185,
                    "axis": {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02},
                },
            ],
        }
        seen_calls = []

        class FakePort:
            def get_state(self):
                return 0

            def execute(self, tool, params, state_version=0):
                seen_calls.append((tool, dict(params)))
                if tool == "create_sketch":
                    # Native SW Right Plane frame: xdir=[0,0,-1], ydir=[0,1,0]
                    return {
                        "status": "COMPLETED",
                        "stateVersion": state_version + 1,
                        "cadState": {"activeSketch": "Sketch1", "features": []},
                        "result_geometry": {"frame": {"origin": [0, 0, 0], "xdir": [0, 0, -1], "ydir": [0, 1, 0]}},
                    }
                return {
                    "status": "COMPLETED",
                    "stateVersion": state_version + 1,
                    "cadState": {"activeSketch": "Sketch1", "features": ["Revolve1"]},
                }

        res = compile_and_run(FakePort(), graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        line_call = [p for t, p in seen_calls if t == "add_sketch_entity"][0]
        rev_call = [p for t, p in seen_calls if t == "extrude_feature"][0]
        # Revolve axis must match the exact transformed coordinates of the construction line!
        self.assertAlmostEqual(rev_call["axis_x1"], line_call["x1"], places=6)
        self.assertAlmostEqual(rev_call["axis_y1"], line_call["y1"], places=6)
        self.assertAlmostEqual(rev_call["axis_x2"], line_call["x2"], places=6)
        self.assertAlmostEqual(rev_call["axis_y2"], line_call["y2"], places=6)

    def test_compare_parts_supports_surface_only_zero_solid_bodies(self):
        geo_feats = [
            "bodies=0", "surface_bodies=1", "faces=4", "edges=8", "vertices=5",
            "bbox_dx=0.05", "bbox_dy=0.02", "bbox_dz=0.01",
        ]
        mass_fail = {"status": "FAILED", "error": {"code": "ANALYSIS_FAILED", "message": "GetMassProperties2 returned null"}}

        def fake_call_raw(tool, params):
            if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                return {"status": "COMPLETED", "cadState": {"features": geo_feats}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return mass_fail
            return {"status": "COMPLETED", "cadState": {"features": []}}

        with (
            mock.patch.object(server, "_compare_references", return_value=({"title": "A"}, {"title": "B"})),
            mock.patch.object(
                server,
                "_read_compare_identity",
                side_effect=[{"title": "A", "path": "A.SLDPRT", "sha256": None}, {"title": "B", "path": "B.SLDPRT", "sha256": None}],
            ),
            mock.patch.object(server, "_assert_distinct_compare_documents"),
            mock.patch.object(server, "_call_raw", side_effect=fake_call_raw),
        ):
            out = server.compare_parts("A", "B")
        self.assertIn("verified_criteria=PASS_SURFACE_ONLY", out)
        self.assertIn("topology A=0-4-8-5 B=0-4-8-5 EXACT", out)


if __name__ == "__main__":
    unittest.main()
