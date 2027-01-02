"""Offline unit tests for crosscad_package component source normalization.

Drop into adapters/claude/tests/test_v0180_crosscad_package_source.py.
"""
import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.environ.get("SW_MCP_REPO_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..")
)
for d in (os.path.join(REPO_ROOT, "adapters", "claude"), os.path.join(REPO_ROOT, "compiler", "solidworks")):
    if d not in sys.path:
        sys.path.insert(0, d)

import crosscad_package  # noqa: E402
from pycompiler import ir_schema  # noqa: E402

TRANSFORM = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]
PART_IR = {
    "schema_version": "crosscad-ir/1.0",
    "units": "meters",
    "nodes": [
        {"id": "s1", "type": "sketch", "ref": {"datum": "front"},
         "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}]},
        {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
    ],
}


class TestCrosscadPackageComponentSource(unittest.TestCase):
    def _export(self, sources):
        with tempfile.TemporaryDirectory() as td:
            comps = []
            for idx, s in enumerate(sources):
                comps.append({"id": f"c{idx}", "type": "component", "source": s,
                              "transform": list(TRANSFORM), "fixed": True})
            asm_ir = {"schema_version": "crosscad-ir/1.0", "units": "meters",
                      "document_type": "assembly", "nodes": comps}
            out = crosscad_package.export_crosscad_package(
                td,
                parts=[{"source_name": "part_a.SLDPRT", "part_key": "part_a", "ir": PART_IR, "baseline": {}},
                       {"source_name": "part_b.SLDPRT", "part_key": "part_b", "ir": PART_IR, "baseline": {}}],
                assemblies=[{"source_name": "asm_test", "part_key": "asm_test", "ir": asm_ir, "baseline": {}}],
                source_version="test",
            )
            manifest = json.loads(open(os.path.join(td, "manifest.json"), encoding="utf-8").read())
            asm_rel = manifest["assemblies"][0]["path"]
            self.assertEqual(manifest["entry"], asm_rel)
            exported_asm = json.loads(open(os.path.join(td, asm_rel), encoding="utf-8").read())
            compat = json.loads(open(os.path.join(td, "compatibility.json"), encoding="utf-8").read())
            return manifest, exported_asm, compat

    def test_part_key_only_and_path_sources_both_produce_valid_source(self):
        manifest, exported_asm, compat = self._export([
            {"part_key": "part_a"},
            {"path": r"C:\somewhere\part_b.SLDPRT"},
        ])
        errs = ir_schema.validate(exported_asm)
        self.assertEqual(errs, [], errs)
        comp_srcs = [n["source"] for n in exported_asm["nodes"] if n["type"] == "component"]
        self.assertEqual(comp_srcs[0], {"part_key": "part_a", "path": "parts/part_a.ir.json"})
        self.assertEqual(comp_srcs[1], {"part_key": "part_b", "path": "parts/part_b.ir.json"})
        manifest_paths = {p["path"] for p in manifest["parts"]}
        for s in comp_srcs:
            self.assertIn(s["path"], manifest_paths)
            self.assertIn(s["part_key"], compat["parts"])


if __name__ == "__main__":
    unittest.main()
