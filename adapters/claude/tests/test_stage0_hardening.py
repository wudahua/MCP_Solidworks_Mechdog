"""Offline contract and unit tests for Stage 0 (v0.1.3) hardening fixes."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import atomic_io  # noqa: E402
import server  # noqa: E402

_EXEC_ROOT = Path(_REPO_ROOT) / "execution" / "solidworks" / "SolidworksExecution"


class Stage0HardeningTests(unittest.TestCase):
    def test_c1_sketch_edit_mass_properties_contract(self):
        src = (_EXEC_ROOT / "Services" / "SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("ACTIVE_SKETCH_IN_EDIT", src)
        self.assertIn("Call exit_sketch first", src)

    def test_c2_linear_pattern_second_direction_fail_fast_contract(self):
        src = (_EXEC_ROOT / "Services" / "SolidWorksService.Features.cs").read_text(encoding="utf-8")
        self.assertIn("UNSUPPORTED_SECOND_DIRECTION", src)
        self.assertIn("if (count2 > 1)", src)
        doc = server.create_pattern.__doc__ or ""
        self.assertIn("UNSUPPORTED_SECOND_DIRECTION", doc)
        self.assertIn("component_pattern", doc)
        self.assertIn("pattern_type='curve'", doc)

    def test_c3_adapter_tools_raise_tool_error_while_validate_ir_keeps_invalid_text(self):
        with self.assertRaises(ToolError) as ctx:
            server.save_analysis(r"C:\nonexistent_path_stage0_test\missing.SLDPRT")
        self.assertIn("FAILED | FILE_NOT_FOUND", str(ctx.exception))

        with self.assertRaises(ToolError) as ctx:
            server.rebuild_from_ir(r"C:\nonexistent_path_stage0_test\missing.analysis.json")
        self.assertIn("FAILED | ARTIFACT_NOT_FOUND", str(ctx.exception))

        with self.assertRaises(ToolError) as ctx:
            server.submit_feature_graph("{not-valid-json")
        self.assertIn("FAILED | INVALID_JSON", str(ctx.exception))

        with self.assertRaises(ToolError) as ctx:
            server.analyze_drawing(r"C:\nonexistent_path_stage0_test\missing.dxf")
        self.assertIn("FAILED | FILE_NOT_FOUND", str(ctx.exception))

        invalid_result = server.validate_ir("{}")
        self.assertTrue(invalid_result.startswith("INVALID |"))

    def test_drawing_section_normal_uses_row_d6_to_d8(self):
        src = (_EXEC_ROOT / "Services" / "SolidWorksService.Drawing.cs").read_text(encoding="utf-8")
        self.assertIn("double nx = d[6], ny = d[7], nz = d[8];", src)
        self.assertNotIn("double nx = d[2], ny = d[5], nz = d[8];", src)

    def test_interop_resolver_and_runtime_foundation_contracts(self):
        prog = (_EXEC_ROOT / "Program.cs").read_text(encoding="utf-8")
        self.assertIn("SolidWorksInteropResolver.Register();", prog)
        csproj = (_EXEC_ROOT / "SolidworksExecution.csproj").read_text(encoding="utf-8")
        self.assertIn("SolidWorksInteropResolver.cs", csproj)
        self.assertIn(
            "<HintPath>$(SolidWorksInstallDir)\\api\\redist\\SolidWorks.Interop.sldworks.dll</HintPath>\n      <Private>False</Private>",
            csproj,
        )
        ctrl = (_EXEC_ROOT / "Controllers" / "ToolController.cs").read_text(encoding="utf-8")
        self.assertIn("ServerInstanceId", ctrl)
        self.assertIn('["server_instance"] = ServerInstanceId', ctrl)
        cad_state = (_EXEC_ROOT / "Models" / "CadState.cs").read_text(encoding="utf-8")
        self.assertIn("UpdateStamp", cad_state)

    def test_atomic_write_text_retries_transient_permission_error_and_cleans_up_on_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "artifact.json"
            target.write_text("original", encoding="utf-8")

            calls = []
            real_replace = os.replace

            def flaky_replace(src, dst):
                calls.append((src, dst))
                if len(calls) < 3:
                    raise PermissionError(13, "WinError 5 simulated lock")
                real_replace(src, dst)

            atomic_io.atomic_write_text(
                str(target),
                '{"ok": true}',
                retries=5,
                total_budget_s=2.0,
                _sleep=lambda _s: None,
                _replace=flaky_replace,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

            def always_locked(src, dst):
                raise PermissionError(13, "WinError 5 persistent lock")

            with self.assertRaises(PermissionError):
                atomic_io.atomic_write_text(
                    str(target),
                    '{"ok": false}',
                    retries=3,
                    total_budget_s=2.0,
                    _sleep=lambda _s: None,
                    _replace=always_locked,
                )
            # Original content preserved and temporary file cleaned up.
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
