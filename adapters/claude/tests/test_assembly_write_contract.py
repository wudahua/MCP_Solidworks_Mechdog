"""Offline adapter/contract/source guards for assembly write tools and PathMate reads."""
import asyncio
import os
import sys
import unittest
from unittest.mock import Mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_ADAPTER))
if _ADAPTER not in sys.path:
    sys.path.insert(0, _ADAPTER)

import server  # noqa: E402


class AssemblyWriteContractTests(unittest.TestCase):
    def test_new_tools_have_the_expected_parameter_surface(self):
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        self.assertEqual(
            set(tools["insert_components"].input_schema["properties"]),
            {"components_json", "components_file"})
        self.assertEqual(
            set(tools["set_component_transform"].input_schema["properties"]),
            {"component_name", "transform_json"})
        self.assertEqual(
            set(tools["set_component_fixed"].input_schema["properties"]),
            {"component_name", "fixed"})
        self.assertEqual(tools["set_component_fixed"].input_schema["required"],
                         ["component_name", "fixed"])

    def test_adapter_routes_each_tool_without_rewriting_payloads(self):
        original = server._call
        call = Mock(return_value="COMPLETED")
        server._call = call
        try:
            server.insert_components('[{"file_path":"D:/p.SLDPRT"}]')
            server.set_component_transform("Step-1", "[1,0,0,0,1,0,0,0,1,0,0,0,1]")
            server.set_component_fixed("Step-1", False)
        finally:
            server._call = original
        self.assertEqual([c.args[0] for c in call.call_args_list], [
            "insert_components", "set_component_transform", "set_component_fixed"])
        self.assertIs(call.call_args_list[2].args[1]["fixed"], False)

    def test_csharp_uses_addcomponents3_and_explicit_transform_conversion(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.AssemblyWrite.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for expected in (
            "asm.AddComponents3", "NativeTransform", "values.Count != 13",
            "ForceRebuild3(true)", "TransformMatches", "comp.ReferencedConfiguration =",
            "ApplyFixedState", "TRANSFORM_READBACK_MISMATCH",
        ):
            self.assertIn(expected, source)
        # Three native axis vectors are the transpose of the MCP row-major matrix.
        self.assertIn("double[] c0 = { mcp[0], mcp[3], mcp[6] };", source)
        self.assertIn("double[] c1 = { mcp[1], mcp[4], mcp[7] };", source)
        self.assertIn("double[] c2 = { mcp[2], mcp[5], mcp[8] };", source)

    def test_transform_readback_transposes_native_axes_to_mcp_rows(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Assembly.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("d[0], d[3], d[6], d[1], d[4], d[7], d[2], d[5], d[8]", source)
        self.assertIn("world = R * local", source)

    def test_path_mate_is_read_explicitly_but_not_opened_for_creation(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Assembly.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn('case 15: return "path";', source)
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        mate_schema = str(tools["add_mate"].input_schema)
        self.assertNotIn("'path'", mate_schema)
        self.assertIn("PathMate is NOT supported", tools["add_mate"].description)


if __name__ == "__main__":
    unittest.main()
