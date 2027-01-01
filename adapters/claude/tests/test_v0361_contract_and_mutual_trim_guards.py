"""v0.36.1 regression tests: mutual trim pick_points guards, ReadSketch eid, and docs/contract alignment."""
from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import sys

REPO = pathlib.Path(__file__).resolve().parents[3]
_ADAPTER_DIR = str(REPO / "adapters" / "claude")
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

import crosscad_package  # noqa: E402
import server  # noqa: E402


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

    def test_save_assembly_analysis_and_crosscad_package_world_tight_bbox(self):
        captured_calls = []

        def fake_call_raw(tool, params):
            captured_calls.append((tool, dict(params)))
            if tool == "analyze_assembly" and params.get("analysis_type") == "components":
                payload = {"component_count": 1, "components": []}
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
            if tool == "analyze_assembly" and params.get("analysis_type") == "mates":
                payload = {"mate_count": 0, "total_mate_count": 0, "has_more": False, "mates": []}
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
            if tool == "analyze_assembly" and params.get("analysis_type") == "geometry":
                payload = {
                    "component_count": 23,
                    "evaluated_leaf_components": 23,
                    "fallback_components": 0,
                    "bbox_method": "component_extreme_point_world_tight",
                    "bbox_is_conservative": False,
                    "bbox_min_x": -0.196674676,
                    "bbox_min_y": -0.009755368,
                    "bbox_min_z": 0.02456444,
                    "bbox_max_x": -0.043126603,
                    "bbox_max_y": 0.108400099,
                    "bbox_max_z": 0.05856444,
                    "bbox_dx": 0.153548073,
                    "bbox_dy": 0.118155467,
                    "bbox_dz": 0.034,
                }
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {"status": "COMPLETED", "cadState": {"features": ["volume=5.7e-5", "surface_area=0.0355"]}}
            return {"status": "COMPLETED", "cadState": {"features": []}}

        with tempfile.TemporaryDirectory() as td:
            asm_file = pathlib.Path(td) / "demo.SLDASM"
            asm_file.write_bytes(b"placeholder")
            with patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server._save_assembly_analysis(str(asm_file), "deadbeef" * 8)
            self.assertIn("COMPLETED", out)
            art_path = pathlib.Path(td) / ".mechdog" / "demo.SLDASM.analysis.json"
            art = json.loads(art_path.read_text(encoding="utf-8"))
            self.assertIn(
                ("analyze_assembly", {"analysis_type": "geometry", "bbox_mode": "tight", "precision": 9}),
                captured_calls,
            )
            self.assertEqual(art["recipe"]["geometry"]["bbox_method"], "component_extreme_point_world_tight")
            self.assertEqual(art["recipe"]["bbox"]["min_x"], -0.196674676)
            bl = crosscad_package.extract_baseline_from_artifact(art)
            self.assertEqual(bl["tight_bbox_m"]["basis"], "solidworks_GetExtremePoint_world_tight")
            self.assertEqual(bl["tight_bbox_m"]["min"], [-0.196674676, -0.009755368, 0.02456444])
            self.assertEqual(bl["tight_bbox_m"]["max"], [-0.043126603, 0.108400099, 0.05856444])


if __name__ == "__main__":
    unittest.main()
