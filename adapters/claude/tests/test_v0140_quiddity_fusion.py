"""Offline unit tests for v0.14.0: Phase 2 quiddity adapter + brep_25d fusion pipeline."""
from __future__ import annotations

import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", ".."))
_CAD_PLANNER = os.path.join(_REPO_ROOT, "cad-planner")
_PYCOMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _CAD_PLANNER, _PYCOMPILER_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from pycompiler import ir_schema  # noqa: E402
from step_reverse import corpus, quiddity_adapter  # noqa: E402


class QuiddityFusionV0140Tests(unittest.TestCase):
    def test_benchmark_corpus_has_6_schema_valid_parts(self):
        self.assertEqual(len(corpus.BENCHMARK_PARTS), 6)
        for part in corpus.BENCHMARK_PARTS:
            errs = ir_schema.validate(part["ir"])
            self.assertEqual(errs, [], f"{part['id']} IR invalid: {errs}")

    def test_turned_body_revolve_ir_validates_for_y_x_z_axes(self):
        for ax in ("y", "x", "z"):
            tb = {
                "axis": ax,
                "axis_point": [0.0, 32.5, 0.0] if ax == "y" else ([32.5, 0.0, 0.0] if ax == "x" else [0.0, 0.0, 32.5]),
                "od": 40.0,
                "length": 65.0,
                "bores": [{"diameter": 10.0, "span": [-32.5, 32.5]}],
            }
            steps = [
                {"axis": ax, "diameter": 20.0, "lo": 0.0, "hi": 30.0},
                {"axis": ax, "diameter": 40.0, "lo": 30.0, "hi": 45.0},
                {"axis": ax, "diameter": 30.0, "lo": 45.0, "hi": 65.0},
            ]
            nodes, warns = quiddity_adapter._build_turned_revolve_nodes(tb, steps)
            self.assertEqual(warns, [], f"axis={ax} warnings: {warns}")
            self.assertEqual(len(nodes), 2)
            self.assertEqual(nodes[1]["type"], "revolve")
            g = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": nodes}
            errs = ir_schema.validate(g)
            self.assertEqual(errs, [], f"axis={ax} IR errors: {errs}")

    def test_extract_fillet_groups_and_chamfers(self):
        fake_rec = {
            "fillets": [
                {"at": [-38.828, 23.828, 10.0], "radius": 4.0, "faces": [8], "side": "convex"},
                {"at": [38.828, 23.828, 10.0], "radius": 4.0, "faces": [9], "side": "convex"},
            ],
            "fillet_groups": [
                {"radius": 4.0, "faces": [8, 9], "fillet_count": 2},
            ],
            "chamfers": [
                {"leg1": 2.0, "leg2": 2.0, "angle": 45.0, "corner": [0.0, -25.0, 20.0], "at": [0.0, -24.0, 19.0]},
            ],
        }
        fnodes, cnodes = quiddity_adapter._extract_fillet_chamfer_nodes(fake_rec)
        self.assertEqual(len(fnodes), 1)
        self.assertEqual(len(fnodes[0]["edges"]), 2)
        self.assertAlmostEqual(fnodes[0]["radius"], 0.004)
        self.assertEqual(len(cnodes), 1)
        self.assertEqual(cnodes[0]["chamfer_type"], "distance_angle")
        self.assertAlmostEqual(cnodes[0]["distance"], 0.002)
        self.assertEqual(cnodes[0]["edges"][0]["near"], [0.0, -0.025, 0.02])

    def test_fuse_routes_revolve_and_prismatic_plus_modifiers(self):
        # Route 1: quiddity_revolve wins when turned_body is present
        q_rev = {
            "available": True,
            "revolve_nodes": [
                {"id": "q_sk_rev", "type": "sketch", "ref": {"datum": "front"}, "profile": []},
                {"id": "q_rev", "type": "revolve", "sketch": "q_sk_rev", "operation": "boss", "angle": 6.28318530718, "axis": {"x1": 0, "y1": 0, "x2": 0, "y2": 0.05}},
            ],
            "fillet_nodes": [],
            "chamfer_nodes": [],
            "feature_counts": {"turned_bodies": 1},
            "warnings": [],
        }
        f1 = quiddity_adapter.fuse_brep_and_quiddity("dummy.step", brep_25d_result={"status": "PARTIAL"}, quiddity_result=q_rev)
        self.assertEqual(f1["route"], "quiddity_revolve")
        self.assertEqual(f1["status"], "READY")

        # Route 2: brep_25d prismatic + quiddity fillet/chamfer modifiers
        brep_prism = {
            "status": "READY",
            "ir_draft": {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": [
                    {"id": "sk1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.08, "height": 0.05}]},
                    {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "blind", "depth": 0.02},
                ],
            },
            "warnings": [],
        }
        q_mods = {
            "available": True,
            "revolve_nodes": [],
            "fillet_nodes": [{"id": "qf1", "type": "fillet", "radius": 0.004, "edges": [{"near": [0.039, 0.024, 0.01], "snap_tol": 0.003}]}],
            "chamfer_nodes": [{"id": "qch1", "type": "chamfer", "chamfer_type": "distance_angle", "distance": 0.002, "angle": 0.785398163, "edges": [{"near": [0.0, -0.025, 0.02]}]}],
            "feature_counts": {"fillets": 1, "chamfers": 1},
            "warnings": [],
        }
        f2 = quiddity_adapter.fuse_brep_and_quiddity("dummy.step", brep_25d_result=brep_prism, quiddity_result=q_mods)
        self.assertEqual(f2["route"], "brep_25d_plus_quiddity")
        self.assertEqual(f2["modifiers_fused"], 2)
        self.assertEqual(f2["node_count"], 4)
        self.assertEqual(ir_schema.validate(f2["ir_draft"]), [])

        # Route 3: neither available -> UNSUPPORTED
        f3 = quiddity_adapter.fuse_brep_and_quiddity("dummy.step", brep_25d_result={}, quiddity_result={"available": False, "error": "missing"})
        self.assertEqual(f3["route"], "none")
        self.assertEqual(f3["status"], "UNSUPPORTED")


if __name__ == "__main__":
    unittest.main()
