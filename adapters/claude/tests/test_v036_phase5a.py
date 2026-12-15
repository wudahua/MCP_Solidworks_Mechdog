"""Offline regression tests for Phase 5A (v0.3.6):
- ensure_ready surfaces full launch_error via ToolError (never swallowed as generic RuntimeError)
- compare_assemblies nearest-pose pairing, locale default-config equivalence, name_map_json, SKIPPED text
- validate_roundtrip_evidence locale default config & boilerplate template feature filtering
- capability registry curve_pattern exposed vs component_pattern read_only
- cad_doctor D6 ROT-unavailable WARN and D8 Claude Desktop / Codex / EXECUTION_BASE_URL / parse-error coverage
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
for _p in (_ADAPTER_DIR, os.path.join(_REPO_ROOT, "cad-planner"), os.path.join(_REPO_ROOT, "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
import server  # noqa: E402
from capability.registry import build_capability_registry  # noqa: E402
from validation import engine as vengine  # noqa: E402
import cad_doctor  # noqa: E402


class TestPhase5A(unittest.TestCase):
    def test_ensure_ready_raises_tool_error_with_launch_error(self):
        orig = server._ensure_ready
        server._ensure_ready = lambda: {
            "comAttached": False,
            "launchError": "SolidWorks IS running (PID 14576) but COM ROT failed (MK_E_UNAVAILABLE)",
        }
        try:
            with self.assertRaises(ToolError) as ctx:
                server.ensure_ready()
            msg = str(ctx.exception)
            self.assertIn("SOLIDWORKS_NOT_READY", msg)
            self.assertIn("PID 14576", msg)
            self.assertIn("MK_E_UNAVAILABLE", msg)
        finally:
            server._ensure_ready = orig

    def test_compare_assemblies_nearest_pose_and_locale_default_and_prefix(self):
        t_left = [1, 0, 0, 0, 1, 0, 0, 0, 1, -0.05, 0.0, 0.0, 1]
        t_right = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.05, 0.0, 0.0, 1]
        comps_a = [
            {"name": "Wheel-1", "path": "C:/src/Wheel.SLDPRT", "config": "Default", "transform": t_left},
            {"name": "Wheel-2", "path": "C:/src/Wheel.SLDPRT", "config": "Default", "transform": t_right},
        ]
        # Swapped tree order, Chinese default config, and R1_ prefix on rebuilt parts
        comps_b = [
            {"name": "R1_Wheel-1", "path": "C:/reb/R1_Wheel.SLDPRT", "config": "默认", "transform": t_right},
            {"name": "R1_Wheel-2", "path": "C:/reb/R1_Wheel.SLDPRT", "config": "默认", "transform": t_left},
        ]
        active = {"title": ""}

        def fake_call(tool, params):
            if tool == "activate_document":
                active["title"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": active["title"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": active["title"]}}
            if tool == "analyze_assembly" and params.get("analysis_type") == "components":
                arr = comps_a if active["title"] == "OrigAsm" else comps_b
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"components": arr})]}}
            if tool == "analyze_assembly" and params.get("analysis_type") == "mates":
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"mates": [{"type": "concentric"}]})]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {"status": "COMPLETED", "cadState": {"features": ["volume=0.002", "surface_area=0.12"]}}
            raise AssertionError(f"unexpected {tool} {params}")

        orig = server._call_raw
        server._call_raw = fake_call
        try:
            res = server.compare_assemblies("OrigAsm", "RebAsm", name_map_json='{"strip_prefix":"R1_"}')
            self.assertIn("verified_criteria=PASS", res)
            self.assertIn("set=EXACT", res)
            self.assertIn("transforms max_rot=0 max_pos=0 m OK", res)

            # Without name_map_json, set differs and transforms must report SKIPPED (not max_pos=0 FAIL)
            res_diff = server.compare_assemblies("OrigAsm", "RebAsm")
            self.assertIn("verified_criteria=FAIL", res_diff)
            self.assertIn("set=DIFFER", res_diff)
            self.assertIn("transforms=SKIPPED (component set differs)", res_diff)
        finally:
            server._call_raw = orig

    def test_validation_engine_locale_config_and_template_boilerplate_filtered(self):
        self.assertEqual(vengine._normalize_config_name("Default"), "<default>")
        self.assertEqual(vengine._normalize_config_name("默认"), "<default>")
        self.assertEqual(vengine._normalize_config_name("По умолчанию"), "<default>")
        self.assertEqual(vengine._normalize_config_name("ConfigA"), "ConfigA")
        self.assertIn("AnnotationViewFeat", vengine._BOILERPLATE_FEATURE_TYPES)
        self.assertIn("NativeConfigurationTableFeature", vengine._BOILERPLATE_FEATURE_TYPES)

    def test_capability_registry_splits_curve_pattern_and_component_pattern(self):
        reg = build_capability_registry(_REPO_ROOT)
        by_name = {c["capability"]: c for c in reg["capabilities"]}
        self.assertIn("curve_pattern", by_name)
        self.assertIn("component_pattern", by_name)
        self.assertEqual(by_name["curve_pattern"]["mcp_surface"], "exposed")
        self.assertIn("create_pattern", by_name["curve_pattern"]["mcp_tools"])
        self.assertEqual(by_name["component_pattern"]["mcp_surface"], "exposed")
        self.assertIn("create_component_pattern", by_name["component_pattern"]["mcp_tools"])

    def test_cad_doctor_d6_rot_warn_and_d8_extended_checks(self):
        d6, _d7 = cad_doctor.check_sldworks_processes_and_uac(
            _procs_fn=lambda: [{"pid": 1234, "hwnd": 999, "title": "SOLIDWORKS", "access": "accessible"}],
            _elevated_fn=lambda: False,
            _rot_probe_fn=lambda: False,
        )
        self.assertEqual(d6.status, cad_doctor.STATUS_WARN)
        self.assertIn("ROT", d6.summary)

        with tempfile.TemporaryDirectory() as tmp:
            bad_json = Path(tmp) / "broken.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            url_override = Path(tmp) / "codex.json"
            url_override.write_text(json.dumps({
                "mcpServers": {
                    "MCP_Solidworks_Mechdog": {
                        "env": {"EXECUTION_BASE_URL": "http://localhost:5000"}
                    }
                }
            }), encoding="utf-8")
            d8 = cad_doctor.check_client_exe_overrides(
                tmp,
                config_paths=[("claude-desktop", str(bad_json)), ("codex", str(url_override))],
            )
            self.assertEqual(d8.status, cad_doctor.STATUS_WARN)
            self.assertEqual(len(d8.details["parse_errors"]), 1)
            self.assertEqual(len(d8.details["mismatches"]), 1)
            self.assertEqual(d8.details["mismatches"][0]["reason"], "EXECUTION_BASE_URL_OVERRIDE")


if __name__ == "__main__":
    unittest.main()
