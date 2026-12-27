"""Unit tests for v0.12.0 STEP reverse framework (FeatureWorks adapter + brep_25d pockets/multibody/face_accounting)."""

import os
import sys
import unittest
from unittest.mock import patch

_ADAPTER_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
_PLANNER_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "cad-planner"))
for _p in (_ADAPTER_DIR, _PLANNER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import brep_25d
import server
from step_reverse import build_step_reverse_report, classify_reverse_status, BENCHMARK_PARTS


def _rect_loop_z(x0, x1, y0, y1, z, is_outer=True):
    return {
        "is_outer": is_outer,
        "edge_count": 4,
        "edges": [
            {"i": 0, "kind": "line", "start": [x0, y0, z], "end": [x1, y0, z]},
            {"i": 1, "kind": "line", "start": [x1, y0, z], "end": [x1, y1, z]},
            {"i": 2, "kind": "line", "start": [x1, y1, z], "end": [x0, y1, z]},
            {"i": 3, "kind": "line", "start": [x0, y1, z], "end": [x0, y0, z]},
        ],
    }


class TestV0120StepReverseAndPockets(unittest.TestCase):
    def test_non_circular_through_pocket(self):
        faces = [
            {
                "i": 0, "body_index": 0, "planar": True, "kind": "plane", "area": 0.0052,
                "normal": [0.0, 0.0, -1.0], "point": [0.04, 0.02, 0.0],
                "loops": [_rect_loop_z(-0.05, 0.05, -0.03, 0.03, 0.0, True), _rect_loop_z(-0.02, 0.02, -0.01, 0.01, 0.0, False)],
            },
            {
                "i": 1, "body_index": 0, "planar": True, "kind": "plane", "area": 0.0052,
                "normal": [0.0, 0.0, 1.0], "point": [0.04, 0.02, 0.012],
                "loops": [_rect_loop_z(-0.05, 0.05, -0.03, 0.03, 0.012, True), _rect_loop_z(-0.02, 0.02, -0.01, 0.01, 0.012, False)],
            },
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="through_pocket")
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["slab_count"], 1)
        self.assertEqual(len(res["pockets"]), 1)
        self.assertTrue(res["pockets"][0]["through"])
        self.assertEqual(res["validation_errors"], [])
        self.assertEqual(res["face_accounting"]["explained_ratio"], 1.0)

    def test_non_circular_blind_pocket_and_slab_coalescing(self):
        # 100x60x16mm plate (z=0..0.016) with 50x30x8mm blind pocket (z=0.008..0.016)
        faces = [
            {
                "i": 0, "body_index": 0, "planar": True, "kind": "plane", "area": 0.006,
                "normal": [0.0, 0.0, -1.0], "point": [0.0, 0.0, 0.0],
                "loops": [_rect_loop_z(-0.05, 0.05, -0.03, 0.03, 0.0, True)],
            },
            {
                "i": 1, "body_index": 0, "planar": True, "kind": "plane", "area": 0.0015,
                "normal": [0.0, 0.0, 1.0], "point": [0.0, 0.0, 0.008],
                "loops": [_rect_loop_z(-0.025, 0.025, -0.015, 0.015, 0.008, True)],
            },
            {
                "i": 2, "body_index": 0, "planar": True, "kind": "plane", "area": 0.0045,
                "normal": [0.0, 0.0, 1.0], "point": [0.04, 0.02, 0.016],
                "loops": [_rect_loop_z(-0.05, 0.05, -0.03, 0.03, 0.016, True), _rect_loop_z(-0.025, 0.025, -0.015, 0.015, 0.016, False)],
            },
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="blind_pocket")
        self.assertEqual(res["status"], "OK")
        # Adjacent identical outer slabs [0, 0.008] and [0.008, 0.016] coalesce into 1 boss slab!
        self.assertEqual(res["slab_count"], 1)
        self.assertEqual(len(res["pockets"]), 1)
        self.assertFalse(res["pockets"][0]["through"])
        self.assertEqual(res["pockets"][0]["span"], [0.008, 0.016])
        self.assertEqual(res["validation_errors"], [])

    def test_multibody_decomposition_and_transition_accounting(self):
        faces = [
            # Body 0: simple block + 1 torus fillet transition face
            {"i": 0, "body_index": 0, "planar": True, "kind": "plane", "area": 0.004,
             "normal": [0.0, 0.0, -1.0], "point": [0.0, 0.0, 0.0], "loops": [_rect_loop_z(0, 0.05, 0, 0.08, 0.0, True)]},
            {"i": 1, "body_index": 0, "planar": True, "kind": "plane", "area": 0.004,
             "normal": [0.0, 0.0, 1.0], "point": [0.0, 0.0, 0.01], "loops": [_rect_loop_z(0, 0.05, 0, 0.08, 0.01, True)]},
            {"i": 2, "body_index": 0, "planar": False, "kind": "torus", "area": 0.0001, "radius": 0.002, "point": [0.0, 0.0, 0.01], "loops": []},
            # Body 1: separate block
            {"i": 3, "body_index": 1, "planar": True, "kind": "plane", "area": 0.002,
             "normal": [0.0, 0.0, -1.0], "point": [0.1, 0.0, 0.0], "loops": [_rect_loop_z(0.1, 0.14, 0, 0.05, 0.0, True)]},
            {"i": 4, "body_index": 1, "planar": True, "kind": "plane", "area": 0.002,
             "normal": [0.0, 0.0, 1.0], "point": [0.1, 0.0, 0.02], "loops": [_rect_loop_z(0.1, 0.14, 0, 0.05, 0.02, True)]},
        ]
        res = brep_25d.decompose_25d({"faces": faces}, name="multi_demo")
        self.assertTrue(res["multibody"])
        self.assertEqual(res["body_count"], 2)
        self.assertEqual(res["status"], "OK")
        self.assertEqual(len(res["bodies"][0]["detected_transitions"]["fillets"]), 1)
        self.assertEqual(res["bodies"][0]["face_accounting"]["transition_count"], 1)
        self.assertEqual(res["bodies"][1]["slab_count"], 1)

    def test_step_reverse_report_status_gate_rules(self):
        self.assertEqual(
            classify_reverse_status(geometry_verdict="PASS_STRICT_EXTENDED", native_feature_count=4, editability_status="PASS", reload_status="PASS"),
            "PASS",
        )
        self.assertEqual(
            classify_reverse_status(geometry_verdict="PASS_STRICT_EXTENDED", native_feature_count=4, imported_body_count=1, editability_status="PASS", reload_status="PASS"),
            "PARTIAL",
        )
        self.assertEqual(
            classify_reverse_status(geometry_verdict="PASS_STRICT_EXTENDED", native_feature_count=4, error_feature_count=1, editability_status="PASS", reload_status="PASS"),
            "FAIL",
        )
        rep = build_step_reverse_report(
            source_step="a.step", source_sha256="abc", engine="brep_25d",
            sw_version="32.4.0", mcp_version="0.12.0",
            geometry={"verdict": "PASS_STRICT_EXTENDED"},
            native_tree={"native_feature_count": 3, "imported_body_count": 0, "error_feature_count": 0},
            editability={"status": "PASS", "tested_dimensions": 1, "passed": 1},
            reload={"status": "PASS"},
        )
        self.assertEqual(rep["schema"], "mechdog.step-reverse-report/1")
        self.assertEqual(rep["status"], "PASS")
        self.assertGreaterEqual(len(BENCHMARK_PARTS), 4)

    def test_recognize_features_server_forwarding(self):
        fake_resp = {
            "status": "COMPLETED",
            "stateVersion": 2,
            "cadState": {"activeDocument": "Part1", "features": ['{"status_hint":"COMPLETE"}']},
        }
        with patch.object(server, "_call_raw", return_value=fake_resp) as mock_call:
            out = server.recognize_features(feature_families="extrude,hole", add_constraints=True, allow_fail_creation=False)
        self.assertTrue(out.startswith("COMPLETED | "))
        mock_call.assert_called_once_with(
            "recognize_features",
            {
                "feature_families": ["extrude", "hole"],
                "add_constraints": True,
                "allow_wizard_holes": True,
                "allow_fail_creation": False,
            },
        )


if __name__ == "__main__":
    unittest.main()
