"""Phase 8.5 unit tests: CrossCAD-IR v1.4.4 lock, leak guards, multi-contour split, package alignment & SW-1/2/3/5."""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

REPO = pathlib.Path(__file__).resolve().parents[3]
ADAPTER_DIR = REPO / "adapters" / "claude"
COMPILER_DIR = REPO / "compiler" / "solidworks"
for p in (str(REPO), str(ADAPTER_DIR), str(COMPILER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import crosscad_ir  # noqa: E402
from crosscad_ir import baseline as cc_baseline  # noqa: E402
from adapters.claude import crosscad_export, crosscad_package, server  # noqa: E402
from pycompiler import compiler as sw_compiler  # noqa: E402

_SCRATCH_GRIPPER = pathlib.Path(
    r"C:\Users\wudah\.gemini\antigravity\brain\b01e5ddc-7ba6-4b5c-b120-fd7a2b514a92"
    r"\scratch\extracted_feedback_20270101\Layer1_Exchange"
)


def _simple_square_sketch(sk_id: str = "n1", datum: str = "front") -> dict:
    return {
        "id": sk_id,
        "type": "sketch",
        "ref": {"datum": datum, "offset": 0.0},
        "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
        "profile": [
            {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
            {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.01},
            {"kind": "line", "x1": 0.01, "y1": 0.01, "x2": 0.0, "y2": 0.01},
            {"kind": "line", "x1": 0.0, "y1": 0.01, "x2": 0.0, "y2": 0.0},
        ],
    }


def _make_spider_like_graph(*, include_circle: bool = True, include_region_indices: bool = False) -> dict:
    sq = [
        {"kind": "line", "x1": -0.01, "y1": -0.01, "x2": 0.01, "y2": -0.01},
        {"kind": "line", "x1": 0.01, "y1": -0.01, "x2": 0.01, "y2": 0.01},
        {"kind": "line", "x1": 0.01, "y1": 0.01, "x2": -0.01, "y2": 0.01},
        {"kind": "line", "x1": -0.01, "y1": 0.01, "x2": -0.01, "y2": -0.01},
    ]
    prof = ([{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.006}] if include_circle else []) + sq
    edges = [
        {
            "kind": "line",
            "curve_id": f"skseg:{i}",
            "segment_index": i,
            "edge_id": 0,
            "start_uv": [ln["x1"], ln["y1"]],
            "end_uv": [ln["x2"], ln["y2"]],
        }
        for i, ln in enumerate(sq)
    ]
    nodes = [
        {
            "id": "n3",
            "type": "sketch",
            "ref": {"datum": "top", "offset": 0.0},
            "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
            "profile": prof,
        },
        {
            "id": "n4",
            "type": "extrude",
            "sketch": "n3",
            "operation": "boss",
            "end": "blind",
            "depth": 0.01,
            "reversed": False,
            "region_anchors": [
                {
                    "owner_feature": "Boss-Extrude2",
                    "region_index": 0,
                    "loops": [{"role": "outer", "edges": edges}],
                }
            ],
        },
    ]
    if include_region_indices:
        nodes.extend([
            _simple_square_sketch("n5", datum="front"),
            {
                "id": "n6",
                "type": "extrude",
                "sketch": "n5",
                "operation": "boss",
                "end": "blind",
                "depth": 0.005,
                "reversed": False,
                "region_indices": [0],
            },
        ])
    return {
        "schema_version": "crosscad-ir/1.4",
        "fillet_policy": "legacy",
        "notes": ["layer-0 note"],
        "units": "meters",
        "nodes": nodes,
    }


class TestV0363Phase85V144AndSwFixes(unittest.TestCase):
    def test_v144_version_and_requirements_locked(self):
        self.assertEqual(crosscad_ir.__version__, "1.4.6")
        req = (REPO / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("CrossCAD-IR.git@0cb6515bfc054290b5e79dcd9318bb594b6570cf", req)

    def test_strip_known_sw_vendor_fields_and_reject_unknown_vendor_field(self):
        g = {
            "schema_version": "crosscad-ir/1.4",
            "fillet_policy": "legacy",
            "notes": ["internal"],
            "units": "meters",
            "nodes": [
                _simple_square_sketch("n1"),
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
            ],
        }
        res = crosscad_export.tighten_ir_to_profile(g, profile="1.4", strict_intent=True)
        self.assertTrue(res["ok"], res)
        self.assertNotIn("fillet_policy", res["ir"])
        self.assertNotIn("notes", res["ir"])
        self.assertTrue(res["export_verify"]["ok"])

        g_asm = {
            "schema_version": "crosscad-ir/1.4",
            "document_type": "assembly",
            "fillet_policy": "legacy",
            "units": "meters",
            "nodes": [
                {
                    "id": "c1",
                    "type": "component",
                    "config": "默认",
                    "source": {"path": "parts/base.ir.json", "part_key": "base"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                }
            ],
        }
        ra = crosscad_export.tighten_ir_to_profile(g_asm, profile="1.4", strict_intent=True)
        self.assertTrue(ra["ok"], ra)
        self.assertNotIn("config", ra["ir"]["nodes"][0])

        g_unknown = dict(g)
        g_unknown["vendor_mystery_key"] = {"secret": 1}
        ru = crosscad_export.tighten_ir_to_profile(g_unknown, profile="1.4", strict_intent=True)
        self.assertFalse(ru["ok"])
        self.assertTrue(any(e.get("code") == "UNDECLARED_VENDOR_FIELD" for e in ru["errors"]), ru)

        g_unknown_node = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "nodes": [
                _simple_square_sketch("n1"),
                {
                    "id": "n2",
                    "type": "extrude",
                    "sketch": "n1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "reversed": False,
                    "mystery_node_flag": True,
                },
            ],
        }
        rn = crosscad_export.tighten_ir_to_profile(g_unknown_node, profile="1.4", strict_intent=True)
        self.assertFalse(rn["ok"])
        self.assertTrue(any(e.get("code") == "EXPORT_UNDECLARED_VENDOR_FIELD" for e in rn["errors"]), rn)

    def test_multi_contour_split_and_region_indices_fail_closed(self):
        g_ok = _make_spider_like_graph(include_circle=True, include_region_indices=False)
        res = crosscad_export.tighten_ir_to_profile(g_ok, profile="1.4", strict_intent=True)
        self.assertTrue(res["ok"], res)
        n3 = next(n for n in res["ir"]["nodes"] if n["id"] == "n3")
        n4 = next(n for n in res["ir"]["nodes"] if n["id"] == "n4")
        self.assertEqual(len(n3["profile"]), 4)
        self.assertTrue(all(p["kind"] == "line" for p in n3["profile"]))
        self.assertNotIn("region_anchors", n4)
        self.assertTrue(any("SPLIT_MULTI_CONTOUR_SKETCH" in w for w in res["warnings"]))

        # Raw region_indices must fail closed with TOPOLOGY_INDEX_IN_EXCHANGE
        g_ri = _make_spider_like_graph(include_circle=True, include_region_indices=True)
        rri = crosscad_export.tighten_ir_to_profile(g_ri, profile="1.4", strict_intent=True)
        self.assertFalse(rri["ok"])
        self.assertTrue(any(g.get("code") == "TOPOLOGY_INDEX_IN_EXCHANGE" and g.get("node_id") == "n6" for g in rri["gaps"]), rri)

        # Unsplittable region_anchors with inner hole loop must fail closed
        g_unsplittable = _make_spider_like_graph(include_circle=False, include_region_indices=False)
        g_unsplittable["nodes"][1]["region_anchors"][0]["loops"][0]["role"] = "inner"
        ru = crosscad_export.tighten_ir_to_profile(g_unsplittable, profile="1.4", strict_intent=True)
        self.assertFalse(ru["ok"])
        self.assertTrue(any(g.get("code") == "GAP_UNSUPPORTED_SUBMODE" for g in ru["gaps"]), ru)
        self.assertTrue(any(g.get("code") == "TOPOLOGY_INDEX_IN_EXCHANGE" for g in ru["gaps"]), ru)

    def test_flip_side_to_cut_and_draft_angle_fail_closed(self):
        g_bolt = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "nodes": [
                _simple_square_sketch("n1"),
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
                _simple_square_sketch("n3"),
                {
                    "id": "n4",
                    "type": "extrude",
                    "sketch": "n3",
                    "operation": "cut",
                    "end": "blind",
                    "depth": 0.005,
                    "reversed": False,
                    "flip_side_to_cut": True,
                    "draft_angle": 1.047197551,
                },
            ],
        }
        res = crosscad_export.tighten_ir_to_profile(g_bolt, profile="1.4", strict_intent=True)
        self.assertFalse(res["ok"])
        codes = {(g.get("code"), g.get("node_id")) for g in res["gaps"]}
        self.assertIn(("GAP_UNSUPPORTED_SUBMODE", "n4"), codes)
        self.assertIn(("GAP_EXT_PRECONDITION_FAILED", "n4"), codes)

    def test_allow_partial_records_omitted_split_line_in_compat_and_manifest(self):
        g = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "nodes": [
                _simple_square_sketch("n1"),
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "end": "blind", "depth": 0.01, "reversed": False},
                {"id": "n10", "type": "split_line", "sketch": "n1"},
            ],
        }
        tight = crosscad_export.tighten_ir_to_profile(g, profile="1.4", allow_partial=True, strict_intent=True)
        self.assertTrue(tight["ok"], tight)
        self.assertTrue(tight["partial"])
        self.assertEqual([o["id"] for o in tight["omitted_nodes"]], ["n10"])

        with tempfile.TemporaryDirectory() as tmp:
            pkg_res = crosscad_package.export_crosscad_package(
                tmp,
                parts=[{"source_name": "bolt.SLDPRT", "part_key": "bolt", "ir": g, "baseline": {"volume_m3": 1e-6}}],
                profile="1.4",
                allow_partial=True,
                strict_profile=True,
            )
            self.assertEqual(pkg_res["parts_count"], 1)
            compat = json.loads((pathlib.Path(tmp) / "compatibility.json").read_text(encoding="utf-8"))
            manifest = json.loads((pathlib.Path(tmp) / "manifest.json").read_text(encoding="utf-8"))
            bc = compat["parts"]["bolt"]
            self.assertTrue(bc["partial"])
            self.assertEqual(bc["tier_counts"]["GAP-v1"], 1)
            self.assertTrue(any(x["node_id"] == "n10" and x["type"] == "split_line" for x in bc["gaps"]))
            self.assertTrue(any(x["scope"] == "bolt" and x["node_id"] == "n10" for x in manifest["gaps"]))

            p_rec = manifest["parts"][0]
            self.assertEqual(p_rec["path"], "parts/bolt.ir.json")
            ir_lf = (pathlib.Path(tmp) / p_rec["path"]).read_bytes().replace(b"\r\n", b"\n")
            bl_lf = (pathlib.Path(tmp) / p_rec["baseline_path"]).read_bytes().replace(b"\r\n", b"\n")
            self.assertEqual(p_rec["sha256"], hashlib.sha256(ir_lf).hexdigest())
            self.assertEqual(p_rec["baseline_sha256"], hashlib.sha256(bl_lf).hexdigest())

    def test_baseline_flat_si_fields_and_compare_catches_wrong_volume(self):
        art = {
            "identity": {"source_hash": "sha256:abc"},
            "recipe": {
                "material": {"density_kg_m3": 7850.0},
                "geometry": {
                    "bodies": 1,
                    "faces": 20,
                    "edges": 36,
                    "vertices": 18,
                    "bbox_method": "extreme_point_tight",
                },
                "bbox": {"min_x": -0.002, "min_y": 0.0, "min_z": -0.002, "max_x": 0.002, "max_y": 0.01, "max_z": 0.002},
                "mass_properties": {
                    "volume": 5.4463e-08,
                    "surface_area": 1.13509e-04,
                    "center_of_mass_m": [0.0, 0.003, 0.0],
                    "inertia_com_kg_m2": {"Ixx": 1e-9, "Iyy": 2e-9, "Izz": 1e-9},
                },
            },
        }
        bl = crosscad_package.extract_baseline_from_artifact(art)
        self.assertEqual(bl["volume_m3"], 5.4463e-08)
        self.assertEqual(bl["surface_area_m2"], 1.13509e-04)
        self.assertEqual(bl["center_of_mass_m"], [0.0, 0.003, 0.0])
        self.assertIn("tight_bbox_m", bl)
        self.assertIn("mass_properties", bl)

        cmp_ok = cc_baseline.compare(bl, dict(bl), tier="core_strict")
        self.assertTrue(str(cmp_ok["verdict"]).startswith("PASS"), cmp_ok)

        wrong = json.loads(json.dumps(bl))
        wrong["volume_m3"] = 3.06785e-08
        wrong["mass_properties"]["volume_m3"] = 3.06785e-08
        cmp_bad = cc_baseline.compare(bl, wrong, tier="core_strict")
        self.assertEqual(cmp_bad["verdict"], "FAIL", cmp_bad)

    def test_gripper_assembly_fixtures_regression_if_present(self):
        if not _SCRATCH_GRIPPER.is_dir():
            self.skipTest("extracted gripper_assembly scratch fixtures not present")
        for rel in ("parts/base.ir.json", "parts/link.ir.json", "parts/claw_finger.ir.json", "assemblies/gripper_assembly.ir.json"):
            g = json.loads((_SCRATCH_GRIPPER / rel).read_text(encoding="utf-8"))
            res = crosscad_export.tighten_ir_to_profile(g, profile="1.4", strict_intent=True)
            self.assertTrue(res["ok"], f"{rel} failed: {res}")
            self.assertTrue(res["export_verify"]["ok"], rel)

        for rel in ("parts/bolt.ir.json", "parts/nut.ir.json", "parts/spider.ir.json"):
            g = json.loads((_SCRATCH_GRIPPER / rel).read_text(encoding="utf-8"))
            res = crosscad_export.tighten_ir_to_profile(g, profile="1.4", strict_intent=True)
            self.assertFalse(res["ok"], f"{rel} unexpectedly passed")

        spider = json.loads((_SCRATCH_GRIPPER / "parts/spider.ir.json").read_text(encoding="utf-8"))
        for n in spider["nodes"]:
            if n["id"] == "n6":
                n.pop("region_indices", None)
        s_res = crosscad_export.tighten_ir_to_profile(spider, profile="1.4", strict_intent=True)
        self.assertTrue(s_res["ok"], s_res)
        n3 = next(n for n in s_res["ir"]["nodes"] if n["id"] == "n3")
        self.assertEqual(len(n3["profile"]), 24)

    def test_sw1_analyze_model_returns_strict_json(self):
        def fake_call_tool(tool, op_id, sv, params):
            at = params.get("analysis_type")
            if at == "mass_properties":
                return {
                    "status": "COMPLETED",
                    "stateVersion": 7,
                    "cadState": {
                        "activeDocument": "bolt.SLDPRT",
                        "activeSketch": None,
                        "features": ["volume=5.4463e-08", "surface_area=0.0001135", "cx=0.0", "cg=(0,0.003,0)", "verified=true"],
                    },
                }
            if at == "feature_map":
                return {
                    "status": "COMPLETED",
                    "stateVersion": 7,
                    "cadState": {
                        "activeDocument": "bolt.SLDPRT",
                        "activeSketch": None,
                        "features": [json.dumps({"budget_exceeded": True, "next_offset": 5, "map": []})],
                    },
                }
            return {"status": "FAILED", "error": {"code": "NO_DOC", "message": "No active document"}}

        with patch.object(server, "call_tool", side_effect=fake_call_tool):
            mp_txt = server.analyze_model("mass_properties")
            mp = json.loads(mp_txt)
            self.assertEqual(mp["status"], "COMPLETED")
            self.assertEqual(mp["analysis_type"], "mass_properties")
            self.assertAlmostEqual(mp["data"]["volume"], 5.4463e-08)
            self.assertEqual(mp["data"]["cg"], [0.0, 0.003, 0.0])
            self.assertIs(mp["data"]["verified"], True)

            fm_txt = server.analyze_model("feature_map")
            fm = json.loads(fm_txt)
            self.assertIs(fm["partial"], True)
            self.assertEqual(fm["next_offset"], 5)

            with self.assertRaisesRegex(server.ToolError, "NO_DOC"):
                server.analyze_model("geometry")

    def test_sw2_advisory_aggregation_and_sw3_info_hint(self):
        br = sw_compiler.CompileResult()
        br.status = "COMPLETED"
        br.nodes_completed = 4
        br.nodes_total = 4
        br.exec_calls = 4
        br.warnings = [
            "OVERLAPPING_CONTOURS_EVEN_ODD_ADVISORY: node n2 sketch 'n1' has 1 overlapping closed contour pair(s) without explicit region_anchors/region_indices (handled=true, using default even-odd region).",
            "OVERLAPPING_CONTOURS_EVEN_ODD_ADVISORY: node n4 sketch 'n3' has 2 overlapping closed contour pair(s) without explicit region_anchors/region_indices (handled=true, using default even-odd region).",
            "INFO: node n4: sketch 'n3' landed on a face whose normal is anti-parallel to the canonical datum normal; keeping explicit 'reversed' verbatim (recommended: set extrude_direction_basis='sketch_frame' in IR, or pass graph.auto_generated=true / compensate_flipped_face_normal=true to auto-flip).",
        ]
        sm = br.summary()
        self.assertIn("OVERLAPPING_CONTOURS_EVEN_ODD_ADVISORY(count=2, handled=true)", sm)
        self.assertIn("extrude_direction_basis='sketch_frame'", sm)

    def test_sw5_run_graph_emits_component_name_map_and_pose_check(self):
        tf = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.01, 0.02, 0.03, 1.0]
        fake_res = SimpleNamespace(
            status="COMPLETED",
            active_document="gripper.SLDASM",
            warnings=[],
            error=None,
            node_log=[{"id": "n1", "type": "component", "feature_name": "nut_abc1234567-1"}],
            summary=lambda: "COMPLETED | IR built 1/1 nodes | exec_calls=1 | document=gripper.SLDASM | elapsed=0.50s",
        )
        asm_graph = {
            "schema_version": "crosscad-ir/1.4",
            "document_type": "assembly",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "component", "source": {"path": "parts/nut.ir.json", "part_key": "nut"}, "transform": tf},
            ],
        }

        def fake_call_raw(tool, params):
            if tool == "analyze_assembly":
                return {
                    "status": "COMPLETED",
                    "cadState": {"features": [json.dumps({"components": [{"name": "nut_abc1234567-1", "transform": tf}]})]},
                }
            return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"visible_count": 1})]}}

        import ir_execution_port

        with patch.object(server, "_call_raw", side_effect=fake_call_raw), \
             patch.object(server, "_validate_doc_closure", return_value=[]), \
             patch.object(server, "_resync_state_version", return_value=2), \
             patch.object(ir_execution_port, "run_feature_graph", return_value=fake_res):
            summary, ok, _sv = server._run_graph(asm_graph, fresh_document=False)
        self.assertTrue(ok, summary)
        self.assertIn('component_name_map={"n1":"nut_abc1234567-1"}', summary)
        self.assertIn('"status":"matched"', summary)
        self.assertIn('"max_translation_err_m":0.0', summary)


if __name__ == "__main__":
    unittest.main()
