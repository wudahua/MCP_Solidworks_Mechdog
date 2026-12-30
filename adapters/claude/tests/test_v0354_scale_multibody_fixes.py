"""Offline unit tests for v0.34.3 multi-body Scale fixes:
1. thin_ir_mapper preserves single-element scale.bodies on multi-body parts.
2. thin_ir_mapper fails closed with VOCABULARY_GAP when scale.bodies cannot be mapped
   (unless body_count == 1 and len(raw_bodies) == 1).
3. SolidWorksService.Surface.cs never silently falls back to all bodies when explicit
   bodies fail to match, reports bodies_unmatched on partial mismatch, and falls back to
   sheet bodies when bodies is omitted on sheet-only parts.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

import thin_ir_mapper  # noqa: E402


class TestScaleMultibodyFixes(unittest.TestCase):
    def test_preserves_single_body_selection_in_multibody_auto_ir(self) -> None:
        features = {
            "features": [
                {
                    "name": "Sk1",
                    "type": "ProfileFeature",
                    "sketch": {"plane": {"ref": "Front Plane", "offset": 0.0}},
                },
                {
                    "name": "Boss1",
                    "type": "Extrusion",
                    "extrude": {"operation": "boss", "end": "blind", "depth": 0.01},
                    "parent_sketch": "Sk1",
                },
                {
                    "name": "MoveCopy1",
                    "type": "MoveCopyBody",
                    "move_copy_body": {
                        "bodies": ["Boss1"],
                        "transform_type": 1,
                        "transform_xyz": [0.06, 0.0, 0.0],
                        "copy": True,
                    },
                },
                {
                    "name": "Scale1",
                    "type": "Scale",
                    "scale": {
                        "type": "centroid",
                        "uniform": True,
                        "factor": 0.5,
                        "bodies": ["Boss1"],
                    },
                },
            ]
        }

        def _fake_sketch(_name: str) -> dict:
            return {
                "plane": {
                    "ref": "Front Plane",
                    "offset": 0.0,
                    "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                },
                "sketch": {
                    "segments": [
                        {"kind": "line", "x1": -0.02, "y1": -0.02, "x2": 0.02, "y2": -0.02},
                        {"kind": "line", "x1": 0.02, "y1": -0.02, "x2": 0.02, "y2": 0.02},
                        {"kind": "line", "x1": 0.02, "y1": 0.02, "x2": -0.02, "y2": 0.02},
                        {"kind": "line", "x1": -0.02, "y1": 0.02, "x2": -0.02, "y2": -0.02},
                    ]
                },
            }

        g = thin_ir_mapper.map_thin_graph(features, _fake_sketch, body_count=2)
        scale_node = g["nodes"][-1]
        self.assertEqual(scale_node["type"], "scale")
        self.assertEqual(scale_node["bodies"], ["n2"])

    def test_unmapped_scale_bodies_fail_closed_except_proven_single_body(self) -> None:
        feat = {"name": "Scale1", "type": "Scale"}
        blk = {"type": "centroid", "uniform": True, "factor": 0.5, "bodies": ["UnknownBody"]}

        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx_multi:
            thin_ir_mapper._scale_node(feat, blk, {"Boss1": "n2"}, body_count=2)
        self.assertEqual(ctx_multi.exception.reason, "VOCABULARY_GAP")

        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx_none:
            thin_ir_mapper._scale_node(feat, blk, {"Boss1": "n2"}, body_count=None)
        self.assertEqual(ctx_none.exception.reason, "VOCABULARY_GAP")

        # Single-body document with 1 unmapped entry may safely omit bodies
        n_single = thin_ir_mapper._scale_node(feat, blk, {}, body_count=1)
        self.assertNotIn("bodies", n_single)

        # Even on single-body, 2+ unmapped entries still fail closed
        blk_two = {"type": "centroid", "uniform": True, "factor": 0.5, "bodies": ["A", "B"]}
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError):
            thin_ir_mapper._scale_node(feat, blk_two, {}, body_count=1)

    def test_surface_cs_guards_explicit_scale_bodies_and_sheet_fallback(self) -> None:
        src = (
            REPO_ROOT
            / "execution"
            / "solidworks"
            / "SolidworksExecution"
            / "Services"
            / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("bool hasExplicitBodies = requestedBodies.Count > 0;", src)
        self.assertIn("none of requested bodies", src)
        self.assertIn("Available bodies:", src)
        self.assertIn("bodies_unmatched=[", src)
        self.assertIn("Fallback for sheet-only parts when bodies is omitted", src)


if __name__ == "__main__":
    unittest.main()
