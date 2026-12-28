"""Unit tests for scripts/evaluate_crosscad_rebuild.py acceptance math helpers."""
import math
import os
import sys
import unittest
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent.parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import evaluate_crosscad_rebuild as ecr  # noqa: E402


class TestAcceptanceHelpers(unittest.TestCase):
    def test_jacobi_eigen_3x3_diagonal_and_symmetric(self):
        vals, vecs = ecr.compute_eigen_3x3([[3.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 2.0]])
        self.assertAlmostEqual(vals[0], 1.0, places=9)
        self.assertAlmostEqual(vals[1], 2.0, places=9)
        self.assertAlmostEqual(vals[2], 3.0, places=9)
        self.assertAlmostEqual(abs(vecs[0][1]), 1.0, places=9)

        # Rotated 2D block
        sym = [[2.0, -0.5, 0.0], [-0.5, 2.0, 0.0], [0.0, 0.0, 5.0]]
        vals2, vecs2 = ecr.compute_eigen_3x3(sym)
        self.assertAlmostEqual(vals2[0], 1.5, places=9)
        self.assertAlmostEqual(vals2[1], 2.5, places=9)
        self.assertAlmostEqual(vals2[2], 5.0, places=9)
        self.assertAlmostEqual(abs(vecs2[2][2]), 1.0, places=9)

    def test_axisymmetric_double_root_principal_axis_angle(self):
        # Two equal transverse moments -> compare only unique symmetry axis I3
        base_pm = [0.01, 0.01, 0.02]
        base_ax = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
        # Rotate XY by 45 degrees while keeping Z axis identical
        c = math.sqrt(0.5)
        meas_ax = [[c, c, 0.0], [-c, c, 0.0], [0.0, 0.0, -1.0]]
        angle, deg = ecr.compare_principal_axes(base_pm, base_ax, [0.01, 0.01, 0.02], meas_ax)
        self.assertEqual(deg, "double_root_01")
        self.assertAlmostEqual(angle, 0.0, places=9)

    def test_classify_tier_strict_approx_fail(self):
        strict = {
            "volume_rel_error": 5e-5,
            "area_rel_error": 5e-5,
            "bbox_max_abs_error_m": 1e-6,
            "cg_dist_m": 2e-6,
            "principal_moments_max_rel_error": 5e-5,
            "principal_axis_max_angle_deg": 0.005,
        }
        self.assertEqual(ecr.classify_tier(strict), "core_strict")

        approx = dict(strict, volume_rel_error=5e-4, cg_dist_m=2e-5)
        self.assertEqual(ecr.classify_tier(approx), "approximated")

        fail = dict(approx, cg_dist_m=8e-5)
        self.assertEqual(ecr.classify_tier(fail), "fail")

        asm_strict = {
            "volume_rel_error": 1e-5,
            "area_rel_error": 1e-5,
            "bbox_max_abs_error_m": 1e-6,
            "cg_dist_m": 1e-6,
            "principal_moments_max_rel_error": None,
            "principal_axis_max_angle_deg": None,
        }
        self.assertEqual(ecr.classify_tier(asm_strict, is_assembly=True), "core_strict")

    def test_verify_manifest_hashes_read_only_out_ir(self):
        ir_root = Path(r"C:\Users\Administrator\Downloads\挖掘机履带底盘Out_IR")
        if not (ir_root / "manifest.json").is_file():
            self.skipTest("Out_IR package not present")
        res = ecr.verify_manifest_hashes(ir_root)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mismatches"], [])
        self.assertEqual(res["checked"], 12)

    def test_physics_iso_tensor_sign_matches_track_shoe_baseline(self):
        baseline = {
            "volume_m3": 0.02250821415515615,
            "surface_area_m2": 1.0529257619984052,
            "cg_m": [-0.16986723699692885, 0.11598271298005114, 0.0],
            "bounding_box": {"min": [-0.48499905395507814, 0.0, -0.40575], "max": [0.0, 0.19, 0.40575]},
            "inertia_com_kg_m2": {
                "Ixx": 0.0013508891021006624,
                "Iyy": 0.0016117073448571975,
                "Izz": 0.00034397006845158845,
                "Ixy": -3.4838754180087894e-06,
                "Ixz": 0.0,
                "Iyz": 0.0,
            },
            "principal_moments_m5": [0.00034397006845158845, 0.0013508425745917317, 0.0016117538723661277],
        }
        mass_obj = {
            "volume": 0.0225025657,
            "surface_area": 1.0523637,
            "cx": -0.16986135,
            "cy": 0.11598271,
            "cz": 0.0,
            "principal_moments": [0.0003439667815719101, 0.0013502973245790781, 0.0016112086998247327],
            "principal_axes": [
                [0.0, 0.0, 1.0],
                [0.9999108881285155, 0.01334974913784851, 0.0],
                [-0.01334974913784851, 0.9999108881285155, 0.0],
            ],
        }
        geom_obj = {
            "bbox_min_x": -0.485, "bbox_min_y": 0.0, "bbox_min_z": -0.40575,
            "bbox_max_x": 0.0, "bbox_max_y": 0.19, "bbox_max_z": 0.40575,
            "bbox_method": "extreme_point_tight",
        }
        metrics = ecr.evaluate_model_metrics(baseline, mass_obj, geom_obj, is_assembly=False)
        self.assertLess(metrics["principal_axis_max_angle_deg"], 0.01)
        self.assertEqual(metrics["tier"], "approximated")


if __name__ == "__main__":
    unittest.main()
