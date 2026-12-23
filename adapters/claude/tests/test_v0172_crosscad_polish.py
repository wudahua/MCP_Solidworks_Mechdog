"""v0.17.2 Cross-CAD SW-side closure unit tests (S1/S3/S5/S6)."""
import json
import math
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ADAPTER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ADAPTER_DIR not in sys.path:
    sys.path.insert(0, ADAPTER_DIR)

import crosscad_package
import server
import thin_ir_mapper


class TestV0172CrossCadPolish(unittest.TestCase):
    # --- S6: Principal moments & axes (§8.2) ---
    def test_principal_inertia_diagonal_and_rotated(self):
        # Diagonal tensor: Ixx=1, Iyy=3, Izz=2
        m, ax = server._principal_inertia_3x3(1.0, 3.0, 2.0, 0.0, 0.0, 0.0)
        self.assertAlmostEqual(m[0], 1.0, places=9)
        self.assertAlmostEqual(m[1], 2.0, places=9)
        self.assertAlmostEqual(m[2], 3.0, places=9)
        # Rotate 45 deg in XY plane: Ixx'=2, Iyy'=2, Ixy_eng=+1 (off-diag=-1) -> eigenvalues 1, 3
        m2, ax2 = server._principal_inertia_3x3(2.0, 2.0, 5.0, 1.0, 0.0, 0.0, sign_mode="solidworks_engineering")
        self.assertAlmostEqual(m2[0], 1.0, places=9)
        self.assertAlmostEqual(m2[1], 3.0, places=9)
        self.assertAlmostEqual(m2[2], 5.0, places=9)
        # First eigenvector should be along (1, 1, 0)/sqrt(2)
        dot_diag = abs(ax2[0][0] * math.sqrt(0.5) + ax2[0][1] * math.sqrt(0.5))
        self.assertAlmostEqual(dot_diag, 1.0, places=6)

    def test_evaluate_crosscad_tier_principal_axis_mismatch_fails(self):
        baseline = {
            "mass_properties": {
                "inertia_com_kg_m2": {
                    "Ixx": 2.0, "Iyy": 2.0, "Izz": 5.0,
                    "Ixy": 0.05, "Ixz": 0.0, "Iyz": 0.0,
                    "inertia_product_sign": "solidworks_engineering",
                }
            },
            "acceptance_thresholds": {
                "inertia_diag_rel_diff_max": 0.05,
                "inertia_prod_abs_diff_max": 0.2,
                "principal_moments_rel_diff_max": 0.05,
                "principal_axis_angle_deg_max": 0.5,
            },
        }
        report = {"metrics": [{"metric": "volume", "status": "PASS"}]}
        # Flip sign of Ixy -> rotates principal axes by 90 deg while diagonal moments stay identical!
        mass_kv = {"Ixx": 2.0, "Iyy": 2.0, "Izz": 5.0, "Ixy": -0.05, "Ixz": 0.0, "Iyz": 0.0}
        verdict, extra = server._evaluate_crosscad_tier(baseline, report, mass_kv, None)
        self.assertEqual(verdict, "failed")
        self.assertTrue(extra["principal_moments_ok"])
        self.assertFalse(extra["principal_axes_ok"])
        self.assertGreater(extra["max_principal_axis_angle_deg"], 45.0)

    def test_evaluate_crosscad_tier_degenerate_sphere_skips_axes(self):
        baseline = {
            "mass_properties": {
                "inertia_com_kg_m2": {
                    "Ixx": 1.0, "Iyy": 1.0, "Izz": 1.0,
                    "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0,
                }
            },
            "acceptance_thresholds": {
                "principal_axis_angle_deg_max": 0.01,
            },
        }
        report = {"metrics": [{"metric": "volume", "status": "PASS"}]}
        mass_kv = {"Ixx": 1.0, "Iyy": 1.0, "Izz": 1.0, "Ixy": 1e-9, "Ixz": 0.0, "Iyz": 0.0}
        verdict, extra = server._evaluate_crosscad_tier(baseline, report, mass_kv, None)
        self.assertEqual(verdict, "strict_topology_pass")
        self.assertTrue(extra["principal_moments_ok"])
        self.assertTrue(extra["principal_axes_ok"])

    # --- S5: recipe://usage/index & rebuild_from_ir(allow_unverified=False) ---
    def test_recipe_index_and_submit_doc_cover_crosscad_ir(self):
        idx_text = server._recipe_index()
        self.assertIn("crosscad-ir/1.0", idx_text)
        self.assertIn("submit_feature_graph", idx_text)
        self.assertIn("validate_part_reconstruction", idx_text)
        self.assertIn("crosscad-ir/1.0", server.submit_feature_graph.__doc__ or "")

    def test_rebuild_from_ir_blocks_unverified_when_disallowed(self):
        art = {
            "identity": {"source_file": "dummy.SLDPRT", "source_hash": "abc"},
            "ir": {
                "graph": {"schema_version": "0.17.2", "units": "meters", "nodes": [{"id": "n1", "type": "box", "width": 0.01, "height": 0.01, "depth": 0.01}]},
                "verification": {"status": "unverified", "method": "manual"},
            },
        }
        with tempfile.NamedTemporaryFile("w", suffix=".analysis.json", delete=False, encoding="utf-8") as fh:
            json.dump(art, fh)
            tmp_path = fh.name
        try:
            with self.assertRaises(Exception) as ctx:
                server.rebuild_from_ir(tmp_path, allow_unverified=False)
            self.assertIn("UNVERIFIED_IR_BLOCKED", str(ctx.exception))
        finally:
            os.unlink(tmp_path)

    # --- S3: per_body_volumes_m3_sorted in crosscad_package ---
    def test_extract_baseline_includes_sorted_per_body_volumes(self):
        art = {
            "identity": {"source_hash": "deadbeef"},
            "recipe": {
                "geometry": {"bodies": 2, "faces": 12, "edges": 24, "vertices": 16},
                "mass_properties": {"volume": 0.003, "surface_area": 0.1},
                "bodies": [{"name": "B2", "volume": 0.002}, {"name": "B1", "volume": 0.001}],
            },
        }
        b = crosscad_package.extract_baseline_from_artifact(art)
        self.assertEqual(b.get("per_body_volumes_m3_sorted"), [0.001, 0.002])

    # --- S1: structured _reverse_notes on _failed_ir ---
    def test_failed_ir_emits_structured_reverse_notes(self):
        ir = thin_ir_mapper._failed_ir("VOCABULARY_GAP", "Rib1: rib requires positive thickness", partial_nodes=[{"id": "n1", "type": "sketch"}])
        detail = ir["verification"]["detail"]
        self.assertIn("_reverse_notes", detail)
        note = detail["_reverse_notes"][0]
        self.assertEqual(note["status"], "gap")
        self.assertEqual(note["reason"], "VOCABULARY_GAP")
        self.assertEqual(note["feature"], "Rib1")
        self.assertEqual(note["partial_node_count"], 1)


if __name__ == "__main__":
    unittest.main()
