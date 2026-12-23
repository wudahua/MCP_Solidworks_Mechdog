"""v0.8.9 regression tests:
1. thin_ir_mapper two-pass forward lookup for shared/instanced `<N>` sketches appearing AFTER Cut-Extrude2.
2. offset_from_surface end-to-end: thin_ir_mapper -> ir_schema -> lowering.
3. SolidWorksService.Analyze.cs BuildFeatureMap contains 90s soft budget guard and created_faces.area + truncation flag.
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


class TestV089FeatureMapAndAutoIR(unittest.TestCase):
    def test_1_forward_referenced_shared_sketch_with_instance_suffix(self):
        # Simulates wheel03 / Wheel where Cut-Extrude2 (index 1) precedes Sketch3<3> (index 2).
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {
                    "name": "Boss-Extrude1",
                    "type": "Extrusion",
                    "parent_sketch": "Sketch1",
                    "extrude": {"operation": "boss", "end": "blind", "depth": 0.02},
                },
                {
                    "name": "Cut-Extrude2",
                    "type": "Cut",
                    "parent_sketch": "Sketch3<3>",
                    "extrude": {"operation": "cut", "end": "through_all", "reversed": False},
                },
                {"name": "Sketch3<3>", "type": "ProfileFeature", "sketch": {"segments": 1}},
            ]
        }

        def read_sketch(name):
            r = 0.01 if name == "Sketch1" else 0.004
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {"segments": [{"kind": "arc/circle", "cx": 0, "cy": 0, "radius": r}]},
            }

        graph = thin_ir_mapper.map_thin_graph(features, read_sketch)
        self.assertEqual(ir_schema.validate(graph), [])
        self.assertEqual([n["type"] for n in graph["nodes"]], ["sketch", "extrude", "sketch", "extrude"])
        self.assertAlmostEqual(graph["nodes"][2]["profile"][0]["diameter"], 0.008)

    def test_2_offset_from_surface_mapper_schema_lowering(self):
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {
                    "name": "Cut-Extrude11",
                    "type": "Cut",
                    "parent_sketch": "Sketch1",
                    "extrude": {
                        "operation": "cut",
                        "end": "offset_from_surface",
                        "offset_distance": 0.012,
                        "up_to_face": {"near": [0.1, 0.0, 0.0], "normal": [1.0, 0.0, 0.0]},
                        "reversed": True,
                    },
                },
            ]
        }

        def read_sketch(name):
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {"segments": [{"kind": "arc/circle", "cx": 0, "cy": 0, "radius": 0.005}]},
            }

        graph = thin_ir_mapper.map_thin_graph(features, read_sketch)
        self.assertEqual(ir_schema.validate(graph), [])
        ext = graph["nodes"][1]
        self.assertEqual(ext["end"], "offset_from_surface")
        self.assertAlmostEqual(ext["offset_distance"], 0.012)
        ops = lowering.lower_extrude(ext, up_to_face_index=7)
        self.assertEqual(ops[0].params["up_to_face_index"], 7)
        self.assertIs(ops[0].params["offset_from_surface"], True)
        self.assertAlmostEqual(ops[0].params["depth"], 0.012)

    def test_3_feature_map_budget_and_created_faces_area_contract(self):
        cs_path = os.path.join(
            _REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
        )
        with open(cs_path, encoding="utf-8") as fh:
            src = fh.read()
        for token in ("budget_exceeded", "next_offset", "created_faces_truncated", 'fj["area"] = Math.Round(ff.GetArea(), Math.Max(9, _analysisPrecision))'):
            self.assertIn(token, src)


if __name__ == "__main__":
    unittest.main()
