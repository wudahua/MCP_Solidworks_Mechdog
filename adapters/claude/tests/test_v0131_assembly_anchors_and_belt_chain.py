"""Offline unit tests for v0.13.1: @assembly geometric anchors and native Belt/Chain IR + tool."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", ".."))
_PYCOMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _PYCOMPILER_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from pycompiler import ir_schema, lowering, resolver  # noqa: E402
from pycompiler.errors import FeatureError  # noqa: E402
import server  # noqa: E402


def _base_asm_graph(extra_nodes):
    return {
        "schema_version": "0.8.0",
        "units": "meters",
        "nodes": [
            {
                "id": "c1",
                "type": "component",
                "source": {"path": "pulley.SLDPRT"},
                "fixed": True,
                "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0, 1.0],
            },
            {
                "id": "c2",
                "type": "component",
                "source": {"path": "pulley.SLDPRT"},
                "fixed": False,
                "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.0, 0.0, 1.0],
            },
        ] + extra_nodes,
    }


class AssemblyAnchorsV0131Tests(unittest.TestCase):
    def test_validate_accepts_assembly_plane_and_circle_anchors(self):
        g = _base_asm_graph([
            {
                "id": "m1",
                "type": "mate",
                "mate_type": "coincident",
                "sides": [
                    {"component": "c2", "anchor": {"kind": "plane", "near": [0.0, 0.0, 0.0], "dir": [0, 0, 1]}},
                    {"component": "@assembly", "anchor": {"kind": "plane", "near": [0.05, 0.02, 0.0], "dir": [0, 0, 1]}},
                ],
            },
            {
                "id": "m2",
                "type": "mate",
                "mate_type": "coincident",
                "sides": [
                    {"component": "c2", "anchor": {"kind": "origin"}},
                    {"component": "@assembly", "anchor": {"kind": "circle", "near": [0.0, 0.0, 0.0]}},
                ],
            },
        ])
        errs = ir_schema.validate(g)
        self.assertEqual(errs, [], f"Unexpected errors: {errs}")

    def test_validate_rejects_assembly_raw_face_index(self):
        g = _base_asm_graph([
            {
                "id": "m1",
                "type": "mate",
                "mate_type": "coincident",
                "sides": [
                    {"component": "c2", "anchor": {"kind": "plane", "face_index": 0}},
                    {"component": "@assembly", "anchor": {"kind": "plane", "face_index": 0}},
                ],
            },
        ])
        errs = ir_schema.validate(g)
        self.assertTrue(any("does not support raw face_index/edge_index" in e for e in errs), errs)

    def test_resolver_maps_assembly_plane_to_canonical_datum(self):
        self.assertEqual(
            resolver.resolve_component_entity_by_anchor(
                None, 0, "@assembly", {"kind": "plane", "near": [0.02, 0.03, 0.0], "dir": [0, 0, 1]}, node_id="m1"
            ),
            ("datum_plane", 0),
        )
        self.assertEqual(
            resolver.resolve_component_entity_by_anchor(
                None, 0, "@assembly", {"kind": "plane", "near": [0.0, 0.0, 0.0], "dir": [0, 1, 0]}, node_id="m2"
            ),
            ("datum_plane", 1),
        )
        self.assertEqual(
            resolver.resolve_component_entity_by_anchor(
                None, 0, "@assembly", {"kind": "plane", "near": [0.0, 0.05, 0.01]}, node_id="m3"
            ),
            ("datum_plane", 2),
        )

    def test_resolver_assembly_plane_ambiguous_at_origin_without_dir(self):
        with self.assertRaises(FeatureError) as ctx:
            resolver.resolve_component_entity_by_anchor(
                None, 0, "@assembly", {"kind": "plane", "near": [0.0, 0.0, 0.0]}, node_id="m4"
            )
        self.assertEqual(ctx.exception.code, "REFERENCE_AMBIGUOUS")

    def test_resolver_assembly_circle_at_origin_and_off_origin(self):
        self.assertEqual(
            resolver.resolve_component_entity_by_anchor(
                None, 0, "@assembly", {"kind": "circle", "near": [0.0, 0.0, 0.0]}, node_id="m5"
            ),
            ("origin", 0),
        )
        with self.assertRaises(FeatureError) as ctx:
            resolver.resolve_component_entity_by_anchor(
                None, 0, "@assembly", {"kind": "circle", "near": [0.05, 0.0, 0.0]}, node_id="m6"
            )
        self.assertEqual(ctx.exception.code, "REFERENCE_UNRESOLVED")
        self.assertIn("<root_node_id>/<child_name>", ctx.exception.message)


class BeltChainV0131Tests(unittest.TestCase):
    def test_validate_belt_chain_valid_and_invalid(self):
        g = _base_asm_graph([
            {
                "id": "b1",
                "type": "belt_chain",
                "pulleys": [
                    {"component": "c1", "anchor": {"kind": "cylinder", "face_index": 0}, "flip": False},
                    {"component": "c2", "anchor": {"kind": "cylinder", "near": [0.02, 0.0, 0.0]}, "flip": True},
                ],
                "use_belt_thickness": True,
                "belt_thickness": 0.003,
                "engage_belt": True,
            }
        ])
        self.assertEqual(ir_schema.validate(g), [])

        g_bad = _base_asm_graph([
            {
                "id": "b_bad",
                "type": "belt_chain",
                "pulleys": [{"component": "c1", "anchor": {"kind": "cylinder", "face_index": 0}}],
                "belt_thickness": -0.001,
            }
        ])
        errs = ir_schema.validate(g_bad)
        self.assertTrue(any(">= 2" in e for e in errs), errs)
        self.assertTrue(any("belt_thickness" in e for e in errs), errs)

    def test_lower_belt_chain_and_server_tool(self):
        ops = lowering.lower_belt_chain(
            {
                "id": "b1",
                "type": "belt_chain",
                "use_belt_thickness": True,
                "belt_thickness": 0.004,
                "driving_length": True,
                "belt_length": 0.35,
                "engage_belt": True,
                "create_belt_part": False,
            },
            [("pulley-1", "face", 1, False), ("pulley-2", "face", 1, True)],
        )
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "create_belt_chain")
        pulleys = json.loads(ops[0].params["pulleys_json"])
        self.assertEqual(len(pulleys), 2)
        self.assertEqual(pulleys[1]["flip"], True)
        self.assertAlmostEqual(ops[0].params["belt_thickness"], 0.004)
        self.assertAlmostEqual(ops[0].params["belt_length"], 0.35)

        captured = {}

        def fake_call(tool, params):
            captured["tool"] = tool
            captured["params"] = params
            return "OK"

        with patch.object(server, "_call", side_effect=fake_call):
            res = server.create_belt_chain(
                pulleys_json=json.dumps(pulleys),
                use_belt_thickness=True,
                belt_thickness=0.004,
                engage_belt=True,
            )
        self.assertEqual(res, "OK")
        self.assertEqual(captured["tool"], "create_belt_chain")
        self.assertEqual(captured["params"]["belt_thickness"], 0.004)


if __name__ == "__main__":
    unittest.main()
