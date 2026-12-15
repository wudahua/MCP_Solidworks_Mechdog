"""Offline unit tests for v0.5.3: recursive save_analysis, COM auto-reconnect, checkpoint auto-resume, torus face-diff."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import server  # noqa: E402


class TestV053TailsAndAsmFeedback(unittest.TestCase):
    def test_analyze_assembly_forwards_include_children_and_pagination(self):
        captured = {}

        def fake_call(tool, params):
            captured["tool"] = tool
            captured["params"] = params
            return "COMPLETED"

        with patch.object(server, "_call", side_effect=fake_call):
            server.analyze_assembly("components", include_children=True, offset=10, limit=20)
        self.assertEqual(captured["tool"], "analyze_assembly")
        self.assertIs(captured["params"]["include_children"], True)
        self.assertEqual(captured["params"]["offset"], 10)
        self.assertEqual(captured["params"]["limit"], 20)

    def test_save_assembly_analysis_tolerates_null_mass_and_recursively_analyzes_subassembly(self):
        with tempfile.TemporaryDirectory() as td:
            root_asm = os.path.join(td, "root.SLDASM")
            sub_asm = os.path.join(td, "sub.SLDASM")
            with open(root_asm, "wb") as fh:
                fh.write(b"root-asm")
            with open(sub_asm, "wb") as fh:
                fh.write(b"sub-asm")

            state = {"active": "root.SLDASM"}

            def fake_call_raw(tool, params):
                if tool == "open_document":
                    state["active"] = os.path.basename(params["file_path"])
                    return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
                if tool == "activate_document":
                    state["active"] = params["title"]
                    return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
                if tool == "analyze_assembly":
                    if params["analysis_type"] == "components":
                        if state["active"] == "root.SLDASM":
                            payload = {"component_count": 1, "components": [{"i": 0, "name": "sub-1", "path": sub_asm, "children": 1, "is_subassembly": True}]}
                        else:
                            payload = {"component_count": 0, "components": []}
                        return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
                    return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mate_count": 0, "mates": []})]}}
                if tool == "analyze_model" and params["analysis_type"] == "mass_properties":
                    return {"status": "FAILED", "error": {"code": "ANALYSIS_FAILED", "message": "GetMassProperties2 returned null"}}
                raise AssertionError(f"unexpected {tool} {params}")

            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(root_asm, recursive=True)
            self.assertIn("COMPLETED", out)

            root_art = os.path.join(td, ".solidpilot", "root.SLDASM.analysis.json")
            sub_art = os.path.join(td, ".solidpilot", "sub.SLDASM.analysis.json")
            self.assertTrue(os.path.isfile(root_art))
            self.assertTrue(os.path.isfile(sub_art))
            with open(root_art, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIsNone(data["recipe"]["mass_properties"])
            self.assertTrue(any("mass_properties unavailable" in n for n in data["notes"]))
            self.assertEqual(len(data["relationships"]["subassembly_artifacts"]), 1)

    def test_faces_compatible_pairs_torus_with_shifted_uv_point_and_matching_area(self):
        fa = {"i": 22, "planar": False, "kind": "torus", "point": [0.0, -0.197561, 0.028561], "area": 0.000421}
        fb = {"i": 22, "planar": False, "kind": "torus", "point": [0.0005, -0.197561, 0.028561], "area": 0.000422}
        self.assertTrue(server._faces_compatible(fa, fb))
        fc = {"i": 23, "planar": False, "kind": "torus", "point": [0.0005, -0.197561, 0.028561], "area": 0.000900}
        self.assertFalse(server._faces_compatible(fa, fc))

    def test_csharp_ensure_connected_probes_com_proxy_for_rpc_recovery(self):
        cs_path = os.path.join(
            _REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "Services", "SolidWorksService.cs"
        )
        with open(cs_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("stale COM proxy detected", src)
        self.assertIn("_solidWorks.RevisionNumber();", src)


if __name__ == "__main__":
    unittest.main()
