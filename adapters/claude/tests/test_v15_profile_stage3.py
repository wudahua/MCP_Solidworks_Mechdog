"""Offline unit tests for RFC-004 (Profile 1.5.0) Stage 3 support in SW MCP."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import Mock

REPO = pathlib.Path(__file__).resolve().parents[3]
ADAPTER = REPO / "adapters" / "claude"
COMPILER = REPO / "compiler" / "solidworks"
for p in (str(REPO), str(ADAPTER), str(COMPILER)):
    if p not in sys.path:
        sys.path.insert(0, p)

import crosscad_adapter  # noqa: E402
import crosscad_export  # noqa: E402
from pycompiler import compiler, ir_schema, lowering  # noqa: E402

_CC_CANDIDATES = [
    pathlib.Path(r"C:\Users\wudah\.gemini\antigravity\brain\b01e5ddc-7ba6-4b5c-b120-fd7a2b514a92\scratch\CrossCAD-IR-sw-stage3"),
    pathlib.Path(r"D:\CrossCAD-IR\CrossCAD-IR"),
]


def _find_cc_root() -> pathlib.Path | None:
    for cand in _CC_CANDIDATES:
        if (cand / "conformance" / "manifest.json").is_file():
            return cand
    return None


class V15ProfileStage3Tests(unittest.TestCase):
    def test_v15_region_anchors_excluded_points_and_expected_area(self):
        graph = {
            "schema_version": "crosscad-ir/1.5",
            "profile_version": "1.5.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [
                        {"kind": "circle", "cx": 0, "cy": 0, "diameter": 0.04},
                        {"kind": "circle", "cx": 0, "cy": 0, "diameter": 0.02},
                    ],
                },
                {
                    "id": "e1",
                    "type": "extrude",
                    "sketch": "sk1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "region_anchors": [
                        {
                            "interior_point": [0.015, 0.0],
                            "excluded_points": [[0.0, 0.0]],
                            "expected_area_m2": 0.0009424777960769379,
                        }
                    ],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_extrude(graph["nodes"][1])
        ra = json.loads(ops[0].params["region_indices"])
        self.assertEqual(ra[0]["exclude_points"], [[0.0, 0.0]])
        self.assertAlmostEqual(ra[0]["expected_area_m2"], 0.0009424777960769379, places=12)

    def test_v15_virtual_sharp_lowering_preserves_refs(self):
        sk = {
            "id": "sk1",
            "type": "sketch",
            "sketch_mode": "hybrid",
            "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
            "profile": [
                {"eid": "e1", "kind": "line", "x1": 0, "y1": 0, "x2": 0.03, "y2": 0},
                {"eid": "e2", "kind": "line", "x1": 0.03, "y1": 0, "x2": 0.04, "y2": 0.01},
                {"eid": "e3", "kind": "line", "x1": 0.04, "y1": 0.01, "x2": 0.04, "y2": 0.03},
            ],
            "dimensions": [
                {
                    "type": "horizontal_distance",
                    "value": 0.04,
                    "unit": "m",
                    "driving": True,
                    "refs": [{"eid": "@origin", "point": "center"}, {"virtual_sharp": {"eid1": "e1", "eid2": "e3"}}],
                }
            ],
        }
        ops = lowering.lower_sketch(sk)
        intent_ops = [o for o in ops if o.tool == "add_sketch_constraint" and o.params.get("constraint_type") == "apply_sketch_intent"]
        self.assertEqual(len(intent_ops), 1)
        payload = json.loads(intent_ops[0].params["intent_json"])
        self.assertEqual(payload["dimensions"][0]["refs"][1], {"virtual_sharp": {"eid1": "e1", "eid2": "e3"}})

    def test_v15_fillet_full_loop_routes_direct_verified(self):
        node = {
            "id": "fil1",
            "type": "fillet",
            "radius": 0.002,
            "edges": [
                {
                    "kind": "circle",
                    "near": [0.01, 0.0, 0.03],
                    "radius": 0.01,
                    "full_loop": True,
                    "adjacent_normals": [[0.0, 0.0, 1.0], [1.0, 0.0, 0.0]],
                }
            ],
        }
        port = Mock()
        ops = compiler._plan_node(port, node, 1, {}, rec={})
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "add_edge_feature")
        self.assertEqual(ops[0].params["fillet_policy"], "verified")
        edges = json.loads(ops[0].params["edges_json"])
        self.assertTrue(edges[0]["full_loop"])
        self.assertEqual(edges[0]["adjacent_normals"], [[0.0, 0.0, 1.0], [1.0, 0.0, 0.0]])
        port.execute.assert_not_called()

    def test_v15_base_brep_validation_and_guards(self):
        good_sha = "a" * 64
        good = {
            "schema_version": "crosscad-ir/1.5",
            "profile_version": "1.5.0",
            "transfer_tier": "hybrid_brep",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "base1",
                    "type": "base_brep",
                    "step_file": "base/part.step",
                    "step_sha256": good_sha,
                    "step_units": "millimeters",
                    "body_count": 1,
                }
            ],
        }
        self.assertEqual(ir_schema.validate(good), [])

        bad_v14 = dict(good, schema_version="crosscad-ir/1.4")
        self.assertTrue(any("UNSUPPORTED_NODE_IN_PROFILE" in e for e in ir_schema.validate(bad_v14)))

        bad_tier = dict(good, transfer_tier="parametric")
        self.assertTrue(any("hybrid_brep" in e for e in ir_schema.validate(bad_tier)))

        bad_esc = json.loads(json.dumps(good))
        bad_esc["nodes"][0]["step_file"] = "../escape.step"
        self.assertTrue(any("safe relative path" in e for e in ir_schema.validate(bad_esc)))

    def test_v15_base_brep_sha256_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td) / "base"
            base.mkdir()
            step_path = base / "part.step"
            step_path.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")
            wrong_sha = "0" * 64
            graph = {
                "schema_version": "crosscad-ir/1.5",
                "profile_version": "1.5.0",
                "transfer_tier": "hybrid_brep",
                "units": "meters",
                "extrude_direction_basis": "sketch_frame",
                "_package_dir": td,
                "nodes": [
                    {
                        "id": "base1",
                        "type": "base_brep",
                        "step_file": "base/part.step",
                        "step_sha256": wrong_sha,
                        "step_units": "millimeters",
                    }
                ],
            }
            port = Mock()
            port.get_state.return_value = 0
            port.supports_live_reconcile = False
            res = compiler.compile_and_run(port, graph)
            self.assertEqual(res.status, "FAILED")
            self.assertIn("sha256 mismatch", res.error["message"])
            port.execute.assert_not_called()

    def test_v15_base_brep_opens_step_on_matching_sha256(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td) / "base"
            base.mkdir()
            step_path = base / "part.step"
            raw = b"ISO-10303-21;\nEND-ISO-10303-21;\n"
            step_path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            graph = {
                "schema_version": "crosscad-ir/1.5",
                "profile_version": "1.5.0",
                "transfer_tier": "hybrid_brep",
                "units": "meters",
                "extrude_direction_basis": "sketch_frame",
                "_package_dir": td,
                "nodes": [
                    {
                        "id": "base1",
                        "type": "base_brep",
                        "step_file": "base/part.step",
                        "step_sha256": sha,
                        "step_units": "millimeters",
                    }
                ],
            }
            port = Mock()
            port.get_state.return_value = 0
            port.supports_live_reconcile = False
            port.execute.return_value = {
                "status": "COMPLETED",
                "stateVersion": 1,
                "cadState": {"activeDocument": "part.SLDPRT", "features": []},
            }
            res = compiler.compile_and_run(port, graph)
            self.assertEqual(res.status, "COMPLETED")
            port.execute.assert_called_once()
            self.assertEqual(port.execute.call_args.args[0], "open_document")

    def test_v15_draft_missing_outward_and_tilted_plane_rejected(self):
        draft_bad = {
            "schema_version": "crosscad-ir/1.5",
            "profile_version": "1.5.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "circle", "cx": 0, "cy": 0, "diameter": 0.02}],
                },
                {
                    "id": "e1",
                    "type": "extrude",
                    "sketch": "sk1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "draft_angle": 0.1,
                },
            ],
        }
        self.assertTrue(any("draft_outward" in e for e in ir_schema.validate(draft_bad)))

        tilted = {
            "schema_version": "crosscad-ir/1.5",
            "profile_version": "1.5.0",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 0.999986, 0.005236]},
                    "profile": [{"kind": "circle", "cx": 0, "cy": 0, "diameter": 0.02}],
                }
            ],
        }
        self.assertTrue(any("tilted sketch plane" in e for e in ir_schema.validate(tilted)))

    def test_v15_export_allows_flip_side_to_cut_while_v14_fails_closed(self):
        src = {
            "schema_version": "crosscad-ir/1.5",
            "units": "meters",
            "extrude_direction_basis": "sketch_frame",
            "nodes": [
                {"id": "b1", "type": "box", "ref": {"datum": "front"}, "width": 0.02, "depth": 0.02, "height": 0.01},
                {
                    "id": "sk1",
                    "type": "sketch",
                    "frame": {"origin": [0, 0, 0.01], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                    "profile": [{"kind": "circle", "cx": 0, "cy": 0, "diameter": 0.016}],
                },
                {
                    "id": "c1",
                    "type": "extrude",
                    "sketch": "sk1",
                    "operation": "cut",
                    "end": "blind",
                    "depth": 0.004,
                    "reversed": True,
                    "draft_angle": 0.5235987755982988,
                    "draft_outward": True,
                    "flip_side_to_cut": True,
                },
            ],
        }
        res_v14 = crosscad_export.tighten_ir_to_profile(src, profile="1.4")
        self.assertFalse(res_v14["ok"])
        self.assertTrue(any(g["code"] == "GAP_UNSUPPORTED_SUBMODE" for g in res_v14["gaps"]))

        res_v15 = crosscad_export.tighten_ir_to_profile(src, profile="1.5")
        self.assertTrue(res_v15["ok"], res_v15)

    def test_v15_hole_emits_driving_diameter_dim_only_in_v15(self):
        hole = {
            "id": "h1",
            "type": "hole",
            "point": [0.01, 0.01, 0.02],
            "axis": [0.0, 0.0, -1.0],
            "diameter": 0.006,
            "through": True,
        }
        port = Mock()
        ops_v14 = compiler._plan_node(port, hole, 1, {}, rec={}, graph_schema_version="crosscad-ir/1.4")
        self.assertEqual(len(ops_v14), 3)
        ops_v15 = compiler._plan_node(port, hole, 1, {}, rec={}, graph_schema_version="crosscad-ir/1.5")
        self.assertEqual(len(ops_v15), 4)
        self.assertEqual(ops_v15[2].tool, "add_sketch_constraint")
        self.assertEqual(ops_v15[2].params["constraint_type"], "apply_sketch_intent")
        payload = json.loads(ops_v15[2].params["intent_json"])
        self.assertEqual(payload["dimensions"][0]["type"], "diameter")
        self.assertAlmostEqual(payload["dimensions"][0]["value"], 0.006)

    def test_v15_csharp_flip_side_to_cut_draft_inversion_guard(self):
        feats = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Features.cs").read_text(encoding="utf-8")
        analyze = (REPO / "execution/solidworks/SolidworksExecution/Services/SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertEqual(feats.count("bool swCutDraftOutward = flipSideToCut ? !draftOutward : draftOutward;"), 2)
        self.assertIn("flipSide ? !ed2.GetDraftOutward(true) : ed2.GetDraftOutward(true)", analyze)

    def test_v15_all_12_conformance_fixtures_l1_offline(self):
        cc_root = _find_cc_root()
        if cc_root is None:
            self.skipTest("CrossCAD-IR checkout not found")
        manifest = json.loads((cc_root / "conformance" / "manifest.json").read_text(encoding="utf-8"))
        v15_items = [f for f in manifest["fixtures"] if str(f.get("id", "")).startswith(("v15_", "invalid_v15_"))]
        self.assertEqual(len(v15_items), 12)
        for item in v15_items:
            graph = json.loads((cc_root / item["path"]).read_text(encoding="utf-8-sig"))
            res = crosscad_adapter.evaluate_l1(graph)
            self.assertFalse(res["native_called"])
            expect = item["expect"]["L1"]["sw"]
            if expect == "accept":
                self.assertTrue(res["accepted"], f"{item['id']} failed: {res['errors']}")
            else:
                self.assertFalse(res["accepted"], f"{item['id']} unexpectedly accepted")


if __name__ == "__main__":
    unittest.main()
