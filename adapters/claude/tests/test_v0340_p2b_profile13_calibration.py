"""v0.34.0 unit tests for P2-B Profile 1.3 RFC pre-calibration (draft, rib, and SW report)."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))

from pycompiler import ir_schema  # noqa: E402


class TestP2BProfile13Calibration(unittest.TestCase):
    def test_draft_profile13_candidate_normalization_all_datums(self) -> None:
        cases = (
            ("front", [0.0, 0.0, 1.0], False),
            ("front", [0.0, 0.0, -1.0], True),
            ("top", [0.0, 1.0, 0.0], False),
            ("top", [0.0, -1.0, 0.0], True),
            ("right", [1.0, 0.0, 0.0], False),
            ("right", [-1.0, 0.0, 0.0], True),
        )
        for datum, pull_dir, want_rev in cases:
            g = {
                "schema_version": "crosscad-ir/1.2",
                "extrude_direction_basis": "sketch_frame",
                "units": "meters",
                "nodes": [
                    {
                        "id": "d1",
                        "type": "draft",
                        "neutral_plane": {"datum": datum},
                        "pull_direction": pull_dir,
                        "angle": math.radians(5.0),
                        "faces": [{"kind": "plane", "near": [0.02, 0.0, 0.015]}],
                    }
                ],
            }
            norm = ir_schema.normalize_crosscad_ir(g)
            d1 = norm["nodes"][0]
            self.assertEqual(d1["plane"], datum)
            self.assertAlmostEqual(d1["angle_deg"], 5.0, places=9)
            self.assertIs(d1["reverse"], want_rev)
            self.assertEqual(ir_schema.validate(norm), [])

    def test_draft_rejects_angle_ge_90_deg(self) -> None:
        g = {
            "schema_version": "crosscad-ir/1.2",
            "extrude_direction_basis": "sketch_frame",
            "units": "meters",
            "nodes": [
                {
                    "id": "d_bad",
                    "type": "draft",
                    "neutral_plane": "front",
                    "angle": math.pi / 2.0,
                    "faces": [{"kind": "plane", "near": [0.02, 0.0, 0.015]}],
                }
            ],
        }
        norm = ir_schema.normalize_crosscad_ir(g)
        errs = ir_schema.validate(norm)
        self.assertTrue(any("angle_deg" in e for e in errs), msg=errs)

    def test_rib_profile13_candidate_normalization(self) -> None:
        def _run_rib(extra: dict) -> dict:
            g = {
                "schema_version": "crosscad-ir/1.2",
                "extrude_direction_basis": "sketch_frame",
                "units": "meters",
                "nodes": [
                    {
                        "id": "sk",
                        "type": "sketch",
                        "ref": {"datum": "front"},
                        "profile": [{"kind": "line", "x1": -0.02, "y1": 0.0, "x2": 0.02, "y2": 0.0}],
                    },
                    {"id": "r1", "type": "rib", "sketch": "sk", "thickness": 0.004, **extra},
                ],
            }
            norm = ir_schema.normalize_crosscad_ir(g)
            self.assertEqual(ir_schema.validate(norm), [])
            return norm["nodes"][1]

        r_both = _run_rib({"direction": "normal_to_sketch", "thickness_side": "both", "flip_material": False})
        self.assertTrue(r_both["is_norm_to_sketch"])
        self.assertTrue(r_both["two_sided"])
        self.assertFalse(r_both["reverse_material_dir"])

        r_s1 = _run_rib({"direction": "normal_to_sketch", "thickness_side": "side1", "flip_material": True})
        self.assertTrue(r_s1["is_norm_to_sketch"])
        self.assertFalse(r_s1["two_sided"])
        self.assertFalse(r_s1["reverse_thickness_dir"])
        self.assertTrue(r_s1["reverse_material_dir"])

        r_s2 = _run_rib({"direction": "parallel_to_sketch", "thickness_side": "side2"})
        self.assertFalse(r_s2["is_norm_to_sketch"])
        self.assertFalse(r_s2["two_sided"])
        self.assertTrue(r_s2["reverse_thickness_dir"])

        # Backwards compatibility: existing symmetric flag still maps
        r_sym = _run_rib({"symmetric": True})
        self.assertTrue(r_sym["two_sided"])
        self.assertTrue(r_sym["is_norm_to_sketch"])

    def test_calibration_report_exists_utf8_no_bom(self) -> None:
        report = REPO_ROOT / "docs" / "P2B_PROFILE13_SW_CALIBRATION.md"
        self.assertTrue(report.is_file(), f"missing {report}")
        raw = report.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "report must be UTF-8 without BOM")
        text = raw.decode("utf-8")
        self.assertIn("InsertMultiFaceDraft", text)
        self.assertIn("InsertRib", text)
        self.assertIn("edge_flange", text)


if __name__ == "__main__":
    unittest.main()
