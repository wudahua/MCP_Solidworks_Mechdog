"""Offline tests for actionable execution errors and edge-selection diagnostics."""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER = os.path.dirname(_HERE)
_REPO = os.path.dirname(os.path.dirname(_ADAPTER))
if _ADAPTER not in sys.path:
    sys.path.insert(0, _ADAPTER)

from response_mapper import map_response  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402


class ExecutionDiagnosticTests(unittest.TestCase):
    def test_mapper_preserves_all_optional_error_details(self):
        with self.assertRaises(ToolError) as ctx:
            map_response({
                "status": "FAILED",
                "error": {
                    "code": "EDGE_SELECTION_FAILED",
                    "message": "injected",
                    "tool": "add_edge_feature",
                    "stage": "select_edges",
                    "hresult": -2147467259,
                    "selected_count": 8,
                    "required_count": 50,
                },
            })
        text = str(ctx.exception)
        for expected in (
            "EDGE_SELECTION_FAILED", "add_edge_feature", "select_edges",
            "-2147467259", "selected_count=8", "required_count=50",
        ):
            self.assertIn(expected, text)

    def test_mapper_stays_compact_without_optional_details(self):
        with self.assertRaises(ToolError) as ctx:
            map_response({"status": "FAILED", "error": {"code": "X", "message": "Y"}})
        self.assertEqual(str(ctx.exception), "CAD operation failed | code=X | message=Y")

    def test_edge_feature_uses_mark_one_and_checks_selection_count(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.Features.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("SelectEdgeWithMark", source)
        self.assertIn("CreateSelectData()", source)
        self.assertIn("selData.Mark = 1", source)
        self.assertIn("entity.Select4(append, selData)", source)
        self.assertIn("GetSelectedObjectCount2(-1)", source)
        self.assertIn('stage: "select_edges"', source)
        self.assertIn('stage: "create_edge_feature"', source)
        self.assertNotIn("edgeEnt.Select4(i > 0, null)", source)


    def test_save_and_export_return_the_guard_advanced_state_version(self):
        path = os.path.join(
            _REPO, "execution", "solidworks", "SolidworksExecution", "Services",
            "SolidWorksService.cs",
        )
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        for method in ("SaveDocument", "ExportDocument", "BatchExport"):
            marker = f"public ExecutionResponse {method}(ToolRequest request)"
            start = source.index(marker)
            end = source.find("public ExecutionResponse ", start + len(marker))
            block = source[start:end if end >= 0 else len(source)]
            self.assertIn("int completedStateVersion = _guard.GetCurrentStateVersion() + 1", block)
            self.assertGreaterEqual(block.count("StateVersion = completedStateVersion"), 2)
            self.assertIn("_guard.RegisterCompleted(request.OperationId, response)", block)


if __name__ == "__main__":
    unittest.main()
