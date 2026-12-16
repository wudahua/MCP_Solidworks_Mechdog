"""v0.8.0 Phase 8 offline regression tests: general multi-feature auto-IR, sketch.frame, mirror/sheet_metal/chamfer/shell."""
import os
import sys
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if os.path.join(REPO_ROOT, "adapters", "claude") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "adapters", "claude"))

import server  # noqa: E402
import thin_ir_mapper  # noqa: E402


def _sk_detail(segments, ref="Top Plane", offset=None, origin=None):
    plane = {
        "frame": {
            "origin": origin or [0.0, offset or 0.0, 0.0],
            "xdir": [1.0, 0.0, 0.0],
            "ydir": [0.0, 0.0, -1.0],
        }
    }
    if ref is not None:
        plane["ref"] = ref
    if offset is not None:
        plane["offset"] = offset
    if origin is not None and ref is None:
        plane["origin"] = origin
    return {"name": "Sketch", "plane": plane, "sketch": {"segments": segments}}


class TestV080AutoIr(unittest.TestCase):
    def test_ordinary_extrude_cut_mirror_auto_ir_with_frames(self):
        """Ordinary multi-feature solid part (boss + offset cut + mirror) auto-maps to valid IR with sketch.frame."""
        rect_segs = [
            {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.05, "y2": 0.0},
            {"kind": "line", "x1": 0.05, "y1": 0.0, "x2": 0.05, "y2": 0.04},
            {"kind": "line", "x1": 0.05, "y1": 0.04, "x2": 0.0, "y2": 0.04},
            {"kind": "line", "x1": 0.0, "y1": 0.04, "x2": 0.0, "y2": 0.0},
        ]
        hole_segs = [{"kind": "arc/circle", "cx": 0.025, "cy": 0.02, "radius": 0.005}]
        features = {
            "features": [
                {"name": "草图1", "type": "ProfileFeature", "sketch": {"counts": {"line": 4}}},
                {"name": "凸台-拉伸1", "type": "Extrusion", "extrude": {"operation": "boss", "end": "blind", "depth": 0.02}},
                {"name": "草图2", "type": "ProfileFeature", "sketch": {"counts": {"circle": 1}}},
                {"name": "切除-拉伸1", "type": "Cut", "extrude": {"operation": "cut", "end": "through_all"}},
                {"name": "镜像1", "type": "MirrorPattern", "mirror": {"plane": "右视基准面", "features": ["凸台-拉伸1", "切除-拉伸1"]}},
            ]
        }
        sketches = {
            "草图1": _sk_detail(rect_segs, ref="上视基准面"),
            "草图2": _sk_detail(hole_segs, ref="Top Plane", offset=0.02),
        }
        ir = thin_ir_mapper.build_auto_ir(features, lambda n: sketches[n], server._ir_validation_errors)
        self.assertIsNotNone(ir)
        self.assertEqual(ir["verification"]["status"], "unverified")
        nodes = ir["graph"]["nodes"]
        self.assertEqual([n["type"] for n in nodes], ["sketch", "extrude", "sketch", "extrude", "mirror"])
        self.assertEqual(nodes[0]["ref"], {"datum": "top"})
        self.assertEqual(nodes[2]["ref"], {"datum": "top", "offset": 0.02})
        self.assertIn("frame", nodes[0])
        self.assertIn("frame", nodes[2])
        self.assertEqual(nodes[4]["plane"], {"datum": "right"})
        self.assertEqual(nodes[4]["features"], ["n2", "n4"])

    def test_revolve_mid_plane_two_direction_and_reversed(self):
        line = {"kind": "line", "x1": 0.01, "y1": 0.0, "x2": 0.01, "y2": 0.02}
        axis = {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.02, "construction": True}
        for block in (
            {"operation": "boss", "angle": 1.570796, "revolve_type": "mid_plane"},
            {"operation": "boss", "angle": 1.0, "angle2": 0.5, "revolve_type": "two_direction"},
            {"operation": "boss", "angle": 3.141593, "revolve_type": "one_direction", "reversed": True},
        ):
            features = {
                "features": [
                    {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"counts": {"line": 2}}},
                    {"name": "Revolve1", "type": "Revolution", "revolve": block},
                ]
            }
            ir = thin_ir_mapper.build_auto_ir(
                features, lambda _n: _sk_detail([line, axis], ref="Front Plane"), server._ir_validation_errors
            )
            self.assertEqual(ir["verification"]["status"], "unverified", ir)

    def test_angled_face_sketch_and_sheet_metal_chamfer_shell(self):
        segs = [{"kind": "arc/circle", "cx": 0.0, "cy": 0.0, "radius": 0.02}]
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"counts": {"circle": 1}}},
                {"name": "Base-Flange1", "type": "SMBaseFlange", "base_flange": {"thickness": 0.002, "bend_radius": 0.002}},
                {"name": "Chamfer1", "type": "Chamfer", "chamfer": {
                    "chamfer_type": "distance_angle", "distance": 0.001, "angle": 0.785398,
                    "edges": [{"mid": [0.02, 0.0, 0.002], "kind": "circle", "length": 0.125664}],
                }},
                {"name": "Shell1", "type": "Shell", "shell": {"thickness": 0.001, "remove_faces": [0]}},
            ]
        }
        sk_angled = _sk_detail(segs, ref=None, origin=[0.01, 0.02, 0.03])
        ir = thin_ir_mapper.build_auto_ir(features, lambda _n: sk_angled, server._ir_validation_errors)
        self.assertEqual(ir["verification"]["status"], "unverified", ir)
        nodes = ir["graph"]["nodes"]
        self.assertEqual(nodes[0]["ref"], {"face": {"near": [0.01, 0.02, 0.03]}})
        self.assertEqual([n["type"] for n in nodes], ["sketch", "sheet_metal", "chamfer", "shell"])

    def test_unsupported_feature_preserves_partial_nodes(self):
        segs = [{"kind": "arc/circle", "cx": 0.0, "cy": 0.0, "radius": 0.02}]
        features = {
            "features": [
                {"name": "Sketch1", "type": "ProfileFeature", "sketch": {"counts": {"circle": 1}}},
                {"name": "Boss1", "type": "Extrusion", "extrude": {"operation": "boss", "end": "blind", "depth": 0.01}},
                {"name": "Fillet1", "type": "Fillet"},
            ]
        }
        ir = thin_ir_mapper.build_auto_ir(features, lambda _n: _sk_detail(segs), server._ir_validation_errors)
        self.assertIsNone(ir["graph"])
        self.assertEqual(ir["verification"]["status"], "failed")
        self.assertEqual(ir["verification"]["detail"]["reason"], "VOCABULARY_GAP")
        self.assertEqual(len(ir["verification"]["detail"]["partial_nodes"]), 2)


if __name__ == "__main__":
    unittest.main()
