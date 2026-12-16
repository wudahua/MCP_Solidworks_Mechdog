"""Offline tests for v0.5.8: closed_corner Mark 1/0x40000000 fix and official live_smoke_suite.py."""

from __future__ import annotations

import py_compile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


class V058ClosedCornerAndSmokeSuiteTest(unittest.TestCase):
    def test_closed_corner_uses_official_marks_and_feature_type_names(self) -> None:
        cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.SheetMetal.cs").read_text(encoding="utf-8")
        self.assertIn("1073741824", cs)
        self.assertIn('tn == "ClosedCorner"', cs)
        self.assertIn('tn == "CornerFeat"', cs)

    def test_live_smoke_suite_exists_compiles_and_covers_all_12_tests(self) -> None:
        suite_path = ROOT / "scripts" / "live_smoke_suite.py"
        self.assertTrue(suite_path.is_file())
        py_compile.compile(str(suite_path), doraise=True)
        src = suite_path.read_text(encoding="utf-8")
        for key in (
            "t1_split_body",
            "t2_convert_to_sheet_metal",
            "t3_miter_flange",
            "t4_closed_corner",
            "t5_arc_mid_and_hint",
            "t6_rectangle_cx_cy_revolve",
            "t7_front_offset_auto_compensation",
            "t8_chunked_analyze_and_discard",
            "t9_assembly_gram_schmidt_and_pattern",
            "t10_ir_face_loop_outer_fillet",
            "t11_edges_length_zero_com",
            "t12_feature_map_pagination",
        ):
            self.assertIn(key, src)


if __name__ == "__main__":
    unittest.main()
