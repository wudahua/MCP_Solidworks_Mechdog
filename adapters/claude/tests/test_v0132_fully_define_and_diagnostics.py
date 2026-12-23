"""Offline unit tests for v0.13.2: fully_define status propagation, compare_parts flip/inertia diagnostics, forward offset warning suppression."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", ".."))
_PYCOMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _PYCOMPILER_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from pycompiler import compiler as pycompiler  # noqa: E402
import server  # noqa: E402


class _FakeSketchPort:
    def __init__(self, fully_define_status="under_defined"):
        self.sv = 0
        self.fd_status = fully_define_status
        self.calls = []

    def get_state(self):
        return {"stateVersion": self.sv, "activeDocument": "Part1"}

    def execute(self, tool, params, state_version):
        self.calls.append((tool, params))
        self.sv += 1
        feats = []
        rgeom = None
        if tool == "create_sketch":
            feats = ["Sketch1"]
            rgeom = {"frame": {"origin": [0.0, 0.0, 0.01], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}}
        elif tool == "add_reference_geometry":
            feats = ["Plane1"]
        elif tool == "add_sketch_constraint" and params.get("constraint_type") == "fully_define":
            is_fd = self.fd_status == "fully_defined"
            feats = [
                "mode=fully_define",
                "fully_define_status=0",
                f"sketch_status={self.fd_status}",
                f"is_fully_defined={str(is_fd).lower()}",
                "constraint_count=8",
            ]
            if not is_fd:
                feats.append(f"WARNING=SKETCH_NOT_FULLY_DEFINED(status={self.fd_status})")
        resp = {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"activeDocument": "Part1", "features": feats},
        }
        if rgeom is not None:
            resp["result_geometry"] = rgeom
        return resp


class V0132DiagnosticsTests(unittest.TestCase):
    def test_compiler_propagates_fully_define_warning_and_status(self):
        g = {
            "schema_version": "0.8.0",
            "units": "meters",
            "fully_define_sketches": True,
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.06}],
                },
                {
                    "id": "n2",
                    "type": "extrude",
                    "sketch": "n1",
                    "operation": "boss",
                    "depth": 0.01,
                },
            ],
        }
        res_u = pycompiler.compile_and_run(_FakeSketchPort("under_defined"), g)
        self.assertEqual(res_u.status, "COMPLETED", res_u.error)
        self.assertEqual(res_u.node_log[0]["sketch_status"], "under_defined")
        self.assertIs(res_u.node_log[0]["is_fully_defined"], False)
        self.assertTrue(any("SKETCH_NOT_FULLY_DEFINED" in w for w in res_u.warnings), res_u.warnings)

        res_ok = pycompiler.compile_and_run(_FakeSketchPort("fully_defined"), g)
        self.assertEqual(res_ok.status, "COMPLETED", res_ok.error)
        self.assertEqual(res_ok.node_log[0]["sketch_status"], "fully_defined")
        self.assertIs(res_ok.node_log[0]["is_fully_defined"], True)
        self.assertFalse(any("SKETCH_NOT_FULLY_DEFINED" in w for w in res_ok.warnings))

    def test_forward_offset_sketch_suppresses_reverse_frame_warning(self):
        g_fwd = {
            "schema_version": "0.8.0",
            "units": "meters",
            "source_mode": "forward",
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": 0.01, "prefer_plane": True},
                    "profile": [{"kind": "rectangle", "width": 0.05, "height": 0.05}],
                },
                {
                    "id": "n2",
                    "type": "extrude",
                    "sketch": "n1",
                    "operation": "boss",
                    "depth": 0.01,
                },
            ],
        }
        res_fwd = pycompiler.compile_and_run(_FakeSketchPort("fully_defined"), g_fwd)
        self.assertEqual(res_fwd.status, "COMPLETED", res_fwd.error)
        self.assertEqual(res_fwd.warnings, [])
        self.assertIn("frame_info", res_fwd.node_log[0])

    def test_compare_parts_reports_surface_orientation_flips_and_inertia_breakdown(self):
        geo_items = ["bodies=1", "faces=2", "edges=2", "vertices=0"]
        mass_a_items = [
            "volume=1.0", "surface_area=6.0", "cx=0.0", "cy=0.0", "cz=0.0",
            "Ixx=1.0", "Iyy=1.0", "Izz=1.0", "Ixy=-0.136809", "Ixz=0.0", "Iyz=0.0",
        ]
        mass_b_items = [
            "volume=1.0", "surface_area=6.0", "cx=0.0", "cy=0.0", "cz=0.0",
            "Ixx=1.0", "Iyy=1.0", "Izz=1.0", "Ixy=-0.136680", "Ixz=0.000025", "Iyz=0.000029",
        ]
        faces_a = json.dumps({"faces": [
            {"i": 0, "planar": True, "kind": "plane", "normal": [0.0, 0.0, 1.0], "point": [0.0, 0.0, 0.0], "area": 1.0},
            {"i": 1, "planar": False, "kind": "cylinder", "axis": [0.0, 0.0, 1.0], "origin": [0.0, 0.0, 0.0], "radius": 0.1, "area": 2.0},
        ]})
        faces_b = json.dumps({"faces": [
            {"i": 0, "planar": True, "kind": "plane", "normal": [0.0, 0.0, -1.0], "point": [0.0, 0.0, 0.0], "area": 1.0},
            {"i": 1, "planar": False, "kind": "cylinder", "axis": [0.0, 0.0, -1.0], "origin": [0.0, 0.0, 0.0], "radius": 0.1, "area": 2.0},
        ]})
        side_state = {"cur": "A"}

        def fake_identity(ref, role):
            side_state["cur"] = role
            return {
                "title": f"{role}.SLDPRT",
                "title_key": f"{role.lower()}.sldprt",
                "path": f"C:/tmp/{role}.SLDPRT",
                "path_key": f"c:/tmp/{role.lower()}.sldprt",
                "sha256": None,
                "configuration": "Default",
            }

        def fake_call_raw(tool, params):
            cur = side_state["cur"]
            if tool == "analyze_model":
                at = params.get("analysis_type")
                if at == "geometry":
                    feats = geo_items
                elif at == "mass_properties":
                    feats = mass_a_items if cur == "A" else mass_b_items
                elif at == "faces":
                    feats = [faces_a if cur == "A" else faces_b]
                elif at == "bodies":
                    feats = [json.dumps({"bodies": [{"volume": 1.0}]})]
                else:
                    feats = []
                return {"status": "COMPLETED", "cadState": {"features": feats}}
            return {"status": "COMPLETED", "cadState": {"features": []}}

        with patch.object(server, "_read_compare_identity", side_effect=fake_identity), \
             patch.object(server, "_call_raw", side_effect=fake_call_raw):
            out = server.compare_parts("A.SLDPRT", "B.SLDPRT", detail="faces", verification_policy="strict_extended")

        self.assertIn("surface_orientation_flip_count=2(plane=1,cylinder=1,torus=0,cone=0)", out)
        self.assertIn("dIxy=1.290e-04(1.29x)", out)
        self.assertIn("dIxz=2.500e-05(0.25x)", out)
        self.assertIn("dIyz=2.900e-05(0.29x)", out)


if __name__ == "__main__":
    unittest.main()
