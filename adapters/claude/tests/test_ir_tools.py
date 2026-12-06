"""Offline tests for validate_ir and attach_ir hash/verification discipline."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER = os.path.dirname(_HERE)
if _ADAPTER not in sys.path:
    sys.path.insert(0, _ADAPTER)

import server  # noqa: E402


def _graph():
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [{"id": "n1", "type": "box", "ref": {"datum": "top"},
                   "width": 0.1, "depth": 0.1, "height": 0.02}],
    }


class IrToolTests(unittest.TestCase):
    def test_validate_ir_valid_and_invalid(self):
        valid = server.validate_ir(json.dumps(_graph()))
        self.assertIn("VALID", valid)
        self.assertIn("nodes=1", valid)
        invalid_graph = _graph()
        invalid_graph["nodes"][0]["width"] = -1
        invalid = server.validate_ir(json.dumps(invalid_graph))
        self.assertIn("INVALID", invalid)
        self.assertIn("width", invalid)
        self.assertIn("INVALID_JSON", server.validate_ir("{"))

    def test_attach_ir_writes_unverified_atomically_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part.SLDPRT"
            source.write_bytes(b"source")
            artifact = Path(tmp) / "part.SLDPRT.analysis.json"
            original = {
                "identity": {
                    "source_path": str(source),
                    "source_hash": "sha256:" + hashlib.sha256(b"source").hexdigest(),
                },
                "document_type": "part",
                "ir": None,
            }
            artifact.write_text(json.dumps(original), encoding="utf-8")
            result = server.attach_ir(str(artifact), json.dumps(_graph()))
            self.assertIn("COMPLETED", result)
            self.assertTrue(Path(str(artifact) + ".bak").is_file())
            saved = json.loads(artifact.read_text(encoding="utf-8"))
            self.assertEqual(saved["ir"]["verification"]["status"], "unverified")
            self.assertEqual(saved["ir"]["graph"]["nodes"][0]["id"], "n1")
            self.assertEqual(saved["ir"]["ir_schema_version"], "0.8.0-mechdog-draft")

    def test_stale_source_and_type_mismatch_never_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part.SLDPRT"
            source.write_bytes(b"changed")
            artifact = Path(tmp) / "part.analysis.json"
            original = {
                "identity": {
                    "source_path": str(source),
                    "source_hash": "sha256:" + hashlib.sha256(b"original").hexdigest(),
                },
                "document_type": "part",
                "ir": None,
            }
            artifact.write_text(json.dumps(original), encoding="utf-8")
            result = server.attach_ir(str(artifact), json.dumps(_graph()))
            self.assertIn("SOURCE_STALE", result)
            self.assertEqual(json.loads(artifact.read_text(encoding="utf-8")), original)
            self.assertFalse(Path(str(artifact) + ".bak").exists())

    def test_assembly_part_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part.SLDPRT"
            source.write_bytes(b"source")
            artifact = Path(tmp) / "part.analysis.json"
            artifact.write_text(json.dumps({
                "identity": {"source_path": str(source),
                             "source_hash": "sha256:" + hashlib.sha256(b"source").hexdigest()},
                "document_type": "assembly",
                "ir": None,
            }), encoding="utf-8")
            result = server.attach_ir(str(artifact), json.dumps(_graph()))
            self.assertIn("DOCUMENT_TYPE_MISMATCH", result)


if __name__ == "__main__":
    unittest.main()
