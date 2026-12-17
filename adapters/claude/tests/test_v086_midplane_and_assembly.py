"""v0.8.6 regression tests:
1. thin_ir_mapper backfills mid_plane depth from D1@<FeatureName> (never D1@Sketch16).
2. build_auto_ir preserves partial_nodes when IR validation fails.
3. A6: circle center fallback disambiguates dense threaded circles (25um apart) when closest is <1um.
4. A4r: line anchor matches by point-to-line distance + dir (arbitrary point on infinite line, not mid);
        swept_surface matches nearest non-planar face within 50mm.
"""
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_TESTS_DIR, _ADAPTER_DIR, _PYCOMPILER_PARENT):
    if p not in sys.path:
        sys.path.insert(0, p)

import thin_ir_mapper  # noqa: E402
from test_v084_assembly_mates import _FakeAssemblyPort  # noqa: E402
from pycompiler import ir_schema, resolver  # noqa: E402


class TestV086MidplaneAndAssembly(unittest.TestCase):
    def test_1_midplane_depth_backfill_ignores_sketch_d1(self):
        features = {
            "features": [
                {"name": "Sketch16", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {
                    "name": "Cut-Extrude7",
                    "type": "ICE",
                    "parent_sketch": "Sketch16",
                    "dimensions": [
                        {"name": "D1@Sketch16@Part1.Part", "value_si": 0.0058},
                        {"name": "D1@Cut-Extrude7@Part1.Part", "value_si": 0.1},
                    ],
                    "extrude": {"operation": "cut", "end": "mid_plane", "reversed": True},
                },
            ]
        }

        def read_sketch(name):
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {"segments": [{"kind": "arc/circle", "cx": 0, "cy": 0, "radius": 0.01}]},
            }

        graph = thin_ir_mapper.map_thin_graph(features, read_sketch)
        self.assertEqual(ir_schema.validate(graph), [])
        self.assertAlmostEqual(graph["nodes"][1]["depth"], 0.1)

    def test_2_build_auto_ir_preserves_partial_nodes_on_validation_failure(self):
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {
                    "name": "Boss-Extrude1",
                    "type": "Extrusion",
                    "parent_sketch": "Sketch1",
                    # Missing depth and no dimensions -> fails IR validation
                    "extrude": {"operation": "boss", "end": "mid_plane"},
                },
            ]
        }

        def read_sketch(name):
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {"segments": [{"kind": "arc/circle", "cx": 0, "cy": 0, "radius": 0.01}]},
            }

        ir_block = thin_ir_mapper.build_auto_ir(features, read_sketch, ir_schema.validate)
        self.assertEqual(ir_block["graph"], None)
        partial = (ir_block.get("verification") or {}).get("detail", {}).get("partial_nodes")
        self.assertIsInstance(partial, list)
        self.assertEqual(len(partial), 2)

    def test_3_a6_circle_center_disambiguates_25um_thread_pair(self):
        edges = {
            "nut-1": [
                {"i": 46, "kind": "circle", "mid": [0.003, 0, -0.006], "center": [0.0, 0.0, -0.006], "radius": 0.003, "axis": [0, 0, 1]},
                {"i": 47, "kind": "circle", "mid": [0.003, 0, -0.006025], "center": [0.0, 0.0, -0.006025], "radius": 0.003, "axis": [0, 0, 1]},
            ]
        }
        port = _FakeAssemblyPort(edges_by_comp=edges)
        kind, idx = resolver.resolve_component_entity_by_anchor(
            port, 0, "nut-1",
            {"kind": "circle", "near": [0.0, 0.0, -0.006], "radius": 0.003, "dir": [0, 0, 1]},
        )
        self.assertEqual((kind, idx), ("edge", 46))

    def test_4_a4r_line_point_to_line_and_swept_surface(self):
        edges = {
            "arm-1": [
                {"i": 12, "kind": "line", "mid": [0.05, 0.0, 0.0], "start": [0.0, 0.0, 0.0], "end": [0.1, 0.0, 0.0]},
            ]
        }
        faces = {
            "arm-1": [
                {"i": 9, "kind": "bspline", "planar": False, "point": [0.02, 0.0, 0.0]},
            ]
        }
        port = _FakeAssemblyPort(faces_by_comp=faces, edges_by_comp=edges)
        # Anchor at arbitrary point [0.0, 0.0, 0.0] (endpoint, 50mm away from mid [0.05, 0, 0])
        lk, li = resolver.resolve_component_entity_by_anchor(
            port, 0, "arm-1",
            {"kind": "line", "near": [0.0, 0.0, 0.0], "dir": [1.0, 0.0, 0.0]},
        )
        self.assertEqual((lk, li), ("edge", 12))
        # swept_surface anchor 20mm from representative point
        fk, fi = resolver.resolve_component_entity_by_anchor(
            port, 0, "arm-1",
            {"kind": "swept_surface", "near": [0.0, 0.0, 0.0]},
        )
        self.assertEqual((fk, fi), ("face", 9))


if __name__ == "__main__":
    unittest.main()
