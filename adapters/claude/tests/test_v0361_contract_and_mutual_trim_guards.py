"""v0.36.1 regression tests: mutual trim pick_points guards, ReadSketch eid, and docs/contract alignment."""
from __future__ import annotations

import pathlib
import unittest

REPO = pathlib.Path(__file__).resolve().parents[3]


class TestV0361ContractAndMutualTrimGuards(unittest.TestCase):
    def test_read_sketch_emits_eid_aligned_with_index(self):
        analyze_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn('ej["index"] = segArr.Count;', analyze_src)
        self.assertIn('ej["eid"] = $"e{segArr.Count + 1}";', analyze_src)

    def test_mutual_trim_guards_and_post_trim_verification(self):
        surf_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "trim(mutual=true, keep_or_remove='keep') requires at least one pick_point on each participating surface body",
            surf_src,
        )
        self.assertIn("unpickedPiecePts", surf_src)
        self.assertIn("mutual PostTrimSurface failed pick_point verification", surf_src)
        self.assertIn("(keepPicked ? ptsArr.Count >= 2 : ptsArr.Count >= 1)", surf_src)
        self.assertIn("var matchedSet = new HashSet<IFace2>();", surf_src)

    def test_docs_and_export_default_alignment(self):
        server_src = (REPO / "adapters" / "claude" / "server.py").read_text(encoding="utf-8")
        cf_text = (REPO / "docs" / "CONTRACT_FREEZE_v1.0.md").read_text(encoding="utf-8")
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        hb = (REPO / "docs" / "OPERATIONS_HANDBOOK.md").read_text(encoding="utf-8")

        self.assertIn('"export_default": "1.2"', server_src)
        self.assertNotIn("**默认导出 & 完整支持**", cf_text)
        self.assertIn("默认导出 `1.2`", cf_text)
        self.assertIn("73/73", cf_text)
        self.assertIn("CrossCAD-IR@v1.4.3", readme)
        self.assertNotIn("CrossCAD-IR@v1.4.0", readme.split("## 3 步快速上手")[1].split("## 参与开发与许可证")[0].split("- **`v0.35.0`")[0])
        self.assertNotIn("适用版本：`v0.34.0`", hb)
        self.assertIn("73/73 PASS", hb)


if __name__ == "__main__":
    unittest.main()
