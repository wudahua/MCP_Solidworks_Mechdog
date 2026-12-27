"""Offline regression tests for compare_parts/compare_assemblies document identity guards."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from mcp.server.mcpserver.exceptions import ToolError

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import server  # noqa: E402


def _ok(features=None, title=None, path=""):
    return {
        "status": "COMPLETED",
        "cadState": {
            "activeDocument": title,
            "activeDocumentPath": path,
            "features": features or [],
        },
    }


class _FakeExecution:
    def __init__(self, aliases=None):
        self.active = None
        self.aliases = aliases or {}
        self.calls = []

    def __call__(self, tool, params):
        self.calls.append((tool, params))
        if tool == "activate_document":
            requested = params["title"]
            self.active = self.aliases.get(requested, requested)
            return _ok(title=self.active)
        if tool == "verify_state":
            return _ok(title=self.active)
        if tool == "analyze_model" and params.get("analysis_type") == "geometry":
            return _ok(["bodies=1", "faces=6", "edges=12", "vertices=8"], self.active)
        if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
            return _ok(["volume=1.0", "surface_area=6.0", "cx=0", "cy=0", "cz=0"], self.active)
        raise AssertionError("unexpected tool: " + tool)


class CompareGuardTests(unittest.TestCase):
    def test_same_part_titles_fail_before_any_execution(self):
        call = Mock()
        original = server._call_raw
        server._call_raw = call
        try:
            with self.assertRaises(ToolError) as ctx:
                server.compare_parts("Part1", "part1.SLDPRT")
        finally:
            server._call_raw = original
        self.assertIn("FAILED | SAME_DOCUMENT", str(ctx.exception))
        call.assert_not_called()

    def test_same_assembly_titles_fail_before_any_execution(self):
        call = Mock()
        original = server._call_raw
        server._call_raw = call
        try:
            with self.assertRaises(ToolError) as ctx:
                server.compare_assemblies("Assembly", "assembly.SLDASM")
        finally:
            server._call_raw = original
        self.assertIn("FAILED | SAME_DOCUMENT", str(ctx.exception))
        call.assert_not_called()

    def test_path_and_matching_title_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "disk.SLDPRT"
            path.write_bytes(b"fixture")
            with self.assertRaises(ToolError) as ctx:
                server.compare_parts(str(path), "disk")
            self.assertIn("FAILED | AMBIGUOUS_DOCUMENT_REFERENCE", str(ctx.exception))

    def test_same_stem_paths_in_different_directories_use_sequential_close_and_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a" / "disk.SLDPRT"
            b = Path(tmp) / "b" / "disk.SLDPRT"
            a.parent.mkdir()
            b.parent.mkdir()
            a.write_bytes(b"a-bytes")
            b.write_bytes(b"b-bytes")
            calls = []
            active_path = {"val": ""}

            def fake_call(tool, params):
                calls.append((tool, dict(params)))
                if tool == "open_document":
                    active_path["val"] = params["file_path"]
                    return {"status": "COMPLETED", "cadState": {"activeDocument": "disk.SLDPRT"}}
                if tool == "close_document":
                    active_path["val"] = ""
                    return {"status": "COMPLETED", "cadState": {}}
                if tool == "verify_state":
                    return {
                        "status": "COMPLETED",
                        "cadState": {
                            "activeDocument": "disk.SLDPRT",
                            "activeDocumentPath": active_path["val"],
                        },
                    }
                if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                    return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
                if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                    return {"status": "COMPLETED", "cadState": {"features": ["volume=0.001", "surface_area=0.06", "cx=0", "cy=0", "cz=0"]}}
                raise AssertionError(f"unexpected call: {tool} {params}")

            original = server._call_raw
            server._call_raw = fake_call
            try:
                result = server.compare_parts(str(a), str(b))
            finally:
                server._call_raw = original
            self.assertIn("verified_criteria=PASS", result)
            self.assertIn(server._norm_long_path(str(a)).lower(), result.lower())
            self.assertIn(server._norm_long_path(str(b)).lower(), result.lower())
            # Confirm A was closed before B was opened
            close_idx = [i for i, (t, _p) in enumerate(calls) if t == "close_document"]
            open_idx = [i for i, (t, _p) in enumerate(calls) if t == "open_document"]
            self.assertEqual(len(open_idx), 2)
            self.assertEqual(len(close_idx), 1)
            self.assertTrue(open_idx[0] < close_idx[0] < open_idx[1])

    def test_open_failure_never_falls_back_to_basename_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.SLDPRT"
            path.write_bytes(b"fixture")
            call = Mock(return_value={
                "status": "FAILED",
                "error": {"code": "OPEN_FAILED", "message": "injected"},
            })
            original = server._call_raw
            server._call_raw = call
            try:
                with self.assertRaises(ToolError) as ctx:
                    server.compare_parts(str(path), "Rebuild")
            finally:
                server._call_raw = original
            self.assertIn("DOC_A_UNAVAILABLE", str(ctx.exception))
            tools_called = [c.args[0] for c in call.call_args_list]
            self.assertIn("open_document", tools_called)
            self.assertNotIn("activate_document", tools_called)
            self.assertEqual(tools_called.count("open_document"), 1)

    def test_aliases_resolving_to_one_document_cannot_pass(self):
        fake = _FakeExecution(aliases={"Rebuild": "Original"})
        original = server._call_raw
        server._call_raw = fake
        try:
            with self.assertRaises(ToolError) as ctx:
                server.compare_parts("Original", "Rebuild")
        finally:
            server._call_raw = original
        result = str(ctx.exception)
        self.assertTrue(result.startswith("FAILED |"))
        self.assertTrue("SAME_DOCUMENT" in result or "DOC_B_IDENTITY_MISMATCH" in result)
        self.assertNotIn("verified_criteria=PASS", result)

    def test_distinct_documents_pass_and_report_both_identities(self):
        fake = _FakeExecution()
        original = server._call_raw
        server._call_raw = fake
        try:
            result = server.compare_parts("Original", "Rebuild")
        finally:
            server._call_raw = original
        self.assertIn("verified_criteria=PASS", result)
        self.assertIn("A=Original<UNSAVED>", result)
        self.assertIn("B=Rebuild<UNSAVED>", result)


if __name__ == "__main__":
    unittest.main()
