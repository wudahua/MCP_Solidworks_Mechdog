"""v0.29.0 CrossCAD-IR M1 import tests (SW-01 + SW-02 + CrossCAD-IR v1.2.0 + SW-03):
1. SW-01 schema whitelist enforcement (crosscad-ir/1.0,1.1,1.2, removed creo-ir/1.0, unknown)
2. SW-02 profile version gating & extensions_used/extensions_required checks
3. CrossCAD-IR v1.2.0 surface_cut.side & var_fillet Option A validation & lowering
4. Layer 1 box default 'front' (+Z) vs Layer 0 native SW default 'top' (+Y)
5. Local CrossCAD-IR conformance fixtures validation (when D:\\CrossCAD-IR exists)
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
for p in (REPO, REPO / "adapters" / "claude", REPO / "compiler" / "solidworks"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from compiler.solidworks.pycompiler import compiler, ir_schema, lowering
from compiler.solidworks.pycompiler.tests.test_compiler import FakePort


class TestV0290CrossCadM1Import(unittest.TestCase):
    def test_sw01_schema_whitelist(self):
        base = {"units": "meters", "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.04, "height": 0.02}]}

        # Omitted schema_version -> legacy native SW allowed
        self.assertEqual(ir_schema.validate(dict(base)), [])

        # Unknown external version -> fail-closed
        errs_unk = ir_schema.validate(dict(base, schema_version="crosscad-ir/9.9"))
        self.assertTrue(any("UNSUPPORTED_SCHEMA_VERSION" in e for e in errs_unk), errs_unk)
        port = FakePort()
        res = compiler.compile_and_run(port, dict(base, schema_version="crosscad-ir/9.9"))
        self.assertEqual(res.status, "FAILED")
        self.assertEqual(res.exec_calls, 0)

        # Removed creo-ir/1.0 -> IR_SCHEMA_VERSION_REMOVED
        errs_rm = ir_schema.validate(dict(base, schema_version="creo-ir/1.0"))
        self.assertTrue(any("IR_SCHEMA_VERSION_REMOVED" in e for e in errs_rm), errs_rm)

        # Supported v1.0 / v1.1 / v1.2 (v1.2 requires extrude_direction_basis)
        self.assertEqual(ir_schema.validate(dict(base, schema_version="crosscad-ir/1.0")), [])
        self.assertEqual(ir_schema.validate(dict(base, schema_version="crosscad-ir/1.1")), [])
        errs_12 = ir_schema.validate(dict(base, schema_version="crosscad-ir/1.2"))
        self.assertTrue(any("MISSING_EXTRUDE_DIRECTION_BASIS" in e for e in errs_12), errs_12)
        self.assertEqual(ir_schema.validate(dict(base, schema_version="crosscad-ir/1.2", extrude_direction_basis="sketch_frame")), [])

    def test_sw02_profile_version_gating_and_extensions(self):
        rev_nodes = [
            {"id": "sk1", "type": "sketch", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
             "profile": [{"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.02, "y2": 0.04}]},
            {"id": "sr1", "type": "surface_revolve", "sketch": "sk1", "angle": 6.283185307179586},
        ]
        # v1.0 rejects v1.1 surface_revolve; v1.1 accepts it
        errs_10 = ir_schema.validate({"schema_version": "crosscad-ir/1.0", "units": "meters", "nodes": rev_nodes})
        self.assertTrue(any("UNSUPPORTED_NODE_IN_PROFILE" in e for e in errs_10), errs_10)
        self.assertEqual(ir_schema.validate({"schema_version": "crosscad-ir/1.1", "units": "meters", "nodes": rev_nodes}), [])

        # extensions_used (non-SW) -> accepted with graph: EXTENSION_IGNORED warning
        g_used = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "extensions_used": ["catia"],
            "extensions_required": [],
            "extensions": {"catia": {"note": "meta"}},
            "nodes": [{"id": "b1", "type": "box", "width": 0.05, "depth": 0.04, "height": 0.02}],
        }
        self.assertEqual(ir_schema.validate(g_used), [])
        r_used = compiler.compile_and_run(FakePort(), g_used)
        self.assertEqual(r_used.status, "COMPLETED")
        self.assertIn("graph: EXTENSION_IGNORED:catia", r_used.warnings)

        # extensions_required (non-SW) -> rejected
        g_req = dict(g_used, extensions_required=["catia"])
        errs_req = ir_schema.validate(g_req)
        self.assertTrue(any("EXTENSION_REQUIRED_UNSUPPORTED" in e for e in errs_req), errs_req)

        # Undeclared extension in v1.2 -> rejected
        g_undec = dict(g_used, extensions_used=[], extensions_required=[])
        errs_undec = ir_schema.validate(g_undec)
        self.assertTrue(any("UNDECLARED_EXTENSION" in e for e in errs_undec), errs_undec)

    def test_v12_surface_cut_and_var_fillet_option_a(self):
        base_nodes = [
            {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
            {"id": "s1", "type": "sketch", "ref": {"datum": "front", "offset": 0.015},
             "frame": {"origin": [0, 0, 0.015], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
             "profile": [{"kind": "rectangle", "cx": 0, "cy": 0, "width": 0.1, "height": 0.1}]},
            {"id": "p1", "type": "surface_planar", "sketch": "s1"},
        ]

        # Valid v1.2 surface_cut(side) + var_fillet(control_points)
        g_ok = {
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": base_nodes + [
                {"id": "sc1", "type": "surface_cut", "surface": "p1", "side": "positive"},
                {"id": "vf1", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.007]}],
                 "control_points": [{"radius": 0.002, "ratio": 1.0}, {"radius": 0.001, "ratio": 0.0}]},
            ],
        }
        self.assertEqual(ir_schema.validate(g_ok), [])
        self.assertTrue(lowering.lower_surface_cut(g_ok["nodes"][3], "P1")[0].params["flip"])
        self.assertFalse(lowering.lower_surface_cut({"side": "negative"}, "P1")[0].params["flip"])
        vf_params = lowering.lower_var_fillet(dict(g_ok["nodes"][4], edge_indices=[3]))[0].params
        self.assertEqual(json.loads(vf_params["radii"]), [0.001, 0.002])

        # Valid v1.2 var_fillet(start_radius + end_radius)
        g_se = dict(g_ok, nodes=base_nodes + [
            {"id": "vf_se", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.007]}],
             "start_radius": 0.0015, "end_radius": 0.003},
        ])
        self.assertEqual(ir_schema.validate(g_se), [])
        self.assertEqual(json.loads(lowering.lower_var_fillet(dict(g_se["nodes"][3], edge_indices=[3]))[0].params["radii"]), [0.0015, 0.003])

        # Reject flip / flip_side in v1.2
        for bad_field in ({"flip": True}, {"flip_side": True}):
            g_bad_sc = dict(g_ok, nodes=base_nodes + [dict({"id": "sc1", "type": "surface_cut", "surface": "p1"}, **bad_field)])
            errs = ir_schema.validate(g_bad_sc)
            self.assertTrue(any("CROSSCAD_PROFILE_INVALID" in e for e in errs), (bad_field, errs))

        # Reject radii, mixed radius forms, and edge_indices in v1.2 var_fillet
        g_bad_radii = dict(g_ok, nodes=base_nodes + [
            {"id": "vf1", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.007]}], "radii": [0.001, 0.002]},
        ])
        self.assertTrue(any("CROSSCAD_PROFILE_INVALID" in e for e in ir_schema.validate(g_bad_radii)))

        g_bad_mix = dict(g_ok, nodes=base_nodes + [
            {"id": "vf1", "type": "var_fillet", "edges": [{"near": [0.04, 0.03, 0.007]}],
             "start_radius": 0.001, "end_radius": 0.002,
             "control_points": [{"radius": 0.001, "ratio": 0.0}, {"radius": 0.002, "ratio": 1.0}]},
        ])
        self.assertTrue(any("MIXED_RADIUS_FORMS" in e for e in ir_schema.validate(g_bad_mix)))

        g_bad_idx = dict(g_ok, nodes=base_nodes + [
            {"id": "vf1", "type": "var_fillet", "edge_indices": [0],
             "start_radius": 0.001, "end_radius": 0.002},
        ])
        self.assertTrue(any("TOPOLOGY_INDEX_IN_EXCHANGE" in e for e in ir_schema.validate(g_bad_idx)))

        # Layer 0 native SW preserves flip & radii + edge_indices
        g_l0 = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": base_nodes + [
                {"id": "sc0", "type": "surface_cut", "surface": "p1", "flip": True},
                {"id": "vf0", "type": "var_fillet", "edge_indices": [2], "radii": [0.001, 0.003]},
            ],
        }
        self.assertEqual(ir_schema.validate(g_l0), [])
        self.assertTrue(lowering.lower_surface_cut(g_l0["nodes"][3], "P1")[0].params["flip"])

    def test_layer1_box_defaults_to_front_while_layer0_keeps_top(self):
        l1 = ir_schema.normalize_crosscad_ir({
            "schema_version": "crosscad-ir/1.2",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [{"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02}],
        })
        self.assertEqual(l1["nodes"][0]["ref"]["datum"], "front")
        self.assertEqual(lowering.lower_box(l1["nodes"][0])[0].params["plane"], "Front Plane")

        l0 = ir_schema.normalize_crosscad_ir({
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [{"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02}],
        })
        self.assertNotIn("ref", l0["nodes"][0])
        self.assertEqual(lowering.lower_box(l0["nodes"][0])[0].params["plane"], "Top Plane")

    def test_local_crosscad_ir_fixtures_if_present(self):
        frame_dir = pathlib.Path(r"D:\CrossCAD-IR\CrossCAD-IR\conformance\valid\frame")
        sc_vf = pathlib.Path(r"D:\CrossCAD-IR\CrossCAD-IR\conformance\valid\core\surface_cut_var_fillet.json")
        if not frame_dir.is_dir():
            self.skipTest("local D:\\CrossCAD-IR not present")
        for fp in sorted(frame_dir.glob("*.ir.json")):
            data = json.loads(fp.read_text(encoding="utf-8"))
            self.assertEqual(ir_schema.validate(data), [], fp.name)
        if sc_vf.is_file():
            data = json.loads(sc_vf.read_text(encoding="utf-8"))
            self.assertEqual(ir_schema.validate(data), [], sc_vf.name)


if __name__ == "__main__":
    unittest.main()
