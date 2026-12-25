"""Offline unit tests for Commit 5: face resolver normal/finite-bbox/cone scoring & Task 03 diagnostics."""
from __future__ import annotations

import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import compiler, ir_schema, resolver  # noqa: E402


class _FacesMockPort:
    def __init__(self, faces):
        self._faces = faces
        self.sv = 1

    def get_state(self):
        return self.sv

    def execute(self, tool, params, sv):
        if tool == "analyze_model" and params.get("analysis_type") == "faces":
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"features": [json.dumps({"faces": self._faces})]},
            }
        self.sv += 1
        return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"features": ["Feat1"]}}


class TestFaceResolverAndReadback(unittest.TestCase):
    def test_finite_bbox_and_normal_selects_correct_chassis_up_to_face(self):
        # Two coplanar patches at Y=-0.5 and Y=+0.5 on the same angled plane (mimics chassis n37 vs n43)
        n = [-0.28105275, 0.0, 0.95969232]
        faces = [
            {
                "i": 10, "planar": True, "kind": "plane", "normal": n,
                "point": [-1.775, 0.5, 0.41125],
                "bbox": [-1.9, 0.1, 0.35, -1.7, 0.9, 0.45],
                "area": 0.2,
            },
            {
                "i": 11, "planar": True, "kind": "plane", "normal": n,
                "point": [-1.775, -0.5, 0.41125],
                "bbox": [-1.9, -0.9, 0.35, -1.7, -0.1, 0.45],
                "area": 0.2,
            },
            {
                "i": 12, "planar": True, "kind": "plane", "normal": [-c for c in n],
                "point": [-1.775, -0.5, 0.41125],
                "bbox": [-1.9, -0.9, 0.35, -1.7, -0.1, 0.45],
                "area": 0.5,
            },
        ]
        port = _FacesMockPort(faces)
        idx_neg, ev_neg = resolver.resolve_face_by_anchor(
            port, 1, {"near": [-1.81125, -0.5, 0.4006344], "kind": "plane", "dir": n}
        )
        self.assertEqual(idx_neg, 11)
        self.assertTrue(ev_neg["normal_matched"])
        self.assertEqual(ev_neg["bbox_distance"], 0.0)

        idx_pos, ev_pos = resolver.resolve_face_by_anchor(
            port, 1, {"near": [-1.81125, 0.5, 0.4006344], "kind": "plane", "dir": n}
        )
        self.assertEqual(idx_pos, 10)
        self.assertEqual(ev_pos["bbox_distance"], 0.0)

    def test_resolve_face_on_plane_prefers_matching_normal(self):
        faces = [
            {
                "i": 0, "planar": True, "normal": [0.0, -1.0, 0.0],
                "point": [0.0, 1.6675, 0.0], "area": 1.0,
                "bbox": [-2, 1.6675, -1, 2, 1.6675, 1],
            },
            {
                "i": 1, "planar": True, "normal": [0.0, 1.0, 0.0],
                "point": [0.0, 1.6675, 0.0], "area": 0.2,
                "bbox": [-2, 1.6675, -1, 2, 1.6675, 1],
            },
        ]
        port = _FacesMockPort(faces)
        idx = resolver.resolve_face_on_plane(
            port, 1, "top", 1.6675, preferred_normal=[0.0, 1.0, 0.0]
        )
        self.assertEqual(idx, 1)

    def test_cone_face_anchor_matching(self):
        import math
        ha = math.radians(30.0)
        faces = [
            {
                "i": 7, "planar": False, "kind": "cone",
                "origin": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0],
                "radius": 0.01, "half_angle": ha,
                "point": [0.01 + 0.02 * math.tan(ha), 0.0, 0.02],
                "bbox": [-0.03, -0.03, 0.0, 0.03, 0.03, 0.04],
            }
        ]
        port = _FacesMockPort(faces)
        pt = [0.01 + 0.02 * math.tan(ha), 0.0, 0.02]
        idx, ev = resolver.resolve_face_by_anchor(port, 1, {"near": pt, "kind": "cone"})
        self.assertEqual(idx, 7)
        self.assertEqual(ev["kind"], "cone")

    def test_depth2_conflicts_with_through_all_both(self):
        g = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "s1", "type": "sketch", "ref": {"datum": "top"},
                 "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}]},
                {"id": "e1", "type": "extrude", "operation": "cut", "sketch": "s1",
                 "end": "through_all_both", "depth2": 0.05},
            ],
        }
        errs = ir_schema.validate(g)
        self.assertTrue(any("depth2" in e and "through_all_both" in e for e in errs), errs)

    def test_single_sided_multi_contour_through_all_warning(self):
        g = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1", "type": "sketch", "ref": {"datum": "top"},
                    "profile": [
                        {"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.1},
                        {"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.02, "height": 0.02},
                    ],
                },
                {"id": "e1", "type": "extrude", "operation": "cut", "sketch": "s1", "end": "through_all"},
            ],
        }
        port = _FacesMockPort([])
        res = compiler.compile_and_run(port, g)
        self.assertEqual(res.status, "COMPLETED")
        self.assertTrue(any("SINGLE_SIDED_THROUGH_ALL_MULTI_CONTOUR_ADVISORY" in w for w in res.warnings), res.warnings)


if __name__ == "__main__":
    unittest.main()
