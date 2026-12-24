"""Offline unit tests for v0.9.1 fixes:
1. resolver._analyze_assembly_payload fail-closed on budget_exceeded (no caching)
2. ir_schema + lowering conic_type / conic_rho on fillet & rebuild on mate
3. thin_ir_mapper _fillet_node conic_rho (direct + D3 fallback) & _linear_pattern_node
4. server.py add_mate rebuild & add_edge_feature conic_type/conic_rho forwarding
5. C# static checks (60s budgetMs, GetUpdateStamp, ClearComponentEntityCache, ActivateDoc3, c_transform)
"""

import json
import os
import sys
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "compiler", "solidworks"))
sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))

from pycompiler import ir_schema, lowering, resolver  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402
import server  # noqa: E402
import thin_ir_mapper  # noqa: E402


class _FakePort:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def execute(self, tool, params, state_version):
        self.calls += 1
        return {
            "status": "COMPLETED",
            "cadState": {"features": [json.dumps(self.payload)]},
        }


class TestV091BudgetFailClosed(unittest.TestCase):
    def test_budget_exceeded_raises_and_does_not_cache(self):
        port = _FakePort({
            "component": "Top-1",
            "budget_exceeded": True,
            "elapsed_ms": 60123,
            "face_count": 42,
            "faces": [],
        })
        cache = {}
        with self.assertRaises(FeatureError) as ctx:
            resolver._analyze_assembly_payload(port, 1, "faces", "Top-1", "m1", 0, cache=cache)
        self.assertEqual(ctx.exception.code, "ASSEMBLY_READ_BUDGET_EXCEEDED")
        self.assertIn("60123", str(ctx.exception))
        self.assertIn("face_count=42", str(ctx.exception))
        self.assertEqual(cache, {}, "Partial budget-exceeded payload must NOT be cached")
        self.assertEqual(port.calls, 1)

    def test_complete_payload_is_cached(self):
        port = _FakePort({
            "component": "Pin-1",
            "face_count": 1,
            "faces": [{"i": 0, "kind": "plane"}],
        })
        cache = {}
        p1 = resolver._analyze_assembly_payload(port, 1, "faces", "Pin-1", "m1", 0, cache=cache)
        p2 = resolver._analyze_assembly_payload(port, 1, "faces", "Pin-1", "m2", 1, cache=cache)
        self.assertEqual(p1, p2)
        self.assertEqual(port.calls, 1)


class TestV091SchemaAndLowering(unittest.TestCase):
    def _base_part_graph(self, extra_node):
        return {
            "schema": "mechdog-ir/1",
            "kind": "part",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.05},
                extra_node,
            ],
        }

    def test_fillet_conic_rho_valid_and_lowered(self):
        node = {
            "id": "f1", "type": "fillet", "radius": 0.005,
            "conic_type": 1, "conic_rho": 0.25,
            "edges": [{"near": [0.05, 0.0, 0.05]}],
        }
        self.assertEqual(ir_schema.validate(self._base_part_graph(node)), [])
        ops = lowering.lower_fillet(node, edge_indices=[2])
        self.assertEqual(ops[0].params["conic_type"], 1)
        self.assertAlmostEqual(ops[0].params["conic_rho"], 0.25)

    def test_fillet_conic_invalid_rejected(self):
        bad_rho = {
            "id": "f1", "type": "fillet", "radius": 0.005,
            "conic_type": 1, "conic_rho": 1.0,
            "edges": [{"near": [0.05, 0.0, 0.05]}],
        }
        errs = ir_schema.validate(self._base_part_graph(bad_rho))
        self.assertTrue(any("conic_rho" in e for e in errs), errs)

        missing_rho = {
            "id": "f1", "type": "fillet", "radius": 0.005,
            "conic_type": 1,
            "edges": [{"near": [0.05, 0.0, 0.05]}],
        }
        errs2 = ir_schema.validate(self._base_part_graph(missing_rho))
        self.assertTrue(any("conic_rho" in e for e in errs2), errs2)

        bad_type = {
            "id": "f1", "type": "fillet", "radius": 0.005,
            "conic_type": 4,
            "edges": [{"near": [0.05, 0.0, 0.05]}],
        }
        errs3 = ir_schema.validate(self._base_part_graph(bad_type))
        self.assertTrue(any("conic_type" in e for e in errs3), errs3)

    def test_fillet_curvature_continuous_allows_no_rho(self):
        node = {
            "id": "f1", "type": "fillet", "radius": 0.005,
            "conic_type": 3,
            "edges": [{"near": [0.05, 0.0, 0.05]}],
        }
        self.assertEqual(ir_schema.validate(self._base_part_graph(node)), [])

    def test_mate_rebuild_flag_valid_and_lowered(self):
        node = {
            "id": "m1", "type": "mate", "mate_type": "coincident", "rebuild": False,
            "sides": [
                {"component": "c1", "anchor": {"kind": "plane", "face_index": 0}},
                {"component": "c2", "anchor": {"kind": "plane", "face_index": 1}},
            ],
        }
        ops = lowering.lower_mate(node, [("A-1", "face", 0), ("B-1", "face", 1)])
        self.assertIs(ops[0].params.get("rebuild"), False)

        ops_default = lowering.lower_mate({k: v for k, v in node.items() if k != "rebuild"},
                                          [("A-1", "face", 0), ("B-1", "face", 1)])
        self.assertNotIn("rebuild", ops_default[0].params)


class TestV091ThinIrMapper(unittest.TestCase):
    def test_fillet_conic_direct_and_d3_fallback(self):
        feat_direct = {"name": "Fillet1"}
        blk_direct = {"radius": 0.01, "conic_type": 1, "conic_rho": 0.25, "edges": [{"mid": [0, 0, 0]}]}
        nd = thin_ir_mapper._fillet_node(feat_direct, blk_direct)
        self.assertEqual(nd["conic_type"], 1)
        self.assertAlmostEqual(nd["conic_rho"], 0.25)

        feat_d3 = {"name": "Fillet2", "dimensions": [{"name": "D3@Fillet2", "value_si": 0.35}]}
        blk_d3 = {"radius": 0.01, "conic_type": 1, "edges": [{"mid": [0, 0, 0]}]}
        nd2 = thin_ir_mapper._fillet_node(feat_d3, blk_d3)
        self.assertEqual(nd2["conic_type"], 1)
        self.assertAlmostEqual(nd2["conic_rho"], 0.35)

    def test_linear_pattern_node(self):
        feat = {"name": "LPattern1"}
        blk = {"count": 4, "spacing": 0.02, "direction": "x", "flip": True, "features": ["Boss-Extrude2"]}
        nd = thin_ir_mapper._linear_pattern_node(feat, blk, {"Boss-Extrude2": "n4"})
        self.assertEqual(nd, {
            "type": "linear_pattern",
            "feature": "n4",
            "direction": "x",
            "spacing": 0.02,
            "count": 4,
            "flip": True,
        })

    def test_linear_pattern_multi_seed_maps_features_list(self):
        feat = {"name": "LPattern2"}
        blk = {"count": 3, "spacing": 0.01, "direction": "y", "features": ["F1", "F2"]}
        nd = thin_ir_mapper._linear_pattern_node(feat, blk, {"F1": "n1", "F2": "n2"})
        self.assertEqual(nd["features"], ["n1", "n2"])
        self.assertNotIn("feature", nd)
        self.assertEqual(nd["direction"], "y")
        self.assertNotIn("flip", nd)


class TestV091ServerForwarding(unittest.TestCase):
    def test_add_mate_forwards_rebuild_false(self):
        with patch.object(server, "_call", return_value="OK") as mock_call:
            server.add_mate("coincident", "A-1", 0, "B-1", 1, rebuild=False)
        params = mock_call.call_args[0][1]
        self.assertIs(params["rebuild"], False)

    def test_add_edge_feature_forwards_conic(self):
        with patch.object(server, "_call", return_value="OK") as mock_call:
            server.add_edge_feature("fillet", 0.005, edge_indices="[0]", conic_type=1, conic_rho=0.25)
        params = mock_call.call_args[0][1]
        self.assertEqual(params["conic_type"], 1)
        self.assertAlmostEqual(params["conic_rho"], 0.25)


class TestV091CSharpStaticChecks(unittest.TestCase):
    def _read_svc(self, fname):
        path = os.path.join(REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", fname)
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_assembly_and_analyze_budget_60s(self):
        asm_src = self._read_svc("SolidWorksService.Assembly.cs")
        an_src = self._read_svc("SolidWorksService.Analyze.cs")
        core_src = self._read_svc("SolidWorksService.cs")
        self.assertIn("const long budgetMs = 60000;", asm_src)
        self.assertIn("(idx & 3) == 0", asm_src)
        self.assertIn("GetUpdateStamp()", asm_src)
        self.assertIn("ClearComponentEntityCache()", asm_src)
        self.assertIn("ActivateDoc3(asmTitle", asm_src)
        self.assertIn("c_transform=", asm_src)
        self.assertIn("d_transform=", asm_src)
        self.assertIn("const long budgetMs = 60000;", an_src)
        self.assertGreaterEqual(core_src.count("ClearComponentEntityCache()"), 2)


if __name__ == "__main__":
    unittest.main()
