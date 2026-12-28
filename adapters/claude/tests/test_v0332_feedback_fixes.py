"""Offline regression tests for 2026-12-28 feedback reports (Report A v0.33.1 + Report B v0.26.13)."""
from __future__ import annotations

import json
import math
import pathlib
import re
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]
ADAPTER_DIR = REPO / "adapters" / "claude"
SERVICES_DIR = REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services"
SCHEMAS_PATH = REPO / "execution" / "solidworks" / "contracts" / "tool-schemas.json"

for p in (REPO, ADAPTER_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import execution_client  # noqa: E402
import server  # noqa: E402


def _plane_world_d_from_rigid(
    r: list[float],
    t: list[float],
    point_local: list[float],
    normal_local: list[float],
    d_local: float,
) -> tuple[list[float], list[float], float, float]:
    def xform(v: list[float], translate: bool) -> list[float]:
        tx, ty, tz = t if translate else (0.0, 0.0, 0.0)
        return [
            r[0] * v[0] + r[1] * v[1] + r[2] * v[2] + tx,
            r[3] * v[0] + r[4] * v[1] + r[5] * v[2] + ty,
            r[6] * v[0] + r[7] * v[1] + r[8] * v[2] + tz,
        ]

    pw = xform(point_local, True)
    nw = xform(normal_local, False)
    d_from_pt = nw[0] * pw[0] + nw[1] * pw[1] + nw[2] * pw[2]
    d_from_shift = d_local + (nw[0] * t[0] + nw[1] * t[1] + nw[2] * t[2])
    return pw, nw, d_from_pt, d_from_shift


class TestV0332FeedbackFixes(unittest.TestCase):
    def test_transform_entity_array_to_world_updates_plane_d_and_raw_normal(self):
        src = (SERVICES_DIR / "SolidWorksService.Assembly.cs").read_text(encoding="utf-8")
        start = src.index("private static void TransformEntityArrayToWorld(")
        end = src.index("private JObject ReadComponentEntities(", start)
        body = src[start:end]

        self.assertIn('xformVec(o, "surface_normal_raw", false);', body)
        self.assertIn('if (o["d"] != null)', body)
        self.assertIn('o["d"] = R6(nw[0] * pw[0] + nw[1] * pw[1] + nw[2] * pw[2]);', body)
        self.assertIn('dLocal + (nw[0] * tx + nw[1] * ty + nw[2] * tz)', body)

        # Mathematical identity check: 90-deg Z rotation + translation (0.15, -0.25, 2.202)
        c, s = math.cos(math.pi / 3.0), math.sin(math.pi / 3.0)
        r = [c, -s, 0.0, s, c, 0.0, 0.0, 0.0, 1.0]
        t = [0.15, -0.25, 2.202]
        n_loc = [0.0, 0.0, 1.0]
        p_loc = [0.03, -0.02, 0.05]
        d_loc = sum(a * b for a, b in zip(n_loc, p_loc))
        pw, nw, d_pt, d_shift = _plane_world_d_from_rigid(r, t, p_loc, n_loc, d_loc)
        self.assertAlmostEqual(d_pt, d_shift, places=12)
        self.assertAlmostEqual(sum(a * b for a, b in zip(nw, pw)) - d_pt, 0.0, places=12)
        self.assertGreater(abs(d_pt - d_loc), 2.0)

    def test_export_document_and_batch_export_contracts(self):
        src = (SERVICES_DIR / "SolidWorksService.cs").read_text(encoding="utf-8")
        self.assertIn("private bool TryExportSingleFormat(", src)
        for token in (
            "swSTLComponentsIntoOneFile",
            "swSTLDontTranslateToPositive",
            "finally",
            "System.IO.File.Exists(filePath)",
            '"EXPORT_TARGET_MISSING"',
            '"EXPORT_EMPTY_FILE"',
            "DocumentType = DocumentTypeName(modelDoc)",
            '"exported_file"',
            '"exported_files"',
            '"file_size_bytes"',
            '"verified_on_disk"',
            "Features = new List<string>()",
        ):
            self.assertIn(token, src, f"Missing expected export contract token: {token}")
        # Neither ExportDocument nor BatchExport should hardcode isDrawing ? "DRAWING" : "PART".
        export_start = src.index("public ExecutionResponse ExportDocument(")
        batch_end = src.index("catch (COMException ex)", src.index("public ExecutionResponse BatchExport("))
        export_slice = src[export_start:batch_end]
        self.assertNotIn('isDrawing ? "DRAWING" : "PART"', export_slice)
        self.assertEqual(export_slice.count("DocumentType = DocumentTypeName(modelDoc)"), 2)

    def test_analyze_no_solid_bodies_and_base_flange_override_k_factor(self):
        src = (SERVICES_DIR / "SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn('"NO_SOLID_BODIES"', src)
        self.assertIn("Document has 0 solid bodies", src)

        bf_start = src.index("private void TryReadBaseFlange(")
        bf_end = src.index("private void TryReadSketchedBend(", bf_start)
        bf_body = src[bf_start:bf_end]
        for token in (
            "def.OverrideKFactor",
            'bj["override_k_factor"] = overrideKFactor;',
            'bj["use_gauge_table"] = true;',
            "ISheetMetalFeatureData",
            '"base_flange_override"',
            '"sheet_metal_default"',
            '"base_flange_fallback"',
        ):
            self.assertIn(token, bf_body, f"Missing BaseFlange token: {token}")

    def test_edit_feature_vs_delete_feature_defaults_and_docs(self):
        tm = server.mcp._tool_manager
        ef_props = tm.get_tool("edit_feature").parameters["properties"]
        df_props = tm.get_tool("delete_feature").parameters["properties"]
        self.assertIs(ef_props["delete_absorbed"]["default"], False)
        self.assertIs(df_props["delete_absorbed"]["default"], True)

        ef_doc = server.edit_feature.__doc__ or ""
        df_doc = server.delete_feature.__doc__ or ""
        self.assertIn("delete_feature", ef_doc)
        self.assertIn("True", ef_doc)
        self.assertIn("edit_feature", df_doc)
        self.assertIn("False", df_doc)

        schemas = json.loads(SCHEMAS_PATH.read_text(encoding="utf-8"))
        self.assertIn("delete_feature", schemas["edit_feature"]["input"]["params"]["delete_absorbed"])
        self.assertIn("edit_feature", schemas["delete_feature"]["input"]["params"]["delete_absorbed"])
        self.assertIn("EXPORT_TARGET_MISSING", schemas["export_document"]["description"])
        self.assertIn("verified_on_disk", schemas["export_document"]["output"])
        self.assertIn("verified_on_disk", schemas["batch_export"]["output"])

    def test_execution_client_long_op_timeouts(self):
        ec_src = (ADAPTER_DIR / "execution_client.py").read_text(encoding="utf-8")
        self.assertIn("LONG_OP_TOOLS", ec_src)
        for tool in (
            "export_document",
            "batch_export",
            "open_document",
            "save_document",
            "close_document",
            "analyze_assembly",
            "add_mate",
            "add_mates",
        ):
            self.assertIn(f'"{tool}"', ec_src)
        self.assertIsNotNone(execution_client.MATE_HTTP_TIMEOUT)

    def test_readme_redline_and_crosscad_l3_alignment(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        # Red line: never put bare backticked split_body or move_copy_body in README.md.
        self.assertIsNone(re.search(r"`split_body`", readme))
        self.assertIsNone(re.search(r"`move_copy_body`", readme))
        self.assertGreaterEqual(
            len(re.findall(r"\b(?:2[2-9]|[3-9]\d)/(?:2[2-9]|[3-9]\d) `PASS_CORE_STRICT`", readme)),
            2,
        )
        self.assertRegex(readme, r"\b\d{2,} 离线门禁")


if __name__ == "__main__":
    unittest.main()
