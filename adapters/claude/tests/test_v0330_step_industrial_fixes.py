"""Unit tests for v0.33.0 industrial STEP reverse & evaluator fixes."""
from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = Path(__file__).resolve().parent
_CLAUDE_DIR = _TESTS_DIR.parent
_REPO_ROOT = _CLAUDE_DIR.parent.parent
_PLANNER_DIR = _REPO_ROOT / "cad-planner"
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
for _p in (str(_CLAUDE_DIR), str(_PLANNER_DIR), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import evaluate_crosscad_rebuild as ecr  # noqa: E402
from step_reverse import pipeline, quiddity_adapter as qa  # noqa: E402


class TestV0330StepIndustrialFixes(unittest.TestCase):
    def test_prismatic_pocket_uses_mid_plane_at_midpoint(self):
        rec = {
            "fingerprints": {
                "faces": [
                    {"surface": "plane", "normal": [-1, 0, 0], "support": [-50, 0, 0]},
                    {"surface": "plane", "normal": [1, 0, 0], "support": [50, 0, 0]},
                    {"surface": "plane", "normal": [0, -1, 0], "support": [0, -35, 0]},
                    {"surface": "plane", "normal": [0, 1, 0], "support": [0, 35, 0]},
                    {"surface": "plane", "normal": [0, 0, -1], "support": [0, 0, 0]},
                    {"surface": "plane", "normal": [0, 0, 1], "support": [0, 0, 35]},
                ]
            },
            "prismatic_pockets": [
                {
                    "at": [0.0, 0.0, 19.5],
                    "axis": "z",
                    "depth": 31.0,
                    "open_sign": 1,
                    "section": [[-46.0, 31.0], [-46.0, -31.0], [46.0, -31.0], [46.0, 31.0]],
                    "sides": 4,
                }
            ],
        }
        nodes, warns = qa._build_prismatic_ir_nodes(rec, [], [])
        self.assertEqual(warns, [])
        sk = next(n for n in nodes if n["type"] == "sketch" and len(n["profile"]) == 4)
        cut = next(n for n in nodes if n["type"] == "extrude" and n["sketch"] == sk["id"])
        self.assertAlmostEqual(sk["ref"]["offset"], 0.0195, places=6)
        self.assertEqual(cut["end"], "mid_plane")
        self.assertAlmostEqual(cut["depth"], 0.031, places=6)
        self.assertNotIn("reversed", cut)

    def test_turned_steps_bolt_circle_flange_synthesis(self):
        fake_rec = {
            "document": {"face_count": 21},
            "turned_steps": [
                {"axis": "z", "diameter": 100.0, "lo": -10.1894393, "hi": 1.8105607, "origin": [0.0, 0.0, 10.1894393]},
                {"axis": "z", "diameter": 50.0, "lo": 1.8105607, "hi": 21.8105607, "origin": [0.0, 0.0, 10.1894393]},
            ],
            "holes": [
                {"axis": [0, 0, -1], "location": [0, 0, 32.0], "diameter": 24.0, "depth": 32.0, "bottom": "through"},
                {"axis": [0, 0, -1], "location": [38.0, 0, 12.0], "diameter": 8.0, "depth": 12.0, "bottom": "through"},
            ],
        }
        with tempfile.NamedTemporaryFile(suffix=".STEP") as tf:
            with mock.patch.object(qa._quiddity, "recognise", return_value=fake_rec):
                res = qa.analyze_step_with_quiddity(tf.name)
        rev_nodes = res["revolve_nodes"]
        self.assertEqual(sum(1 for n in rev_nodes if n["type"] == "revolve"), 1)
        cuts = [n for n in rev_nodes if n["type"] == "extrude" and n["operation"] == "cut"]
        self.assertEqual(len(cuts), 2)
        rev_sk = next(n for n in rev_nodes if n["id"] == "q_sk_rev")
        # Z axis maps to top plane v = -z -> [0, 32mm] maps to [-0.032, 0.0]
        ys = [seg["y1"] for seg in rev_sk["profile"] if seg["kind"] == "line"] + [seg["y2"] for seg in rev_sk["profile"] if seg["kind"] == "line"]
        self.assertAlmostEqual(min(ys), -0.032, places=4)
        self.assertAlmostEqual(max(ys), 0.0, places=4)

    def test_multi_body_turned_revolve_synthesis(self):
        fake_rec = {
            "document": {"face_count": 10},
            "turned_bodies": [
                {"axis": "z", "axis_point": [-30.0, 0.0, 25.0], "body_key": {"id": 1}, "bores": [], "length": 50.0, "od": 20.0},
                {"axis": "z", "axis_point": [30.0, 0.0, 15.0], "body_key": {"id": 2}, "bores": [{"diameter": 22.0, "span": [-15.0, 15.0]}], "length": 30.0, "od": 36.0},
            ],
            "holes": [
                {"axis": [0, 0, -1], "location": [30.0, 0.0, 30.0], "diameter": 22.0, "depth": 30.0, "bottom": "through"},
            ],
        }
        with tempfile.NamedTemporaryFile(suffix=".STEP") as tf:
            with mock.patch.object(qa._quiddity, "recognise", return_value=fake_rec):
                res = qa.analyze_step_with_quiddity(tf.name)
        revs = [n for n in res["revolve_nodes"] if n["type"] == "revolve"]
        self.assertEqual(len(revs), 2)
        self.assertNotIn("merge_result", revs[0])
        self.assertIs(revs[1].get("merge_result"), False)
        # Bore of body 2 must NOT be duplicated as a separate hole cut
        cuts = [n for n in res["revolve_nodes"] if n["type"] == "extrude" and n["operation"] == "cut"]
        self.assertEqual(len(cuts), 0)

    def test_coaxial_cone_countersink_synthesis(self):
        rec = {
            "fingerprints": {
                "faces": [
                    {"surface": "plane", "normal": [-1, 0, 0], "support": [-50, 0, 0]},
                    {"surface": "plane", "normal": [1, 0, 0], "support": [50, 0, 0]},
                    {"surface": "plane", "normal": [0, -1, 0], "support": [0, -25, 0]},
                    {"surface": "plane", "normal": [0, 1, 0], "support": [0, 25, 0]},
                    {"surface": "plane", "normal": [0, 0, -1], "support": [0, 0, 0]},
                    {"surface": "plane", "normal": [0, 0, 1], "support": [0, 0, 12]},
                    {"surface": "cone", "parameters": {"semi_angle": 45.0}, "axis": [0, 0, 1], "support": [-28.0, 0.0, 5.0], "centroid": [-28.0, -3.85, 11.05]},
                    {"surface": "cone", "parameters": {"semi_angle": 45.0}, "axis": [0, 0, 1], "support": [-28.0, 0.0, 5.0], "centroid": [-28.0, 3.85, 11.05]},
                ]
            },
            "holes": [
                {"axis": [0, 0, -1], "location": [-28.0, 0.0, 10.0], "diameter": 10.0, "depth": 10.0, "bottom": "through"},
            ],
        }
        nodes, warns = qa._build_prismatic_ir_nodes(rec, [], [])
        self.assertEqual(warns, [])
        chams = [n for n in nodes if n["type"] == "chamfer"]
        self.assertEqual(len(chams), 1)
        self.assertAlmostEqual(chams[0]["distance"], 0.002, places=6)
        self.assertAlmostEqual(chams[0]["angle"], math.pi / 4.0, places=6)
        # Anchor placed directly on circle rim (-28 + 5 = -23 mm, y=0, z=12 mm)
        self.assertEqual(chams[0]["edges"][0]["near"], [-0.023, 0.0, 0.012])

    def test_pipeline_skips_unresolved_cosmetic_modifier(self):
        calls = []

        class _FakeServer:
            def submit_feature_graph(self, graph, **kwargs):
                g = json.loads(graph)
                calls.append(len(g["nodes"]))
                if any(n["type"] == "fillet" for n in g["nodes"]):
                    return "FAILED | REFERENCE_UNRESOLVED | node qf1 (fillet) step=resolve_edges_by_anchor"
                return "COMPLETED | IR built 2/2 nodes"

            def save_document(self, p):
                return "COMPLETED"

            def compare_parts(self, a, b, **kwargs):
                return "COMPLETED | verified_criteria=FAIL | dV=1.2000%"

        fake_q = {"face_count": 10, "face_accounting": {"accounted_count": 10}}
        fake_fused = {
            "route": "quiddity_prismatic",
            "node_count": 3,
            "warnings": [],
            "ir_draft": {
                "units": "meters",
                "nodes": [
                    {"id": "qsk1", "type": "sketch", "ref": {"datum": "front"}, "profile": []},
                    {"id": "qb1", "type": "extrude", "sketch": "qsk1", "operation": "boss", "end": "blind", "depth": 0.01},
                    {"id": "qf1", "type": "fillet", "radius": 0.002, "edges": [{"near": [0, 0, 0]}]},
                ],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            stp = Path(td) / "demo.STEP"
            stp.write_text("ISO-10303-21;\n", encoding="utf-8")
            with (
                mock.patch.object(pipeline, "analyze_step_with_quiddity", return_value=fake_q),
                mock.patch.object(pipeline, "fuse_brep_and_quiddity", return_value=fake_fused),
                mock.patch.object(pipeline, "audit_native_tree", return_value={"native_feature_count": 2, "imported_body_count": 0}),
                mock.patch.object(pipeline, "verify_gate_e_editability", return_value={"status": "PASS"}),
                mock.patch.object(pipeline, "verify_gate_f_reload", return_value={"status": "PASS"}),
            ):
                rep = pipeline.run_step_to_sldprt(_FakeServer(), str(stp), "", reference_sldprt=str(stp))
        self.assertEqual(calls, [3, 2])
        self.assertTrue(any("cosmetic_modifiers_skipped" in lim for lim in rep["limitations"]))
        self.assertEqual(rep["geometry"]["verdict"], "FAIL")

    def test_evaluator_accepts_crosscad_baseline_schema(self):
        baseline = {
            "source_cad": "catia",
            "volume_m3": 1e-4,
            "surface_area_m2": 0.015,
            "center_of_mass_m": [0.0, 0.0, 0.01],
            "inertia_com_kg_m2": {"Ixx": 1e-5, "Iyy": 2e-5, "Izz": 3e-5, "Ixy": 0.0, "Ixz": 0.0, "Iyz": 0.0},
            "tight_bbox_m": {"min": [-0.05, -0.02, 0.0], "max": [0.05, 0.02, 0.02]},
        }
        mass_obj = {
            "volume": 1e-4,
            "surface_area": 0.015,
            "cx": 0.0, "cy": 0.0, "cz": 0.01,
            "principal_moments": [1e-8, 2e-8, 3e-8],
            "principal_axes": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        }
        geom_obj = {
            "bbox_min_x": -0.05, "bbox_min_y": -0.02, "bbox_min_z": 0.0,
            "bbox_max_x": 0.05, "bbox_max_y": 0.02, "bbox_max_z": 0.02,
        }
        metrics = ecr.evaluate_model_metrics(baseline, mass_obj, geom_obj)
        self.assertEqual(metrics["tier"], "core_strict")
        self.assertAlmostEqual(metrics["principal_moments_max_rel_error"], 0.0, places=9)

    def test_turned_steps_does_not_hijack_prismatic_part_with_outer_bbox(self):
        fake_rec = {
            "document": {"face_count": 20},
            "plates": [{"axis": "z", "body_key": [-50.0, -30.0, 0.0, 50.0, 30.0, 10.0], "lo": 0.0, "hi": 10.0}],
            "turned_steps": [
                {"axis": "z", "diameter": 20.0, "lo": 0.0, "hi": 10.0, "origin": [0.0, 0.0, 0.0]},
            ],
        }
        with tempfile.NamedTemporaryFile(suffix=".STEP") as tf:
            with mock.patch.object(qa._quiddity, "recognise", return_value=fake_rec):
                res = qa.analyze_step_with_quiddity(tf.name)
        self.assertEqual(res["revolve_nodes"], [])
        self.assertTrue(len(res["prismatic_nodes"]) >= 2)

    def test_audit_native_tree_prefers_sketch_linear_dim_over_full_revolve_when_multifeature(self):
        from step_reverse import verifier

        class _MockSrv:
            def _call_raw(self, tool, params):
                return {"status": "COMPLETED"}

            def _analysis_items(self, raw):
                return [json.dumps({
                    "features": [
                        {
                            "type": "ProfileFeature",
                            "name": "草图1",
                            "dimensions": [
                                {"name": "D1@草图1", "value_si": 0.05},
                                {"name": "D2@草图1", "value_si": 0.012},
                            ],
                        },
                        {
                            "type": "Revolution",
                            "name": "旋转1",
                            "dimensions": [{"name": "D1@旋转1", "value_si": 6.283185}],
                        },
                        {
                            "type": "ICE",
                            "name": "切除-拉伸1",
                            "dimensions": [{"name": "D1@切除-拉伸1", "value_si": 0.012}],
                        },
                    ]
                })]

        audit = verifier.audit_native_tree(_MockSrv())
        self.assertEqual(audit["native_feature_count"], 2)
        self.assertEqual(audit["first_editable_dim"]["dim_name"], "D1@草图1")
        self.assertAlmostEqual(audit["first_editable_dim"]["value_si"], 0.05, places=6)


if __name__ == "__main__":
    unittest.main()
