"""Phase 8 Step 1 unit tests: crosscad-ir@v1.4.3, verify_export, micro-gap diagnostic, and assembly tightening."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import crosscad_ir  # noqa: E402
from adapters.claude import crosscad_export, crosscad_package  # noqa: E402


class TestV0360Phase8Step1(unittest.TestCase):
    def test_crosscad_ir_v143_locked_and_verify_export_available(self):
        self.assertEqual(crosscad_ir.__version__, "1.4.3")
        self.assertTrue(hasattr(crosscad_ir, "verify_export"))

    def test_verify_export_wired_and_strict_intent_enforced(self):
        clean_graph = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [
                        {"eid": "c1", "kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.012},
                    ],
                },
                {
                    "id": "ext1",
                    "type": "extrude",
                    "sketch": "sk1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                },
            ],
        }
        res_ok = crosscad_export.tighten_ir_to_profile(clean_graph, profile="1.4", strict_intent=True)
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertIn("export_verify", res_ok)
        self.assertTrue(res_ok["export_verify"]["ok"])

        silent_drop_graph = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [
                        {"eid": "c1", "kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.012},
                    ],
                    "intent_summary": {
                        "source_dimension_count": 3,
                        "exported_dimension_count": 0,
                        "dropped_external_relations": 0,
                        "dropped_drift_dimensions": 0,
                    },
                },
                {
                    "id": "ext1",
                    "type": "extrude",
                    "sketch": "sk1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                },
            ],
        }
        res_fail = crosscad_export.tighten_ir_to_profile(silent_drop_graph, profile="1.4", strict_intent=True)
        self.assertFalse(res_fail["ok"])
        self.assertEqual(res_fail["export_verify"]["code"], "EXPORT_SILENT_INTENT_LOSS")

    def test_micro_gap_and_short_segment_diagnostic_is_non_mutating(self):
        graph = {
            "schema_version": "crosscad-ir/1.4",
            "units": "meters",
            "nodes": [
                {
                    "id": "sk_gap",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [
                        {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.01, "y2": 0.0},
                        {"kind": "line", "x1": 0.010002, "y1": 0.0, "x2": 0.010002, "y2": 0.01},
                        {"kind": "line", "x1": 0.010002, "y1": 0.01, "x2": 0.0, "y2": 0.01},
                        {"kind": "line", "x1": 0.0, "y1": 0.01, "x2": 0.0, "y2": 0.0},
                        {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.010002, "y2": 0.0},
                    ],
                },
            ],
        }
        res = crosscad_export.tighten_ir_to_profile(graph, profile="1.4", strict_intent=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(any("SKETCH_MICRO_GAP_OR_SHORT_SEGMENT" in w for w in res["warnings"]), res["warnings"])
        # Coordinates must remain untouched
        prof = res["ir"]["nodes"][0]["profile"]
        self.assertEqual(prof[1]["x1"], 0.010002)
        self.assertEqual(prof[4]["x1"], 0.01)

    def test_assembly_tightening_origin_anchor_verify_and_legacy_transform(self):
        washer_ir = {
            "units": "meters",
            "nodes": [
                {
                    "id": "sk_w",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.0},
                    "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [
                        {"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.004},
                        {"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.008},
                    ],
                },
                {
                    "id": "pad_w",
                    "type": "extrude",
                    "sketch": "sk_w",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.002,
                },
            ],
        }
        block_ir = {
            "units": "meters",
            "nodes": [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
        }
        asm_ok = {
            "units": "meters",
            "document_type": "assembly",
            "nodes": [
                {
                    "id": "c_base",
                    "type": "component",
                    "source": {"part_key": "block", "path": r"C:\tmp\block.SLDPRT"},
                    "fixed": True,
                    # Legacy 12-element SW transform (normalized to 13-element canonical)
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.0],
                },
                {
                    "id": "c_wash",
                    "type": "component",
                    "source": {"part_key": "washer", "path": r"C:\tmp\washer.SLDPRT"},
                    "fixed": False,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.02, 0.02, 0.02, 1.0],
                },
                {
                    "id": "m1",
                    "type": "mate",
                    "mate_type": "concentric",
                    "sides": [
                        {
                            "component": "c_wash",
                            "anchor": {"kind": "cylinder", "near": [0.0, 0.0, 0.0], "dir": [0.0, 0.0, 1.0], "radius": 0.002},
                        },
                        {
                            "component": "c_base",
                            "anchor": {"kind": "cylinder", "near": [0.02, 0.02, 0.01], "dir": [0.0, 0.0, 1.0], "radius": 0.002},
                        },
                    ],
                },
            ],
        }
        for prof in ("1.2", "1.4"):
            with self.subTest(profile=prof):
                with tempfile.TemporaryDirectory() as td:
                    res = crosscad_package.export_crosscad_package(
                        td,
                        parts=[
                            {"source_name": "block.SLDPRT", "part_key": "block", "ir": block_ir},
                            {"source_name": "washer.SLDPRT", "part_key": "washer", "ir": washer_ir},
                        ],
                        assemblies=[{"source_name": "asm.SLDASM", "part_key": "asm", "ir": asm_ok}],
                        profile=prof,
                        strict_profile=True,
                    )
                    self.assertEqual(res["status"], "EXPORTED", res)
                    self.assertEqual(res["skipped_assemblies_count"], 0)
                    asm_out = json.loads((pathlib.Path(td) / "assemblies" / "asm.ir.json").read_text(encoding="utf-8"))
                    self.assertEqual(asm_out["schema_version"], f"crosscad-ir/{prof}")
                    self.assertEqual(len(asm_out["nodes"][0]["transform"]), 13)
                    self.assertEqual(asm_out["nodes"][0]["transform"][12], 1.0)
                    self.assertTrue(asm_out["nodes"][2]["sides"][0]["anchor"].get("origin_anchor_verified"))
                    rep = crosscad_ir.validate(asm_out, profile=prof)
                    self.assertTrue(rep.ok, rep.to_dict())

        # Negative test: zero anchor with NO matching centered circle/arc MUST fail closed (SKIPPED_INVALID)
        asm_bad = {
            "units": "meters",
            "document_type": "assembly",
            "nodes": [
                {
                    "id": "c_base",
                    "type": "component",
                    "source": {"part_key": "block", "path": r"C:\tmp\block.SLDPRT"},
                    "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                },
                {
                    "id": "c_base2",
                    "type": "component",
                    "source": {"part_key": "block", "path": r"C:\tmp\block.SLDPRT"},
                    "fixed": False,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0, 0, 1],
                },
                {
                    "id": "m_bad",
                    "type": "mate",
                    "mate_type": "concentric",
                    "sides": [
                        {
                            "component": "c_base2",
                            "anchor": {"kind": "cylinder", "near": [0.0, 0.0, 0.0], "dir": [0.0, 0.0, 1.0], "radius": 0.005},
                        },
                        {
                            "component": "c_base",
                            "anchor": {"kind": "cylinder", "near": [0.02, 0.02, 0.01], "dir": [0.0, 0.0, 1.0], "radius": 0.005},
                        },
                    ],
                },
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            res_bad = crosscad_package.export_crosscad_package(
                td,
                parts=[{"source_name": "block.SLDPRT", "part_key": "block", "ir": block_ir}],
                assemblies=[{"source_name": "asm_bad.SLDASM", "part_key": "asm_bad", "ir": asm_bad}],
                profile="1.4",
                strict_profile=True,
            )
            self.assertEqual(res_bad["status"], "PARTIAL_EXPORT")
            self.assertEqual(res_bad["skipped_assemblies_count"], 1)
            self.assertFalse((pathlib.Path(td) / "assemblies" / "asm_bad.ir.json").exists())
            compat = json.loads((pathlib.Path(td) / "compatibility.json").read_text(encoding="utf-8"))
            self.assertEqual(compat["assemblies"]["asm_bad"]["status"], "SKIPPED_INVALID")
            all_codes = [
                str(e.get("code") or "")
                for e in (compat["assemblies"]["asm_bad"].get("gaps") or []) + (compat["assemblies"]["asm_bad"].get("errors") or [])
                if isinstance(e, dict)
            ]
            self.assertIn("FAKE_ZERO_ANCHOR", all_codes, compat["assemblies"]["asm_bad"])


if __name__ == "__main__":
    unittest.main()
