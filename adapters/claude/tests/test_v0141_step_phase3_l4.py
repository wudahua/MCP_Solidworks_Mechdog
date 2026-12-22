"""Offline unit tests for v0.14.1: Phase 3 pure-quiddity prismatic IR, L4 pipeline & Gate E revolve angle."""
from __future__ import annotations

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
from step_reverse import quiddity_adapter, verifier  # noqa: E402


class StepPhase3V0141Tests(unittest.TestCase):
    def test_prismatic_ir_synthesis_with_slots_pockets_holes_fillets_chamfers(self):
        fake_rec = {
            "plates": [],
            "step_levels": [],
            "slots": [
                {"body_key": [-60, -30, 0, 60, 30, 10, 0, 0], "long_axis": "x", "width_axis": "y",
                 "lo": -27.0, "hi": 27.0, "width": 14.0, "w_center": 0.0, "d_lo": 0.0, "d_hi": 10.0, "end_radius": 7.0},
            ],
            "pockets": [
                {"body_key": [-60, -30, 0, 60, 30, 10, 0, 0], "long_axis": "x", "width_axis": "y",
                 "lo": -15.0, "hi": 15.0, "width": 10.0, "w_center": 15.0, "d_lo": 5.0, "d_hi": 10.0},
            ],
            "holes": [
                {"axis": [0.0, 0.0, -1.0], "location": [45.0, 0.0, 10.0], "diameter": 10.0, "depth": 10.0, "bottom": "through"},
                {"axis": [1.0, 0.0, 0.0], "location": [-60.0, 0.0, 5.0], "diameter": 4.0, "depth": 120.0, "bottom": "through"},
            ],
            "fillets": [{"at": [58.0, 28.0, 5.0], "radius": 2.0, "faces": [1], "side": "convex"}],
            "fillet_groups": [{"radius": 2.0, "faces": [1], "fillet_count": 1}],
            "chamfers": [{"leg1": 1.5, "leg2": 1.5, "angle": 45.0, "corner": [0.0, -30.0, 10.0]}],
        }
        fnodes, cnodes = quiddity_adapter._extract_fillet_chamfer_nodes(fake_rec)
        nodes, warns = quiddity_adapter._build_prismatic_ir_nodes(fake_rec, fnodes, cnodes)
        self.assertEqual(warns, [])
        g = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": nodes}
        errs = ir_schema.validate(g)
        self.assertEqual(errs, [], f"Invalid synthesized IR: {errs}")
        types = [n["type"] for n in nodes]
        self.assertIn("fillet", types)
        self.assertIn("chamfer", types)
        self.assertEqual(types.count("extrude"), 5)  # 1 base + 1 slot + 1 pocket + 2 holes

    def test_fuse_falls_back_to_quiddity_prismatic_without_brep_25d(self):
        q_res = {
            "available": True,
            "revolve_nodes": [],
            "prismatic_nodes": [
                {"id": "qsk1", "type": "sketch", "ref": {"datum": "front"}, "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.08, "height": 0.05}]},
                {"id": "qb1", "type": "extrude", "sketch": "qsk1", "operation": "boss", "end": "mid_plane", "depth": 0.02},
            ],
            "fillet_nodes": [],
            "chamfer_nodes": [],
            "feature_counts": {"holes": 0},
            "warnings": [],
        }
        fused = quiddity_adapter.fuse_brep_and_quiddity("dummy.step", brep_25d_result=None, quiddity_result=q_res)
        self.assertEqual(fused["route"], "quiddity_prismatic")
        self.assertEqual(fused["status"], "READY")
        self.assertEqual(fused["node_count"], 2)

    def test_gate_e_perturbs_full_revolve_angle_downward(self):
        class _FakeServer:
            def __init__(self):
                self.vals = []
                self.cur = 6.283185307179586

            def analyze_model(self, analysis_type="mass_properties"):
                return f"COMPLETED | volume={round(self.cur * 1e-5, 9)}"

            def modify_dimension(self, name, value):
                self.vals.append(value)
                self.cur = value
                return "COMPLETED"

        srv = _FakeServer()
        res = verifier.verify_gate_e_editability(srv, {"dim_name": "D1@Rev1", "value_si": 6.283185307179586})
        self.assertEqual(res["status"], "PASS", res)
        self.assertLess(res["perturbed_value"], 6.0)
        self.assertAlmostEqual(srv.vals[0], round(6.283185307179586 * 0.90, 6))


if __name__ == "__main__":
    unittest.main()
