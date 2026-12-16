"""v0.8.2 offline regression tests: prefer_plane, ReadFaces cache, static RCW, TryReadFillet, WinError 10054 resume."""
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if os.path.join(REPO_ROOT, "adapters", "claude") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))
if os.path.join(REPO_ROOT, "compiler", "solidworks") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "compiler", "solidworks"))

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import compiler, ir_schema  # noqa: E402


class TestV082LargePartAndFilletReader(unittest.TestCase):
    def test_prefer_plane_skips_resolve_face_on_plane(self):
        """When prefer_plane=True (graph or ref), offset sketch skips analyze_model(faces) completely."""
        calls = []

        class FakePort:
            def execute(self, tool, params, sv):
                calls.append((tool, params))
                return {"status": "COMPLETED", "cadState": {}}

        node = {
            "id": "n3",
            "type": "sketch",
            "ref": {"datum": "top", "offset": 0.05},
            "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
        }
        ops = compiler._plan_node(FakePort(), node, 1, {}, prefer_plane=True)
        self.assertEqual(calls, [])
        self.assertEqual(ops[0].tool, "add_reference_geometry")

        node_ref = {
            "id": "n4",
            "type": "sketch",
            "ref": {"datum": "right", "offset": 0.305, "prefer_plane": True},
            "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
        }
        ops2 = compiler._plan_node(FakePort(), node_ref, 1, {}, prefer_plane=False)
        self.assertEqual(calls, [])
        self.assertEqual(ops2[0].tool, "add_reference_geometry")

    def test_ir_schema_validates_prefer_plane_bool(self):
        good = {"units": "meters", "prefer_plane": True, "nodes": [{"id": "n1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.05}]}
        self.assertEqual(ir_schema.validate(good), [])
        bad = {"units": "meters", "prefer_plane": "yes", "nodes": [{"id": "n1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.05}]}
        self.assertTrue(any("prefer_plane" in e for e in ir_schema.validate(bad)))

    def test_thin_ir_mapper_maps_fillet_feature(self):
        features = {
            "features": [
                {
                    "name": "Fillet1",
                    "type": "Fillet",
                    "fillet": {
                        "radius": 0.002,
                        "propagate_tangent": False,
                        "edges": [{"mid": [0.01, 0.02, 0.03], "kind": "line", "length": 0.05}],
                    },
                }
            ]
        }
        self.assertTrue(thin_ir_mapper.has_auto_features(features))
        ir = thin_ir_mapper.build_auto_ir(features, lambda _n: {}, server._ir_validation_errors)
        self.assertEqual(ir["verification"]["status"], "unverified")
        n = ir["graph"]["nodes"][0]
        self.assertEqual(n["type"], "fillet")
        self.assertEqual(n["radius"], 0.002)
        self.assertIs(n["propagate_tangent"], False)

    def test_csharp_and_server_v082_contracts(self):
        sw_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.cs"
        )
        ana_cs = os.path.join(
            REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.Analyze.cs"
        )
        srv_py = os.path.join(REPO_ROOT, "adapters", "claude", "server.py")
        with open(sw_cs, "r", encoding="utf-8") as fh:
            sw_src = fh.read()
        with open(ana_cs, "r", encoding="utf-8") as fh:
            a_src = fh.read()
        with open(srv_py, "r", encoding="utf-8") as fh:
            s_src = fh.read()

        self.assertIn("private static ISldWorks _solidWorks;", sw_src)
        self.assertIn("TryReadFillet(feat, modelDoc, fj);", a_src)
        self.assertIn("def.GetFaces(0)", a_src)
        self.assertIn("_facesCacheKey", a_src)
        self.assertIn('"10054"', s_src)
        self.assertIn('"远程主机"', s_src)


if __name__ == "__main__":
    unittest.main()
