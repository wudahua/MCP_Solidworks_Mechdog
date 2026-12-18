"""v0.9.0 regression tests:
1. width mate (4 sides) validation, lowering (a/b/c/d), and rejection of 2-side width mate.
2. mate anchor explicit face_index / edge_index direct escape hatch (zero analyze_assembly RPCs).
3. Compiler shares analyze_assembly(faces) cache across repeated component instances with the same source path.
"""
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for p in (_TESTS_DIR, _ADAPTER_DIR, _PYCOMPILER_PARENT):
    if p not in sys.path:
        sys.path.insert(0, p)

from test_v084_assembly_mates import _FakeAssemblyPort, _ID_XF  # noqa: E402
from pycompiler import compiler as pycompiler  # noqa: E402
from pycompiler import ir_schema  # noqa: E402


class TestV090WidthAndAsmPerf(unittest.TestCase):
    def test_1_width_mate_4_sides_with_direct_face_index(self):
        graph = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "C:/asm/ujc.SLDPRT"}, "transform": _ID_XF, "fixed": True},
                {"id": "c2", "type": "component", "source": {"path": "C:/asm/bracket.SLDPRT"}, "transform": _ID_XF},
                {
                    "id": "m_w",
                    "type": "mate",
                    "mate_type": "width",
                    "alignment": "closest",
                    "sides": [
                        {"component": "c1", "anchor": {"kind": "plane", "face_index": 2}},
                        {"component": "c1", "anchor": {"kind": "plane", "face_index": 5}},
                        {"component": "c2", "anchor": {"kind": "plane", "face_index": 1}},
                        {"component": "c2", "anchor": {"kind": "plane", "face_index": 4}},
                    ],
                },
            ],
        }
        port = _FakeAssemblyPort()
        res = pycompiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        # Zero analyze_assembly calls because all 4 sides use face_index!
        self.assertEqual([c for c in port.calls if c[0] == "analyze_assembly"], [])
        mates = [p for t, p in port.calls if t == "add_mate"]
        self.assertEqual(len(mates), 1)
        m = mates[0]
        self.assertEqual(m["mate_type"], "width")
        self.assertEqual((m["a_index"], m["b_index"], m["c_index"], m["d_index"]), (2, 5, 1, 4))
        self.assertEqual((m["a_kind"], m["b_kind"], m["c_kind"], m["d_kind"]), ("face", "face", "face", "face"))

    def test_2_width_mate_rejects_wrong_side_count(self):
        bad = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "c1", "type": "component", "source": {"path": "C:/asm/a.SLDPRT"}, "transform": _ID_XF},
                {"id": "c2", "type": "component", "source": {"path": "C:/asm/b.SLDPRT"}, "transform": _ID_XF},
                {
                    "id": "m_bad",
                    "type": "mate",
                    "mate_type": "width",
                    "sides": [
                        {"component": "c1", "anchor": {"kind": "plane", "face_index": 0}},
                        {"component": "c2", "anchor": {"kind": "plane", "face_index": 0}},
                    ],
                },
            ],
        }
        errs = ir_schema.validate(bad)
        self.assertTrue(any("4 entries" in e for e in errs), errs)

    def test_3_compiler_shares_faces_cache_across_same_part_path_instances(self):
        graph = {
            "schema_version": "0.1",
            "units": "meters",
            "nodes": [
                {"id": "p1", "type": "component", "source": {"path": "C:/asm/pin.SLDPRT"}, "transform": _ID_XF, "fixed": True},
                {"id": "p2", "type": "component", "source": {"path": "C:/asm/pin.SLDPRT"}, "transform": _ID_XF},
                {
                    "id": "m1",
                    "type": "mate",
                    "mate_type": "coincident",
                    "sides": [
                        {"component": "p1", "anchor": {"kind": "plane", "near": [0, 0, 0], "dir": [0, 0, 1]}},
                        {"component": "p2", "anchor": {"kind": "plane", "near": [0, 0, 0], "dir": [0, 0, 1]}},
                    ],
                },
            ],
        }
        faces = {
            "pin-1": [{"i": 3, "kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0]}],
            "pin-2": [],  # Should NOT even be queried because pin-1 shares the same source path!
        }
        port = _FakeAssemblyPort(faces_by_comp=faces, name_map={"C:/asm/pin.SLDPRT": "pin-1"})
        res = pycompiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.error)
        asm_reads = [c for c in port.calls if c[0] == "analyze_assembly"]
        self.assertEqual(len(asm_reads), 1, f"Expected 1 shared analyze_assembly(faces) read, got {len(asm_reads)}")


if __name__ == "__main__":
    unittest.main()
