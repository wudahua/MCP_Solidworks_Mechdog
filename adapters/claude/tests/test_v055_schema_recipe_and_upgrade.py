"""Offline tests for v0.5.5: IR schema sync, recipe-usage sync, and one-click upgrade script."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ADAPTER_DIR = ROOT / "adapters" / "claude"
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

import server


class V055SchemaRecipeAndUpgradeTest(unittest.TestCase):
    def test_feature_graph_schema_documents_v050_to_v054_fields(self) -> None:
        schema_path = ROOT / "cad-planner" / "contracts" / "feature-graph.schema.json"
        data = json.loads(schema_path.read_text(encoding="utf-8"))

        # Top-level strict sketch-frame fields
        graph = data["graph"]
        self.assertIn("source_mode", graph)
        self.assertIn("require_sketch_frame", graph)

        # v0.5.0 part features
        ft = data["feature_types"]
        self.assertIn("axis_ref", ft["revolve"])
        self.assertIn("revolve_type", ft["revolve"])
        self.assertIn("angle2", ft["revolve"])
        self.assertIn("merge_result", ft["revolve"])
        self.assertIn("bodies", ft["linear_pattern"])
        self.assertIn("bodies", ft["circular_pattern"])
        self.assertIn("face_anchor", ft["shell"]["remove_faces"])

        # v0.5.1–v0.5.4 assembly component fields
        comp = data["assembly_types_v06"]["component"]
        self.assertIn("subassembly_graph", comp)
        self.assertIn("subassembly_artifact", comp)
        self.assertIn("save_as", comp)
        self.assertIn("rotation_order", comp)
        self.assertIn("column_major", comp["rotation_order"])

    def test_recipe_usage_documents_nested_subassemblies_and_v054_features(self) -> None:
        recipe_path = ROOT / "cad-planner" / "recipe-usage.md"
        text = recipe_path.read_text(encoding="utf-8")

        # Forward section updated
        self.assertIn("axis_ref", text)
        self.assertIn("propagate_tangent", text)
        self.assertIn("checkpoint_path", text)
        self.assertIn("discard_on_failure", text)
        self.assertIn("measured_frame", text)

        # Assembly section updated (children > 0 no longer hard VOCABULARY_GAP)
        asm_section = server.get_recipe("mapping_assembly")
        self.assertIn("subassembly_graph", asm_section)
        self.assertIn("subassembly_artifact", asm_section)
        self.assertIn("rotation_order", asm_section)
        self.assertIn("Gram-Schmidt", asm_section)
        self.assertNotIn("A component with\n  `children` (a subassembly)", asm_section)

    def test_upgrade_script_exists_and_has_safety_checks(self) -> None:
        script_path = ROOT / "scripts" / "upgrade_mechdog.ps1"
        self.assertTrue(script_path.is_file())
        content = script_path.read_text(encoding="utf-8")
        self.assertIn("Stop-Process", content)
        self.assertIn("SHA256SUMS.txt", content)
        self.assertIn("Get-FileHash", content)
        self.assertIn("SolidWorks.Interop.*.dll", content)
        self.assertIn("cad_doctor.py", content)
        self.assertIn("wudahua/MCP_Solidworks_Mechdog", content)


if __name__ == "__main__":
    unittest.main()
