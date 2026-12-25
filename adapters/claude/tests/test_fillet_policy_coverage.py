"""Offline unit tests for Commit 4: fillet_policy ('legacy'|'strict'|'verified') and coverage state mapping."""
from __future__ import annotations

import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compiler, ir_schema  # noqa: E402


class _FilletMockPort:
    def __init__(self, responses=None):
        self.sv = 1
        self.calls = []
        self.responses = list(responses or [])

    def get_state(self):
        return self.sv

    def execute(self, tool, params, sv):
        self.calls.append((tool, dict(params)))
        if self.responses:
            r = self.responses.pop(0)
            if callable(r):
                r = r(tool, params, self.sv)
            if isinstance(r.get("stateVersion"), int):
                self.sv = r["stateVersion"]
            return r
        self.sv += 1
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"stateVersion": self.sv, "activeDocument": "Part", "features": [f"Feat_{self.sv}"]},
        }


class TestFilletPolicyCoverage(unittest.TestCase):
    def test_schema_validation_and_crosscad_default_verified(self):
        ir_ext = {
            "schema_version": "crosscad-ir/1.0",
            "nodes": [
                {"id": "f1", "type": "fillet", "radius": 0.01, "edges": [{"near": [0, 0, 0]}]},
            ],
        }
        norm = ir_schema.normalize_crosscad_ir(ir_ext)
        self.assertEqual(norm["fillet_policy"], "verified")
        self.assertEqual(ir_schema.validate(ir_ext), [])

        bad = dict(ir_ext, fillet_policy="magic")
        self.assertTrue(any("fillet_policy" in e for e in ir_schema.validate(bad)))

        bad_node = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "f1", "type": "fillet", "fillet_policy": "invalid", "radius": 0.01, "edges": [{"near": [0, 0, 0]}]},
            ],
        }
        self.assertTrue(any("fillet_policy" in e for e in ir_schema.validate(bad_node)))

    def test_strict_forces_propagate_false_and_sends_rich_anchors(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "fillet_policy": "strict",
            "nodes": [
                {
                    "id": "f1", "type": "fillet", "radius": 0.01, "propagate_tangent": True,
                    "edges": [{
                        "near": [0.1, 0.2, 0.3],
                        "kind": "line",
                        "length": 0.5,
                        "dir": [0.0, 1.0, 0.0],
                        "adjacent_normals": [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0]],
                    }],
                },
                {
                    "id": "f2", "type": "fillet", "radius": 0.01,
                    "edges": [{"near": [0.4, 0.5, 0.6]}],
                },
            ],
        }
        port = _FilletMockPort()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        tool, params = port.calls[0]
        self.assertEqual(tool, "add_edge_feature")
        self.assertFalse(params["propagate_tangent"])
        self.assertEqual(params["fillet_policy"], "strict")
        edges = json.loads(params["edges_json"])
        self.assertEqual(edges[0]["kind"], "line")
        self.assertEqual(edges[0]["dir"], [0.0, 1.0, 0.0])
        watch = json.loads(params["watch_targets_json"])
        self.assertEqual(watch[0]["id"], "f2")

    def test_verified_maps_absorbed_already_applied_and_fallback(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "fillet_policy": "verified",
            "nodes": [
                {"id": "n109", "type": "fillet", "radius": 0.01, "edges": [{"near": [0.1, 0.0, 0.0]}]},
                {"id": "n116", "type": "fillet", "radius": 0.01, "edges": [{"near": [0.2, 0.0, 0.0]}]},
                {"id": "n117", "type": "fillet", "radius": 0.01, "edges": [{"near": [0.3, 0.0, 0.0]}]},
            ],
        }
        port = _FilletMockPort(responses=[
            {
                "status": "COMPLETED",
                "stateVersion": 2,
                "cadState": {"features": ["圆角53"]},
                "result_geometry": {
                    "fillet_execution_mode": "FALLBACK_NO_PROPAGATE",
                    "fillet_audit": {"radius": 0.01, "propagate_tangent": False},
                },
            },
            {
                "status": "COMPLETED",
                "stateVersion": 2,
                "cadState": {"features": []},
                "result_geometry": {
                    "fillet_outcome": "COVERED_BY_PRIOR_FILLET",
                    "covering_features": ["圆角53"],
                },
            },
            {
                "status": "COMPLETED",
                "stateVersion": 2,
                "cadState": {"features": []},
                "result_geometry": {
                    "fillet_outcome": "COVERED_BY_PRIOR_FILLET",
                    "covering_features": ["圆角_外部已有"],
                },
            },
        ])
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.summary())
        self.assertEqual(res.nodes_completed, 3)
        self.assertEqual(res.node_log[0]["status"], "COMPLETED")
        self.assertEqual(res.node_log[0]["fillet_execution_mode"], "FALLBACK_NO_PROPAGATE")
        self.assertEqual(res.node_log[1]["status"], "ABSORBED")
        self.assertEqual(res.node_log[1]["absorbed_by"], "n109")
        self.assertEqual(res.node_log[2]["status"], "ALREADY_APPLIED")
        self.assertEqual(res.node_log[2]["covering_features"], ["圆角_外部已有"])

    def test_fillet_error_codes_map_to_specific_node_statuses(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "fillet_policy": "verified",
            "nodes": [{"id": "f1", "type": "fillet", "radius": 0.01, "edges": [{"near": [0, 0, 0]}]}],
        }
        for err_code, want_status in (
            ("AMBIGUOUS", "AMBIGUOUS"),
            ("EDGE_NOT_FOUND", "EDGE_NOT_FOUND"),
            ("FEATURE_CREATION_FAILED", "FAILED"),
        ):
            port = _FilletMockPort(responses=[{
                "status": "FAILED",
                "stateVersion": 1,
                "error": {"code": err_code, "message": "mock fail"},
            }])
            res = compiler.compile_and_run(port, graph)
            self.assertEqual(res.status, "FAILED")
            self.assertEqual(res.node_log[0]["status"], want_status)


if __name__ == "__main__":
    unittest.main()
