"""v0.8.4 assembly mate regression tests (A1–A5):
A1: Component default datum_plane anchor (front/top/right -> datum_plane index 0/1/2, zero live entity RPCs).
A2: Assembly-owned datum_plane (@assembly + datum_plane).
A3: Nested subassembly child path (<component_node_id>/<child_name>) resolution in compiler & ir_schema.
A4: swept_surface face anchor + line-line angle mate dir disambiguation.
A5: circle edge anchor matching by center (from EntityParams) + optional radius/dir without requiring edge.mid.
"""
import json
import math
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if p not in sys.path:
        sys.path.insert(0, p)

from pycompiler import compiler as pycompiler  # noqa: E402
from pycompiler import ir_schema  # noqa: E402


class _FakeAssemblyPort:
    def __init__(self, faces_by_comp=None, edges_by_comp=None, name_map=None):
        self.faces_by_comp = faces_by_comp or {}
        self.edges_by_comp = edges_by_comp or {}
        self.name_map = name_map or {}
        self.calls = []
        self.sv = 0
        self._comp_seq = 0

    def get_state(self):
        return self.sv

    def execute(self, tool, params, state_version):
        self.calls.append((tool, dict(params)))
        if tool == "analyze_assembly":
            at = params.get("analysis_type")
            comp = params.get("component")
            if at == "faces":
                payload = {"faces": self.faces_by_comp.get(comp, [])}
            elif at == "edges":
                payload = {"edges": self.edges_by_comp.get(comp, [])}
            else:
                payload = {}
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"activeDocument": "Asm1", "features": [json.dumps(payload)]},
            }
        self.sv += 1
        if tool == "insert_component":
            self._comp_seq += 1
            path = params.get("file_path", "")
            stem = os.path.splitext(os.path.basename(path))[0] or f"Comp{self._comp_seq}"
            cname = self.name_map.get(path, f"{stem}-{self._comp_seq}")
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"activeDocument": "Asm1", "features": [cname]},
            }
        return {
            "status": "COMPLETED",
            "stateVersion": self.sv,
            "cadState": {"activeDocument": "Asm1", "features": [f"Mate_{self.sv}"]},
        }


_ID_XF = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]


class TestV084AssemblyMates(unittest.TestCase):
    def test_a1_a2_component_and_assembly_datum_plane_mates(self):
        graph = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "C:/asm/13.SLDPRT"}, "transform": _ID_XF, "fixed": True},
                {"id": "c2", "type": "component", "source": {"path": "C:/asm/ELBOW.SLDPRT"}, "transform": _ID_XF},
                {
                    "id": "m1",
                    "type": "mate",
                    "mate_type": "coincident",
                    "sides": [
                        {"component": "c1", "anchor": {"kind": "datum_plane", "datum": "top"}},
                        {"component": "c2", "anchor": {"kind": "datum_plane", "datum": "front"}},
                    ],
                },
                {
                    "id": "m2",
                    "type": "mate",
                    "mate_type": "parallel",
                    "sides": [
                        {"component": "@assembly", "anchor": {"kind": "datum_plane", "datum": "right"}},
                        {"component": "c2", "anchor": {"kind": "datum_plane", "datum": "right"}},
                    ],
                },
            ],
        }
        port = _FakeAssemblyPort(name_map={"C:/asm/13.SLDPRT": "13-1", "C:/asm/ELBOW.SLDPRT": "ELBOW-1"})
        res = pycompiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        # Zero analyze_assembly calls needed for datum_plane mates!
        self.assertEqual([c for c in port.calls if c[0] == "analyze_assembly"], [])
        mates = [p for t, p in port.calls if t == "add_mate"]
        self.assertEqual(len(mates), 2)
        self.assertEqual((mates[0]["a_component"], mates[0]["a_kind"], mates[0]["a_index"]), ("13-1", "datum_plane", 1))
        self.assertEqual((mates[0]["b_component"], mates[0]["b_kind"], mates[0]["b_index"]), ("ELBOW-1", "datum_plane", 0))
        self.assertEqual((mates[1]["a_component"], mates[1]["a_kind"], mates[1]["a_index"]), ("@assembly", "datum_plane", 2))
        self.assertEqual((mates[1]["b_component"], mates[1]["b_kind"], mates[1]["b_index"]), ("ELBOW-1", "datum_plane", 2))

    def test_a3_nested_subassembly_child_path(self):
        graph = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "sub1", "type": "component", "source": {"path": "C:/asm/scissor assem 1.SLDASM"}, "transform": _ID_XF, "fixed": True},
                {"id": "sub2", "type": "component", "source": {"path": "C:/asm/box.SLDASM"}, "transform": _ID_XF},
                {
                    "id": "m1",
                    "type": "mate",
                    "mate_type": "concentric",
                    "sides": [
                        {
                            "component": "sub1/ELBOW-1",
                            "anchor": {"kind": "cylinder", "near": [0.005, 0.0, 0.0], "dir": [0, 0, 1], "radius": 0.005},
                        },
                        {
                            "component": "sub2/9-10",
                            "anchor": {"kind": "cylinder", "near": [0.005, 0.0, 0.0], "dir": [0, 0, 1], "radius": 0.005},
                        },
                    ],
                },
            ],
        }
        faces = {
            "scissor assem 1-1/ELBOW-1": [
                {"i": 7, "kind": "cylinder", "origin": [0, 0, 0], "axis": [0, 0, 1], "radius": 0.005, "point": [0.005, 0, 0]}
            ],
            "box-1/9-10": [
                {"i": 3, "kind": "cylinder", "origin": [0, 0, 0], "axis": [0, 0, 1], "radius": 0.005, "point": [0.005, 0, 0]}
            ],
        }
        port = _FakeAssemblyPort(
            faces_by_comp=faces,
            name_map={"C:/asm/scissor assem 1.SLDASM": "scissor assem 1-1", "C:/asm/box.SLDASM": "box-1"},
        )
        res = pycompiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        mates = [p for t, p in port.calls if t == "add_mate"]
        self.assertEqual(mates[0]["a_component"], "scissor assem 1-1/ELBOW-1")
        self.assertEqual(mates[0]["a_index"], 7)
        self.assertEqual(mates[0]["b_component"], "box-1/9-10")
        self.assertEqual(mates[0]["b_index"], 3)

    def test_a4_swept_surface_and_line_line_angle_mate(self):
        graph = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "C:/asm/a.SLDPRT"}, "transform": _ID_XF, "fixed": True},
                {"id": "c2", "type": "component", "source": {"path": "C:/asm/b.SLDPRT"}, "transform": _ID_XF},
                {
                    "id": "m_tan",
                    "type": "mate",
                    "mate_type": "tangent",
                    "sides": [
                        {"component": "c1", "anchor": {"kind": "swept_surface", "near": [0.01, 0.02, 0.03]}},
                        {"component": "c2", "anchor": {"kind": "plane", "near": [0.0, 0.0, 0.0], "dir": [0, 0, 1]}},
                    ],
                },
                {
                    "id": "m_ang",
                    "type": "mate",
                    "mate_type": "angle",
                    "value": math.pi / 4.0,
                    "sides": [
                        {"component": "c1", "anchor": {"kind": "line", "near": [0.0, 0.0, 0.0], "dir": [1, 0, 0]}},
                        {"component": "c2", "anchor": {"kind": "line", "near": [0.0, 0.0, 0.0], "dir": [0, 1, 0]}},
                    ],
                },
            ],
        }
        faces = {
            "a-1": [
                {"i": 0, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0.01, 0.02, 0.03]},
                {"i": 5, "kind": "bspline", "planar": False, "point": [0.01, 0.02, 0.03]},
            ],
            "b-2": [
                {"i": 2, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0.0, 0.0, 0.0]},
            ],
        }
        edges = {
            "a-1": [
                {"i": 10, "kind": "line", "mid": [0.0, 0.0, 0.0], "start": [-0.01, 0, 0], "end": [0.01, 0, 0]},
                {"i": 11, "kind": "line", "mid": [0.0, 0.0, 0.0], "start": [0, -0.01, 0], "end": [0, 0.01, 0]},
            ],
            "b-2": [
                {"i": 4, "kind": "line", "mid": [0.0, 0.0, 0.0], "start": [0, -0.01, 0], "end": [0, 0.01, 0]},
            ],
        }
        port = _FakeAssemblyPort(faces_by_comp=faces, edges_by_comp=edges)
        res = pycompiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        mates = [p for t, p in port.calls if t == "add_mate"]
        # swept_surface prefers non-planar/non-cylinder face #5 over co-located plane #0
        self.assertEqual((mates[0]["a_kind"], mates[0]["a_index"]), ("face", 5))
        # line dir disambiguates edge #10 ([1,0,0]) from edge #11 ([0,1,0]) at identical midpoint
        self.assertEqual((mates[1]["a_kind"], mates[1]["a_index"]), ("edge", 10))
        self.assertEqual((mates[1]["b_kind"], mates[1]["b_index"]), ("edge", 4))

    def test_a5_circle_edge_anchor_matches_by_center_and_radius(self):
        graph = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "C:/asm/13.SLDPRT"}, "transform": _ID_XF, "fixed": True},
                {"id": "c2", "type": "component", "source": {"path": "C:/asm/pin.SLDPRT"}, "transform": _ID_XF},
                {
                    "id": "m1",
                    "type": "mate",
                    "mate_type": "coincident",
                    "sides": [
                        {
                            "component": "c1",
                            # Center [0, 0, 0.13] from EntityParams (NOT rim mid [-0.00785, 0, 0.13])!
                            "anchor": {"kind": "circle", "near": [0.0, 0.0, 0.13], "radius": 0.00785, "dir": [0, 0, 1]},
                        },
                        {
                            "component": "c2",
                            "anchor": {"kind": "circle", "near": [-0.00785, 0.0, 0.0]},
                        },
                    ],
                },
            ],
        }
        edges = {
            "13-1": [
                {"i": 1, "kind": "circle", "mid": [-0.005, 0.0, 0.13], "center": [0.0, 0.0, 0.13], "radius": 0.005, "axis": [0, 0, 1]},
                {"i": 8, "kind": "circle", "mid": [-0.00785, 0.0, 0.13], "center": [0.0, 0.0, 0.13], "radius": 0.00785, "axis": [0, 0, 1]},
            ],
            "pin-2": [
                {"i": 2, "kind": "circle", "mid": [-0.00785, 0.0, 0.0], "center": [0.0, 0.0, 0.0], "radius": 0.00785, "axis": [0, 0, 1]},
            ],
        }
        port = _FakeAssemblyPort(edges_by_comp=edges)
        res = pycompiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        mates = [p for t, p in port.calls if t == "add_mate"]
        self.assertEqual((mates[0]["a_kind"], mates[0]["a_index"]), ("edge", 8))
        self.assertEqual((mates[0]["b_kind"], mates[0]["b_index"]), ("edge", 2))

    def test_validation_rejects_bad_assembly_and_datum_anchors(self):
        bad_asm = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "C:/asm/a.SLDPRT"}},
                {
                    "id": "m1",
                    "type": "mate",
                    "mate_type": "coincident",
                    "sides": [
                        {"component": "@assembly", "anchor": {"kind": "plane", "near": [0, 0, 0]}},
                        {"component": "c1", "anchor": {"kind": "datum_plane", "datum": "bad_datum"}},
                    ],
                },
            ],
        }
        errs = ir_schema.validate(bad_asm)
        self.assertTrue(any("@assembly" in e for e in errs), errs)
        self.assertTrue(any("datum_plane" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
