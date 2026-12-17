"""v0.8.3 regression tests:
1. motor.SLDPRT flipped-face boss/cut extrude direction compensation in pycompiler.
2. validate_part_reconstruction excludes RefAxis/RefPoint/CoordSys from modeling_types_order.
3. compare_parts opt-in verification_policy='geometry_equivalent' upgrades face_segmentation_only to PASS_GEOMETRY_EQUIVALENT (while default 'strict' stays FAIL).
4. thin_ir_mapper maps extrude end='up_to_surface' when up_to_face anchor is present.
5. thin_ir_mapper resolves non-adjacent sketches via parent_sketch (and does not fail when a non-consuming feature sits between sketch and consumer).
"""
import json
import os
import sys
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
_CAD_PLANNER_DIR = os.path.join(_REPO_ROOT, "cad-planner")

for p in (_ADAPTER_DIR, _PYCOMPILER_PARENT, _CAD_PLANNER_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import compiler as pycompiler  # noqa: E402
from validation import engine as val_engine  # noqa: E402


class _FakeFlippedFacePort:
    """Fake ExecutionPort simulating motor.SLDPRT Sketch3 landing on -Z face (xdir=[-1,0,0], ydir=[0,1,0])."""

    def __init__(self, flipped_face: bool = True):
        self.flipped_face = flipped_face
        self.calls = []
        self.sv = 0

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        if tool == "verify_state":
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"activeDocument": "Part1", "features": []}}
        if tool == "analyze_model" and params.get("analysis_type") == "faces":
            faces = [
                {"i": 0, "kind": "plane", "planar": True, "normal": [0, 0, -1], "point": [0, 0, -0.01], "area": 0.002},
                {"i": 1, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0.0], "area": 0.002},
            ]
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"features": [json.dumps({"faces": faces})]}}
        self.sv += 1
        resp = {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"activeDocument": "Part1", "features": [f"Feat_{self.sv}"]},
        }
        if tool == "create_sketch":
            resp["cadState"]["activeSketch"] = f"Sketch_{self.sv}"
            if self.flipped_face and params.get("on_face"):
                resp["result_geometry"] = {
                    "frame": {"origin": [0.0, 0.0, -0.01], "xdir": [-1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
                }
            else:
                resp["result_geometry"] = {
                    "frame": {"origin": [0.0, 0.0, -0.01], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
                }
        return resp


class TestV083MotorTyreUpTo(unittest.TestCase):
    def test_1_flipped_face_boss_extrude_compensates_reverse(self):
        graph = {
            "schema_version": "0.1",
            "units": "meters",
            "auto_generated": True,
            "nodes": [
                {
                    "id": "n1",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": -0.01},
                    "frame": {"origin": [0.0, 0.0, -0.01], "xdir": [-1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
                },
                {
                    "id": "n2",
                    "type": "extrude",
                    "operation": "boss",
                    "sketch": "n1",
                    "end": "blind",
                    "depth": 0.008,
                    "reversed": True,
                },
            ],
        }
        # Face-preferred rebuild lands on -Z face -> measured normal = -Z (anti-parallel to Front +Z) -> flip reverse True -> False
        port_face = _FakeFlippedFacePort(flipped_face=True)
        res_face = pycompiler.compile_and_run(port_face, graph)
        self.assertEqual(res_face.status, "COMPLETED")
        ext_calls = [p for t, p in port_face.calls if t == "extrude_feature"]
        self.assertEqual(len(ext_calls), 1)
        self.assertFalse(ext_calls[0].get("reverse"))
        self.assertEqual(res_face.node_log[1].get("extrude_direction_compensated"), "FLIPPED_FACE_NORMAL")

        # prefer_plane=True rebuild lands on RefPlane (+Z normal) -> measured normal = +Z -> keep reverse=True
        graph_plane = dict(graph, prefer_plane=True)
        port_plane = _FakeFlippedFacePort(flipped_face=True)
        res_plane = pycompiler.compile_and_run(port_plane, graph_plane)
        self.assertEqual(res_plane.status, "COMPLETED")
        ext_calls_p = [p for t, p in port_plane.calls if t == "extrude_feature"]
        self.assertEqual(len(ext_calls_p), 1)
        self.assertTrue(ext_calls_p[0].get("reverse"))
        self.assertNotIn("extrude_direction_compensated", res_plane.node_log[1])

    def test_2_validation_boilerplate_excludes_refaxis(self):
        for t in ("RefAxis", "RefPoint", "CoordSys"):
            self.assertIn(t, val_engine._BOILERPLATE_FEATURE_TYPES)
        src_feats = [
            {"name": "Revolve1", "type": "Revolution"},
            {"name": "Cut-Extrude1", "type": "Cut"},
            {"name": "CirPattern1", "type": "CirPattern"},
        ]
        reb_feats = [
            {"name": "Revolve1", "type": "Revolution"},
            {"name": "Cut-Extrude1", "type": "Cut"},
            {"name": "Axis1", "type": "RefAxis"},
            {"name": "CirPattern1", "type": "CirPattern"},
        ]
        src_m = [f["type"] for f in src_feats if f["type"] not in val_engine._BOILERPLATE_FEATURE_TYPES]
        reb_m = [f["type"] for f in reb_feats if f["type"] not in val_engine._BOILERPLATE_FEATURE_TYPES]
        self.assertEqual(src_m, reb_m)

    def test_3_compare_parts_verification_policy_geometry_equivalent(self):
        # Simulate two parts with identical volume/area and identical support-surface area,
        # differing only in cylinder segmentation (1 face vs 2 half-cylinders).
        geo_a = {"bodies": 1, "faces": 4, "edges": 6, "vertices": 4}
        geo_b = {"bodies": 1, "faces": 5, "edges": 8, "vertices": 6}
        mass_a = {"volume": 0.001, "surface_area": 0.06, "cx": 0.0, "cy": 0.0, "cz": 0.0}
        mass_b = {"volume": 0.001, "surface_area": 0.06, "cx": 0.0, "cy": 0.0, "cz": 0.0}
        faces_a = [
            {"i": 0, "kind": "cylinder", "axis": [0, 0, 1], "origin": [0, 0, 0], "radius": 0.01, "area": 0.02, "point": [0.01, 0, 0]},
        ]
        faces_b = [
            {"i": 0, "kind": "cylinder", "axis": [0, 0, 1], "origin": [0, 0, 0], "radius": 0.01, "area": 0.01, "point": [0.01, 0, 0]},
            {"i": 1, "kind": "cylinder", "axis": [0, 0, 1], "origin": [0, 0, 0], "radius": 0.01, "area": 0.01, "point": [-0.01, 0, 0]},
        ]
        id_a = {"title": "A.SLDPRT", "path": "C:/tmp/A.SLDPRT", "sha256": "aaaaaaaaaaaa"}
        id_b = {"title": "B.SLDPRT", "path": "C:/tmp/B.SLDPRT", "sha256": "bbbbbbbbbbbb"}

        call_state = {"which": "A"}

        def fake_read_id(ref, label):
            call_state["which"] = label
            return id_a if label == "A" else id_b

        def fake_call_raw(tool, params):
            is_a = call_state["which"] == "A"
            at = params.get("analysis_type")
            if at == "geometry":
                d = geo_a if is_a else geo_b
                return {"status": "COMPLETED", "cadState": {"features": [f"{k}={v}" for k, v in d.items()]}}
            if at == "mass_properties":
                d = mass_a if is_a else mass_b
                return {"status": "COMPLETED", "cadState": {"features": [f"{k}={v}" for k, v in d.items()]}}
            if at == "faces":
                fs = faces_a if is_a else faces_b
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"faces": fs})]}}
            return {"status": "COMPLETED", "cadState": {"features": []}}

        with patch.object(server, "_compare_references", return_value=({"raw": "A"}, {"raw": "B"})), \
             patch.object(server, "_read_compare_identity", side_effect=fake_read_id), \
             patch.object(server, "_call_raw", side_effect=fake_call_raw), \
             patch.object(server, "_assert_distinct_compare_documents"):
            out_strict = server.compare_parts("A", "B", detail="faces")
            self.assertIn("verified_criteria=FAIL", out_strict)
            self.assertIn("geometry_equivalent=true(face_segmentation_only", out_strict)

            out_ge = server.compare_parts("A", "B", detail="faces", verification_policy="geometry_equivalent")
            self.assertIn("verified_criteria=PASS_GEOMETRY_EQUIVALENT", out_ge)
            self.assertIn("geometry_equivalent=true(face_segmentation_only", out_ge)

    def test_4_thin_ir_mapper_up_to_surface_with_anchor(self):
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {
                    "name": "Boss-Extrude1",
                    "type": "Extrusion",
                    "parent_sketch": "Sketch1",
                    "extrude": {
                        "operation": "boss",
                        "end": "up_to_surface",
                        "up_to_face": {"near": [0.02, 0.0, 0.01], "kind": "cylinder", "radius": 0.02},
                    },
                },
            ]
        }

        def read_sketch(name):
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {"segments": [{"kind": "arc/circle", "cx": 0, "cy": 0, "radius": 0.005}]},
            }

        graph = thin_ir_mapper.map_thin_graph(features, read_sketch)
        ext = graph["nodes"][1]
        self.assertEqual(ext["type"], "extrude")
        self.assertEqual(ext["end"], "up_to_surface")
        self.assertEqual(ext["up_to"]["face"]["near"], [0.02, 0.0, 0.01])

    def test_5_thin_ir_mapper_non_adjacent_parent_sketch(self):
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {"name": "Sketch2", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {
                    "name": "Boss-Extrude1",
                    "type": "Extrusion",
                    "parent_sketch": "Sketch1",
                    "extrude": {"operation": "boss", "end": "blind", "depth": 0.01},
                },
                {
                    "name": "Fillet1",
                    "type": "Fillet",
                    "fillet": {"radius": 0.001, "edges": [{"mid": [0.005, 0.0, 0.01], "kind": "circle"}]},
                },
                {
                    "name": "Cut-Extrude1",
                    "type": "Cut",
                    "parent_sketch": "Sketch2",
                    "extrude": {"operation": "cut", "end": "through_all", "reversed": False},
                },
            ]
        }

        def read_sketch(name):
            r = 0.01 if name == "Sketch1" else 0.003
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {"segments": [{"kind": "arc/circle", "cx": 0, "cy": 0, "radius": r}]},
            }

        graph = thin_ir_mapper.map_thin_graph(features, read_sketch)
        self.assertEqual([n["type"] for n in graph["nodes"]], ["sketch", "extrude", "fillet", "sketch", "extrude"])
        self.assertAlmostEqual(graph["nodes"][0]["profile"][0]["diameter"], 0.02)
        self.assertAlmostEqual(graph["nodes"][3]["profile"][0]["diameter"], 0.006)


if __name__ == "__main__":
    unittest.main()
