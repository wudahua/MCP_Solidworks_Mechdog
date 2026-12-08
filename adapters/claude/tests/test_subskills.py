"""Offline contract tests for cad-planner/subskills/ and recipe://subskill/* resources."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_COMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
_SUBSKILLS_DIR = os.path.join(_REPO_ROOT, "cad-planner", "subskills")

for p in (_ADAPTER_DIR, _COMPILER_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from mcp.server.mcpserver.exceptions import ResourceError  # noqa: E402
from pycompiler.ir_schema import validate as validate_graph  # noqa: E402
import server  # noqa: E402


class SubskillsContractTests(unittest.TestCase):
    def test_index_and_manifests_in_sync(self):
        index_data = json.loads(server._subskill_index_resource())
        subskills = index_data.get("subskills", [])
        ids = [s["id"] for s in subskills]
        self.assertEqual(sorted(ids), ["fillet-chamfer-cnc", "surface-loft-knit", "threaded-holes"])

        for item in subskills:
            manifest_abs = os.path.join(_SUBSKILLS_DIR, item["manifest_path"])
            recipe_abs = os.path.join(_SUBSKILLS_DIR, item["recipe_path"])
            self.assertTrue(os.path.isfile(manifest_abs), f"Missing manifest: {manifest_abs}")
            self.assertTrue(os.path.isfile(recipe_abs), f"Missing recipe: {recipe_abs}")
            with open(manifest_abs, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
            self.assertEqual(manifest["id"], item["id"])
            self.assertTrue(manifest.get("ir_first"))

    def test_mcp_resources_resolve_fresh(self):
        static_uris = {str(r.uri) for r in asyncio.run(server.mcp.list_resources())}
        templates = {t.uri_template for t in asyncio.run(server.mcp.list_resource_templates())}
        self.assertIn("recipe://subskill/index", static_uris)
        self.assertIn("recipe://subskill/{name}", templates)

        for slug in ("threaded-holes", "fillet-chamfer-cnc", "surface-loft-knit"):
            md = server._subskill_recipe_resource(slug)
            self.assertIn("submit_feature_graph", md)

        with self.assertRaises(ResourceError):
            server._subskill_recipe_resource("nonexistent-subskill")

    def test_all_subskill_example_irs_pass_ir_schema_validate(self):
        index_data = json.loads(server._subskill_index_resource())
        checked = 0
        for item in index_data.get("subskills", []):
            for rel_path in item.get("examples", []):
                if not rel_path.endswith(".ir.json"):
                    continue
                abs_path = os.path.join(_SUBSKILLS_DIR, rel_path)
                self.assertTrue(os.path.isfile(abs_path), f"Missing example IR: {abs_path}")
                with open(abs_path, "r", encoding="utf-8") as fh:
                    graph = json.load(fh)
                errors = validate_graph(graph)
                self.assertEqual(errors, [], f"IR validation failed for {rel_path}: {errors}")
                checked += 1
        self.assertGreaterEqual(checked, 3, "Expected at least 3 validated subskill example IRs")


if __name__ == "__main__":
    unittest.main()
