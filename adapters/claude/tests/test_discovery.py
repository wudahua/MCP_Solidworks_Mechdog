"""Offline unit tests for MECHDOG_MCP_DISCOVERY=search (5-tool IR-pinned mode)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
import discovery  # noqa: E402
import server  # noqa: E402


def _serialized_tools_size() -> tuple[int, set[str]]:
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    payload = [
        {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
        for t in tools
    ]
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8")), names


class DiscoveryModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._catalog = None

    def tearDown(self) -> None:
        if self._catalog is not None:
            discovery.restore_full_surface(server.mcp, self._catalog)
            self._catalog = None

    def test_every_tool_has_valid_category(self):
        tools = {t.name for t in server.mcp._tool_manager.list_tools()}
        self.assertEqual(len(tools), 85)
        categorized = set(discovery.TOOL_CATEGORIES.keys())
        self.assertEqual(tools, categorized, "TOOL_CATEGORIES drifted from server.py tools")
        for name, cat in discovery.TOOL_CATEGORIES.items():
            self.assertIn(cat, discovery.VALID_CATEGORIES, f"Invalid category for {name}: {cat}")

    def test_search_mode_exposes_exact_5_tools_and_cuts_payload(self):
        full_bytes, full_names = _serialized_tools_size()
        self.assertEqual(len(full_names), 85)

        self._catalog = discovery.apply_discovery_mode(
            server.mcp, mode="search", normalize_fn=server._normalize_tool_surface
        )
        search_bytes, search_names = _serialized_tools_size()
        expected_5 = set(discovery.PINNED_TOOLS) | set(discovery.META_TOOLS)
        self.assertEqual(search_names, expected_5)
        self.assertLess(search_bytes, full_bytes * 0.25, f"Expected >75% reduction: {search_bytes} vs {full_bytes}")

    def test_search_describe_and_call_tool_parity(self):
        full_validate_schema = server.mcp._tool_manager.get_tool("validate_ir").parameters
        self._catalog = discovery.apply_discovery_mode(
            server.mcp, mode="search", normalize_fn=server._normalize_tool_surface
        )
        tm = server.mcp._tool_manager

        # 1. Search with Chinese & English queries.
        search_tool = tm.get_tool("mechdog_search_tools")
        zh_res = json.loads(
            asyncio.run(search_tool.run({"query": "圆角", "limit": 5}, context=None, convert_result=False))
        )
        zh_names = [item["name"] for item in zh_res["tools"]]
        self.assertIn("add_edge_feature", zh_names)

        ir_res = json.loads(
            asyncio.run(
                search_tool.run({"query": "校验", "category": "ir_primary", "limit": 5}, context=None, convert_result=False)
            )
        )
        ir_names = [item["name"] for item in ir_res["tools"]]
        self.assertIn("validate_part_reconstruction", ir_names)

        # 2. Describe matches full schema and rejects unknown tool.
        desc_tool = tm.get_tool("mechdog_describe_tool")
        desc_res = json.loads(
            asyncio.run(desc_tool.run({"tool_name": "validate_ir"}, context=None, convert_result=False))
        )
        self.assertEqual(desc_res["inputSchema"], full_validate_schema)
        with self.assertRaises(ToolError):
            asyncio.run(desc_tool.run({"tool_name": "no_such_tool"}, context=None, convert_result=False))

        # 3. Call an offline tool cleanly through mechdog_call_tool.
        call_tool = tm.get_tool("mechdog_call_tool")
        cap_out = asyncio.run(
            call_tool.run(
                {"tool_name": "get_capability_registry", "arguments_json": "{}"},
                context=None,
                convert_result=False,
            )
        )
        self.assertIn("capabilities", cap_out)

        # 4. Enforce additionalProperties=False, invalid JSON, unknown tool, and ToolError propagation.
        with self.assertRaises(ToolError) as ctx_unknown_param:
            asyncio.run(
                call_tool.run(
                    {"tool_name": "get_capability_registry", "arguments_json": '{"bogus_arg": 1}'},
                    context=None,
                    convert_result=False,
                )
            )
        self.assertIn("unknown parameter", str(ctx_unknown_param.exception))

        with self.assertRaises(ToolError):
            asyncio.run(
                call_tool.run(
                    {"tool_name": "validate_ir", "arguments_json": "{not json"},
                    context=None,
                    convert_result=False,
                )
            )

        with self.assertRaises(ToolError):
            asyncio.run(
                call_tool.run(
                    {"tool_name": "does_not_exist", "arguments_json": "{}"},
                    context=None,
                    convert_result=False,
                )
            )

        # Underlying tool failure (invalid IR JSON on submit_feature_graph) propagates as ToolError.
        with self.assertRaises(ToolError):
            asyncio.run(
                call_tool.run(
                    {"tool_name": "submit_feature_graph", "arguments_json": json.dumps({"graph": "{bad"})},
                    context=None,
                    convert_result=False,
                )
            )

    def test_search_mode_multimodal_capture_view_passthrough(self):
        import base64
        import tempfile
        from unittest import mock
        from mcp import types as mcp_types

        self._catalog = discovery.apply_discovery_mode(
            server.mcp, mode="search", normalize_fn=server._normalize_tool_surface
        )
        fake_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        fake_png_bytes = base64.b64decode(fake_png_b64)

        with tempfile.TemporaryDirectory() as td:
            single_path = os.path.join(td, "single.png")
            with open(single_path, "wb") as fh:
                fh.write(fake_png_bytes)

            with mock.patch.object(server, "_call", return_value="COMPLETED | view=isometric"):
                out = asyncio.run(
                    server.mcp.call_tool(
                        "mechdog_call_tool",
                        {
                            "tool_name": "capture_view",
                            "arguments_json": json.dumps({"file_path": single_path, "return_image": True}),
                        },
                    )
                )
            content = out.content if hasattr(out, "content") else out
            if isinstance(content, tuple):
                content = content[0]
            self.assertEqual(len(content), 2)
            self.assertIsInstance(content[0], mcp_types.TextContent)
            self.assertIn("COMPLETED", content[0].text)
            self.assertIsInstance(content[1], mcp_types.ImageContent)
            self.assertEqual(content[1].mime_type, "image/png")
            self.assertEqual(content[1].data, fake_png_b64)

            quad_base = os.path.join(td, "quad.png")
            for vname in ("isometric", "front", "top", "right"):
                with open(os.path.join(td, f"quad_{vname}.png"), "wb") as fh:
                    fh.write(fake_png_bytes)

            with mock.patch.object(server, "_call", return_value="COMPLETED | view=ok"):
                out_q = asyncio.run(
                    server.mcp.call_tool(
                        "mechdog_call_tool",
                        {
                            "tool_name": "capture_view",
                            "arguments_json": json.dumps(
                                {"file_path": quad_base, "views": "quad", "return_image": True}
                            ),
                        },
                    )
                )
            content_q = out_q.content if hasattr(out_q, "content") else out_q
            if isinstance(content_q, tuple):
                content_q = content_q[0]
            self.assertEqual(len(content_q), 5)
            self.assertIsInstance(content_q[0], mcp_types.TextContent)
            for img in content_q[1:]:
                self.assertIsInstance(img, mcp_types.ImageContent)
                self.assertEqual(img.data, fake_png_b64)

    def test_no_stale_60_tool_limit_or_text(self):
        with open(os.path.join(_ADAPTER_DIR, "discovery.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("60-tool", src)
        self.assertNotIn("min(limit, 60)", src)
        self._catalog = discovery.apply_discovery_mode(
            server.mcp, mode="search", normalize_fn=server._normalize_tool_surface
        )
        res = self._catalog.search(query="", limit=100)
        self.assertGreater(len(res), 60)
        self.assertEqual(len(res), len(self._catalog.names()))


if __name__ == "__main__":
    unittest.main()
