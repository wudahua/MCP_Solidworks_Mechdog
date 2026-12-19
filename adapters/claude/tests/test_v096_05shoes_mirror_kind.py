"""Offline unit tests for v0.9.6:
1. mirror body_pattern (bodies: [0]) validation & lowering & thin_ir_mapper
2. lower_mate forwards *_expected_kind for direct face_index/edge_index anchors
3. C# static checks for through_all_both fallback, body mirror, CheckEntityExpectedKind
"""

import json
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "compiler", "solidworks"))
sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))

from pycompiler import ir_schema, lowering  # noqa: E402
import thin_ir_mapper  # noqa: E402


class TestV096MirrorAndMateKind(unittest.TestCase):
    def test_mirror_bodies_valid_and_lowered(self):
        nd = {"id": "m1", "type": "mirror", "plane": {"datum": "front"}, "bodies": [0]}
        graph = {
            "schema_version": "1.0",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.1},
                nd,
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_mirror(nd, [])
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].params["pattern_type"], "mirror")
        self.assertEqual(ops[0].params["bodies_json"], "[0]")
        self.assertNotIn("features_json", ops[0].params)

    def test_mirror_bodies_and_features_mutually_exclusive(self):
        nd = {"id": "m1", "type": "mirror", "plane": {"datum": "front"}, "bodies": [0], "features": ["b1"]}
        graph = {
            "schema_version": "1.0",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.1},
                nd,
            ],
        }
        errs = ir_schema.validate(graph)
        self.assertTrue(any("mutually exclusive" in e for e in errs), errs)

    def test_thin_ir_mirror_bodies(self):
        nd = thin_ir_mapper._mirror_node({"name": "Mirror1"}, {"plane": "Front Plane", "mirror_bodies": True, "body_count": 1}, {})
        self.assertEqual(nd, {"type": "mirror", "plane": {"datum": "front"}, "bodies": [0]})

    def test_lower_mate_forwards_expected_kind(self):
        node = {
            "id": "m1", "type": "mate", "mate_type": "concentric",
            "sides": [
                {"component": "c1", "anchor": {"kind": "cylinder", "face_index": 24}},
                {"component": "c2", "anchor": {"kind": "circle", "edge_index": 217}},
            ],
        }
        ops = lowering.lower_mate(node, [("A-1", "face", 24), ("B-1", "edge", 217)])
        self.assertEqual(ops[0].params["a_expected_kind"], "cylinder")
        self.assertEqual(ops[0].params["b_expected_kind"], "circle")

    def test_csharp_static_checks(self):
        svc = os.path.join(REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services")
        with open(os.path.join(svc, "SolidWorksService.Features.cs"), encoding="utf-8") as fh:
            fsrc = fh.read()
        with open(os.path.join(svc, "SolidWorksService.Analyze.cs"), encoding="utf-8") as fh:
            asrc = fh.read()
        with open(os.path.join(svc, "SolidWorksService.Assembly.cs"), encoding="utf-8") as fh:
            asmsrc = fh.read()
        self.assertIn("through_all_both fallback", fsrc)
        self.assertIn("InsertMirrorFeature2(hasBodyArray, geometryPattern, hasBodyArray", fsrc)
        self.assertIn("SelectSolidBodiesForPattern(modelDoc, patternBodiesJson, 256", fsrc)
        self.assertIn("IMirrorSolidFeatureData", asrc)
        self.assertIn("CheckEntityExpectedKind", asmsrc)
        self.assertIn("ENTITY_KIND_MISMATCH", asmsrc)


if __name__ == "__main__":
    unittest.main()
