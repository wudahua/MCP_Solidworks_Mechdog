"""v0.36.3 regression tests: real sketch intent rollback, single-source RECIPE_VERSION,
embedded EXE version, strict meta-tool extra-arg rejection, prompt MCPError propagation & docs sync."""
from __future__ import annotations

import asyncio
import json
import pathlib
import re
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
_ADAPTER_DIR = str(REPO / "adapters" / "claude")
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import discovery  # noqa: E402
import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from mcp.server import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.shared.exceptions import MCPError  # noqa: E402


class TestV0363SandboxRollbackAndContractSync(unittest.TestCase):
    def test_sketch_intent_real_rollback_and_fingerprint_diff(self):
        src = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Sketch.cs"
        ).read_text(encoding="utf-8")
        self.assertNotIn("var beforeRels = new HashSet<object>();", src)
        self.assertIn("SnapshotSketchRelationFingerprints", src)
        self.assertIn("DeleteNewlyAddedRelations", src)
        self.assertIn("RestoreSketchPointCoords", src)
        self.assertIn("pt.SetCoords(bxyz[0], bxyz[1], bxyz[2]);", src)
        self.assertIn("double origSysVal = swDim != null ? swDim.SystemValue : 0.0;", src)
        self.assertIn("CONSTRAINT_ROLLBACK_RESIDUAL", src)
        self.assertIn("DIMENSION_ROLLBACK_RESIDUAL", src)

    def test_exe_version_embedding_configured(self):
        csproj = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "SolidworksExecution.csproj"
        ).read_text(encoding="utf-8")
        svc = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("GenerateVersionAssemblyInfo", csproj)
        self.assertIn("AssemblyInformationalVersion", csproj)
        self.assertIn("AssemblyInformationalVersionAttribute", svc)

    def test_recipe_version_single_source_of_truth(self):
        recipe_head = (REPO / "cad-planner" / "recipe-usage.md").read_text(encoding="utf-8-sig")[:2048]
        m = re.search(r"Version:\s*([0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9._-]+)?)", recipe_head)
        self.assertIsNotNone(m)
        doc_ver = m.group(1)
        self.assertEqual(thin_ir_mapper.RECIPE_VERSION, doc_ver)
        info = json.loads(server.server_info())
        self.assertEqual(info["version_matrix"]["recipe_usage"], doc_ver)
        self.assertNotIn('"0.28.0-mechdog"', (REPO / "adapters" / "claude" / "server.py").read_text(encoding="utf-8"))

    def test_docs_and_search_mode_signposts_synced(self):
        hb = (REPO / "docs" / "OPERATIONS_HANDBOOK.md").read_text(encoding="utf-8")
        lsb = (REPO / "docs" / "LIVE_SMOKE_BASELINE.md").read_text(encoding="utf-8")
        recipe_txt = (REPO / "cad-planner" / "recipe-usage.md").read_text(encoding="utf-8-sig")
        self.assertIn("15 资源 / 2 模板 / 1 Prompt", hb)
        self.assertNotIn("14 资源 / 2 模板", hb)
        self.assertIn("v0.36.4", lsb)
        self.assertIn("76", lsb)
        self.assertIn("mechdog_call_tool", recipe_txt.split("## acceptance_sop")[1])

    def test_prompt_invalid_args_surface_mcp_error_message(self):
        with self.assertRaises(MCPError) as ctx:
            asyncio.run(server.mcp.get_prompt("reverse_engineer_sop", {"tier": "bogus"}))
        self.assertIn("tier must be 'default' or 'strict'", str(ctx.exception))

        res = asyncio.run(
            server.mcp.get_prompt(
                "reverse_engineer_sop",
                {"source_path": "p.SLDPRT", "tier": "default", "replay_clean": "false"},
            )
        )
        rendered = "\n".join(getattr(getattr(m, "content", None), "text", "") for m in res.messages)
        self.assertIn("- `replay_clean`: `false`", rendered)

    def test_mechdog_call_tool_rejects_unknown_top_level_params(self):
        m = MCPServer("test_discovery")

        @m.tool(structured_output=False)
        def dummy_tool(section: str = "index") -> str:
            return f"ok:{section}"

        discovery.apply_discovery_mode(m, mode="search")
        mt = m._tool_manager.get_tool("mechdog_call_tool")
        self.assertIsNotNone(mt)
        self.assertIs(mt.parameters.get("additionalProperties"), False)
        with self.assertRaises(ToolError):
            asyncio.run(
                mt.run(
                    {"tool_name": "dummy_tool", "arguments": {"section": "index"}},
                    context=None,
                    convert_result=False,
                )
            )

    def test_knit_precheck_uses_trimmed_edge_closest_point(self):
        surf_src = (
            REPO
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("edPre.GetCurveParams3()", surf_src)
        self.assertIn("edJ.GetClosestPointOn(", surf_src)
        self.assertIn("edI.GetClosestPointOn(", surf_src)
        self.assertNotIn("cvJ.GetClosestPointOn(", surf_src)
        self.assertNotIn("cvI.GetClosestPointOn(", surf_src)


if __name__ == "__main__":
    unittest.main()
