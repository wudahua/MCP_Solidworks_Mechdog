"""v0.18.3 UX & stability polish offline regression tests.

Covers:
1. C2: edit_feature(action='delete') forwards delete_absorbed & delete_children and schema matches.
2. P8/P9/P10: add_sketch_constraint docstring documents auto_dimension geometry preservation
   and open/periodic spline 2-DOF SKETCHPOINT fix guidance.
3. P1-1: _read_compare_identity skips redundant open_document when target path is already active.
"""
import inspect
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_ADAPTER_DIR, "..", ".."))
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import server  # noqa: E402


class TestV0183UxPolish(unittest.TestCase):
    def test_edit_feature_delete_params_and_schema(self):
        sig = inspect.signature(server.edit_feature)
        self.assertIn("delete_absorbed", sig.parameters)
        self.assertIn("delete_children", sig.parameters)
        self.assertIs(sig.parameters["delete_absorbed"].default, False)
        self.assertIs(sig.parameters["delete_children"].default, False)

        captured = []
        orig_call = server._call
        try:
            def fake_call(tool, params):
                captured.append((tool, dict(params)))
                return "COMPLETED"

            server._call = fake_call
            server.edit_feature("Boss-Extrude1", "delete", delete_absorbed=True, delete_children=True)
            server.edit_feature("Boss-Extrude1", "suppress")
        finally:
            server._call = orig_call

        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0][0], "edit_feature")
        self.assertIs(captured[0][1]["delete_absorbed"], True)
        self.assertIs(captured[0][1]["delete_children"], True)
        self.assertNotIn("delete_absorbed", captured[1][1])
        self.assertNotIn("delete_children", captured[1][1])

        schema_path = Path(_REPO_ROOT) / "execution" / "solidworks" / "contracts" / "tool-schemas.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        ef_params = schema["edit_feature"]["input"]["params"]
        self.assertIn("delete_absorbed", ef_params)
        self.assertIn("delete_children", ef_params)

    def test_add_sketch_constraint_docstring_covers_auto_dimension_and_spline_fix(self):
        doc = server.add_sketch_constraint.__doc__ or ""
        self.assertIn("auto_dimension", doc)
        self.assertIn("fully_define", doc)
        self.assertIn("SKETCHPOINT", doc)
        self.assertIn("over_defined", doc)

    def test_compare_identity_skips_open_document_when_path_already_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rebuilt.SLDASM"
            p.write_bytes(b"dummy-asm")
            calls = []
            orig_raw = server._call_raw
            try:
                def fake_raw(tool, params):
                    calls.append(tool)
                    if tool == "verify_state":
                        return {
                            "status": "COMPLETED",
                            "cadState": {
                                "activeDocument": "rebuilt.SLDASM",
                                "activeDocumentPath": str(p),
                            },
                        }
                    raise AssertionError(f"Should not call {tool} when already active")

                server._call_raw = fake_raw
                ref = {
                    "kind": "path",
                    "path": str(p),
                    "input": str(p),
                    "title_key": server._compare_title_key("rebuilt.SLDASM"),
                }
                ident = server._read_compare_identity(ref, "B", skip_open_if_active=True)
            finally:
                server._call_raw = orig_raw

            self.assertEqual(calls, ["verify_state"])
            self.assertEqual(ident["title"], "rebuilt.SLDASM")


if __name__ == "__main__":
    unittest.main()
