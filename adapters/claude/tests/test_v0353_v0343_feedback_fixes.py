"""Offline unit tests for v0.34.3 SW2026 feedback fixes:
1. analysis-artifact.schema.json, recipe-usage.md, and compare_parts.__doc__ formalize
   PASS_GEOMETRY_EQUIV_ZERO_AREA / ignore_zero_area_faces and scale parameter kind.
2. _collect_parameters lifts uniform & non-uniform Scale feature parameters.
3. thin_ir_mapper._extrude_node omits ignored 'reversed' on mid_plane / through_all_both.
4. compare_parts(..., detail='faces', ignore_zero_area_faces=False) emits self-explaining
   zero-area sliver retry hint when only zero-area faces differ.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402


class TestV0343FeedbackFixes(unittest.TestCase):
    def test_contract_and_docs_formalize_zero_area_and_scale(self) -> None:
        schema_path = REPO_ROOT / "cad-planner" / "contracts" / "analysis-artifact.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertIn("PASS_GEOMETRY_EQUIV_ZERO_AREA", schema["verified_definition"])
        self.assertIn("ignore_zero_area_faces=True", schema["verified_definition"])
        self.assertIn("zero_area_sliver_only=true", schema["verified_definition"])
        self.assertIn("verified_by", schema["ir"]["verification"]["detail"])
        self.assertIn("scale", schema["parameters"]["entry"])

        recipe_text = (REPO_ROOT / "cad-planner" / "recipe-usage.md").read_text(encoding="utf-8")
        self.assertIn("PASS_GEOMETRY_EQUIV_ZERO_AREA", recipe_text)
        self.assertIn("ignore_zero_area_faces=True", recipe_text)

        doc = server.compare_parts.__doc__ or ""
        self.assertIn("ignore_zero_area_faces", doc)
        self.assertIn("PASS_GEOMETRY_EQUIV_ZERO_AREA", doc)
        self.assertIn("density_normalized", doc)

    def test_collect_parameters_lifts_uniform_and_nonuniform_scale(self) -> None:
        features = {
            "features": [
                {
                    "name": "Scale2",
                    "type": "Scale",
                    "scale": {
                        "type": "centroid",
                        "uniform": True,
                        "factor": 0.45,
                        "scale_x": 0.45,
                        "scale_y": 0.45,
                        "scale_z": 0.45,
                    },
                },
                {
                    "name": "Scale3",
                    "type": "Scale",
                    "scale": {
                        "type": "origin",
                        "uniform": False,
                        "scale_x": 1.2,
                        "scale_y": 0.8,
                        "scale_z": 1.0,
                    },
                },
                {
                    "name": "Boss-Extrude1",
                    "type": "Extrusion",
                    "dimensions": [{"name": "D1@Boss-Extrude1@Part1.Part", "value_si": 0.02}],
                },
            ]
        }
        params: list = []
        server._collect_parameters(features, params)
        self.assertEqual(
            params,
            [
                {
                    "name": "Scale@Scale2",
                    "value_si": 0.45,
                    "feature": "Scale2",
                    "kind": "scale",
                    "uniform": True,
                    "about": "centroid",
                },
                {
                    "name": "ScaleX@Scale3",
                    "value_si": 1.2,
                    "feature": "Scale3",
                    "kind": "scale",
                    "uniform": False,
                    "about": "origin",
                },
                {
                    "name": "ScaleY@Scale3",
                    "value_si": 0.8,
                    "feature": "Scale3",
                    "kind": "scale",
                    "uniform": False,
                    "about": "origin",
                },
                {
                    "name": "ScaleZ@Scale3",
                    "value_si": 1.0,
                    "feature": "Scale3",
                    "kind": "scale",
                    "uniform": False,
                    "about": "origin",
                },
                {
                    "name": "D1@Boss-Extrude1@Part1.Part",
                    "value_si": 0.02,
                    "feature": "Boss-Extrude1",
                },
            ],
        )

    def test_extrude_node_omits_reversed_for_bidirectional_ends(self) -> None:
        n_mid = thin_ir_mapper._extrude_node(
            {"name": "Boss1", "type": "Extrusion"},
            {"operation": "boss", "end": "mid_plane", "depth": 0.02, "reversed": False},
        )
        self.assertNotIn("reversed", n_mid)

        n_tab = thin_ir_mapper._extrude_node(
            {"name": "Cut1", "type": "Cut"},
            {"operation": "cut", "end": "through_all_both", "reversed": True},
        )
        self.assertNotIn("reversed", n_tab)

        n_blind = thin_ir_mapper._extrude_node(
            {"name": "Boss2", "type": "Extrusion"},
            {"operation": "boss", "end": "blind", "depth": 0.02, "reversed": False},
        )
        self.assertIs(n_blind["reversed"], False)

    def test_compare_parts_strict_fail_emits_zero_area_sliver_hint(self) -> None:
        geo_seq = iter([
            {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=2", "edges=4", "vertices=4"]}},
            {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=1", "edges=4", "vertices=4"]}},
        ])
        face_seq = iter([
            {"status": "COMPLETED", "cadState": {"features": [json.dumps({"faces": [
                {"i": 0, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.002},
                {"i": 1, "kind": "bspline", "planar": False, "area": 0.0},
            ]})]}},
            {"status": "COMPLETED", "cadState": {"features": [json.dumps({"faces": [
                {"i": 0, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.002},
            ]})]}},
        ])

        def _fake_call_raw(tool, params):
            at = params.get("analysis_type")
            if tool == "analyze_model" and at == "geometry":
                return next(geo_seq)
            if tool == "analyze_model" and at == "mass_properties":
                return {
                    "status": "COMPLETED",
                    "cadState": {
                        "features": [
                            "volume=1e-5", "surface_area=0.004",
                            "cx=0.0", "cy=0.0", "cz=0.0",
                            "density=1000.0",
                            "Ixx=1e-9", "Iyy=2e-9", "Izz=3e-9",
                            "Ixy=0.0", "Ixz=0.0", "Iyz=0.0",
                        ]
                    },
                }
            if tool == "analyze_model" and at == "faces":
                return next(face_seq)
            return {"status": "COMPLETED", "cadState": {"features": []}}

        ref_a = {"kind": "title", "value": "A.SLDPRT", "title": "A.SLDPRT"}
        ref_b = {"kind": "title", "value": "B.SLDPRT", "title": "B.SLDPRT"}
        with mock.patch.object(server, "_compare_references", return_value=(ref_a, ref_b)), \
             mock.patch.object(server, "_read_compare_identity", side_effect=lambda r, l: {"label": l, "title": r["title"], "path": "", "sha256": "", "same_stem_sequential": False}), \
             mock.patch.object(server, "_assert_distinct_compare_documents"), \
             mock.patch.object(server, "_call_raw", side_effect=_fake_call_raw):
            out = server.compare_parts("A.SLDPRT", "B.SLDPRT", detail="faces", ignore_zero_area_faces=False)
        self.assertIn("verified_criteria=FAIL", out)
        self.assertIn("zero_area_sliver_only=true(count=1)", out)
        self.assertIn("hint=strict_FAIL_only_zero_area_slivers_differ(retry with ignore_zero_area_faces=True)", out)


if __name__ == "__main__":
    unittest.main()
