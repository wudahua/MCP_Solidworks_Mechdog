"""v0.8.5 regression tests:
1. P0-1: Legacy/hand-authored IR without auto_generated=True preserves explicit `reversed` verbatim on flipped-normal faces.
2. P0-2: thin_ir_mapper emits auto_generated=True, supports mirror plane_face, circular_pattern, and shared/reused parent_sketch.
3. P0-3: compare_parts geometry_equiv_tol_pct controls geometry_equivalent verdict threshold (default 0.5% stays strict).
4. Schema contract doc-drift check passes (add_mate datum_plane/@assembly/0=front).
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

for p in (_TESTS_DIR, _ADAPTER_DIR, _PYCOMPILER_PARENT):
    if p not in sys.path:
        sys.path.insert(0, p)

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
import test_schema_contract  # noqa: E402
from test_v083_motor_tyre_up_to import _FakeFlippedFacePort  # noqa: E402
from pycompiler import compiler as pycompiler  # noqa: E402
from pycompiler import ir_schema  # noqa: E402


class TestV085Hotfixes(unittest.TestCase):
    def test_1_legacy_ir_preserves_reversed_verbatim_on_flipped_face(self):
        legacy_graph = {
            "schema_version": "0.1",
            "units": "meters",
            # No auto_generated flag -> legacy/hand-authored IR (e.g. Wheel.main_ir_v0512 n8)
            "nodes": [
                {
                    "id": "n7",
                    "type": "sketch",
                    "ref": {"datum": "front", "offset": -0.01},
                    "frame": {"origin": [0.0, 0.0, -0.01], "xdir": [-1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                    "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.01}],
                },
                {
                    "id": "n8",
                    "type": "extrude",
                    "operation": "cut",
                    "sketch": "n7",
                    "end": "blind",
                    "depth": 0.005,
                    "reversed": True,
                },
            ],
        }
        port = _FakeFlippedFacePort(flipped_face=True)
        res = pycompiler.compile_and_run(port, legacy_graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        ext_calls = [p for t, p in port.calls if t == "extrude_feature"]
        self.assertEqual(len(ext_calls), 1)
        # Must stay True (NOT silently flipped to False!)
        self.assertTrue(ext_calls[0].get("reverse"))
        self.assertNotIn("extrude_direction_compensated", res.node_log[1])

    def test_2_thin_ir_mapper_mirror_face_cirpattern_shared_sketch(self):
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"segments": 1}},
                {
                    "name": "Boss-Extrude1",
                    "type": "Extrusion",
                    "parent_sketch": "Sketch1",
                    "extrude": {"operation": "boss", "end": "blind", "depth": 0.01},
                },
                {
                    # Shared sketch already consumed by Boss-Extrude1 (e.g. Wheel Cut-Extrude2)
                    "name": "Cut-Extrude2",
                    "type": "Cut",
                    "parent_sketch": "Sketch1",
                    "extrude": {"operation": "cut", "end": "through_all", "reversed": False},
                },
                {
                    "name": "Mirror1",
                    "type": "MirrorPattern",
                    "mirror": {
                        "plane_is_face": True,
                        "plane_face": {"near": [0.0, 0.0, 0.01], "normal": [0.0, 0.0, 1.0]},
                        "features": ["Cut-Extrude2"],
                    },
                },
                {
                    "name": "CirPattern1",
                    "type": "CirPattern",
                    "circular_pattern": {
                        "count": 6,
                        "angle_deg": 360.0,
                        "equal_spacing": True,
                        "geometry_pattern": True,
                        "axis_datums": ["top", "right"],
                        "features": ["Boss-Extrude1"],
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
        self.assertTrue(graph.get("auto_generated"))
        self.assertEqual(ir_schema.validate(graph), [])
        types = [n["type"] for n in graph["nodes"]]
        self.assertEqual(types, ["sketch", "extrude", "sketch", "extrude", "mirror", "circular_pattern"])
        self.assertEqual(graph["nodes"][4]["plane"]["face"]["near"], [0.0, 0.0, 0.01])
        self.assertEqual(graph["nodes"][5]["count"], 6)
        self.assertEqual(graph["nodes"][5]["axis"]["datums"], ["top", "right"])

    def test_3_compare_parts_custom_geometry_equiv_tol_pct(self):
        geo_a = {"bodies": 1, "faces": 4, "edges": 6, "vertices": 4}
        geo_b = {"bodies": 1, "faces": 5, "edges": 8, "vertices": 6}
        mass_a = {"volume": 0.001, "surface_area": 0.06, "cx": 0.0, "cy": 0.0, "cz": 0.0}
        mass_b = {"volume": 0.001005, "surface_area": 0.0604, "cx": 0.0, "cy": 0.0, "cz": 0.0}
        # Support-surface area diff = 0.001 / (0.04 + 0.039) * 100 ≈ 1.26% (> 0.5%, <= 1.5%)
        faces_a = [{"i": 0, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.04}]
        faces_b = [
            {"i": 0, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.02},
            {"i": 1, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.019},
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
            out_def = server.compare_parts("A", "B", detail="faces", verification_policy="geometry_equivalent")
            self.assertIn("verified_criteria=FAIL", out_def)
            out_tol = server.compare_parts("A", "B", detail="faces", verification_policy="geometry_equivalent", geometry_equiv_tol_pct=1.5)
            self.assertIn("verified_criteria=PASS_GEOMETRY_EQUIVALENT", out_tol)
            self.assertIn("tol=1.5%", out_tol)

    def test_4_schema_doc_drift_clean(self):
        self.assertEqual(test_schema_contract.find_doc_drift(), [])


if __name__ == "__main__":
    unittest.main()
