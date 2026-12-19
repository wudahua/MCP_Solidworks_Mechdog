"""v0.9.7 unit tests: FullRound fillet, mirror geometry_pattern & safe body_names,
*_expected_kind contract sync, and lowering.py AST payload drift gate.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.lowering import lower_fillet, lower_mirror  # noqa: E402
import thin_ir_mapper  # noqa: E402
import server  # noqa: E402


class TestV097FullRoundMirrorContract(unittest.TestCase):
    def test_ir_schema_accepts_full_round_fillet(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "document_type": "part",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "rectangle", "width": 0.02, "height": 0.02}],
                },
                {
                    "id": "b1",
                    "type": "extrude",
                    "sketch": "s1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.02,
                },
                {
                    "id": "f1",
                    "type": "fillet",
                    "mode": "full_round",
                    "face_sets": [
                        [{"near": [0.0, 0.01, 0.01]}],
                        [{"near": [0.01, 0.02, 0.01]}],
                        [{"near": [0.02, 0.01, 0.01]}],
                    ],
                },
            ],
        }
        errs = validate(graph)
        self.assertEqual(errs, [], f"Expected no errors, got: {errs}")

    def test_ir_schema_rejects_invalid_full_round_face_sets(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "document_type": "part",
            "units": "meters",
            "nodes": [
                {
                    "id": "f1",
                    "type": "fillet",
                    "mode": "full_round",
                    "face_sets": [
                        [{"near": [0.0, 0.01, 0.01]}],
                        [],
                        [{"near": [0.02, 0.01, 0.01]}],
                    ],
                },
            ],
        }
        errs = validate(graph)
        self.assertTrue(any("face_sets[1]" in e for e in errs), errs)

    def test_lower_fillet_full_round(self):
        ops = lower_fillet(
            {"id": "f1", "type": "fillet", "mode": "full_round", "propagate_tangent": True},
            [],
            full_round_face_sets=[[1], [2], [3]],
        )
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "add_edge_feature")
        self.assertEqual(ops[0].params["radius_or_distance"], 0.0)
        self.assertEqual(json.loads(ops[0].params["full_round_faces_json"]), [[1], [2], [3]])

    def test_thin_ir_full_round_fillet_with_face_sets(self):
        block = {
            "fillet_type": 3,
            "radius": 0.0,
            "propagate_tangent": True,
            "keep_features": True,
            "face_set1": [{"near": [0.0, 0.01, 0.01], "kind": "plane", "normal": [-1, 0, 0]}],
            "face_set2": [{"near": [0.01, 0.02, 0.01], "kind": "plane", "normal": [0, 1, 0]}],
            "face_set3": [{"near": [0.02, 0.01, 0.01], "kind": "plane", "normal": [1, 0, 0]}],
        }
        feat = {"name": "Fillet1", "type": "Fillet", "fillet": block}
        node = thin_ir_mapper._fillet_node(feat, block)
        self.assertEqual(node["mode"], "full_round")
        self.assertEqual(len(node["face_sets"]), 3)
        self.assertEqual(node["face_sets"][0][0]["near"], [0.0, 0.01, 0.01])

    def test_thin_ir_full_round_fillet_missing_face_sets_honest_gap(self):
        block = {"fillet_type": 3, "radius": 0.0, "edges": []}
        feat = {"name": "Fillet1", "type": "Fillet", "fillet": block}
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._fillet_node(feat, block)
        self.assertEqual(ctx.exception.reason, "RESOLVER_GAP")
        self.assertIn("full_round", str(ctx.exception))

    def test_mirror_geometry_pattern_and_safe_bodies(self):
        # 1. geometry_pattern flows through schema & lowering
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "document_type": "part",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "rectangle", "width": 0.02, "height": 0.02}],
                },
                {
                    "id": "b1",
                    "type": "extrude",
                    "sketch": "s1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.02,
                },
                {
                    "id": "m1",
                    "type": "mirror",
                    "plane": {"datum": "right"},
                    "features": ["b1"],
                    "geometry_pattern": True,
                },
            ],
        }
        self.assertEqual(validate(graph), [])
        ops = lower_mirror(graph["nodes"][2], feature_names=["Boss-Extrude1"])
        self.assertTrue(ops[0].params.get("geometry_pattern"))

        # 2. thin_ir_mapper._mirror_node forwards geometry_pattern
        block_gp = {
            "plane": "Right Plane",
            "features": ["Boss-Extrude1"],
            "geometry_pattern": True,
        }
        node = thin_ir_mapper._mirror_node(
            {"name": "Mirror1", "type": "MirrorPattern"}, block_gp, {"Boss-Extrude1": "n2"}
        )
        self.assertTrue(node.get("geometry_pattern"))

        # 3. thin_ir_mapper._mirror_node uses body_names when present
        block_bn = {
            "plane": "Right Plane",
            "mirror_bodies": True,
            "body_names": ["Boss-Extrude1", "Boss-Extrude2"],
            "body_count": 2,
        }
        node2 = thin_ir_mapper._mirror_node({"name": "Mirror2", "type": "MirrorSolid"}, block_bn, {})
        self.assertEqual(node2["bodies"], ["Boss-Extrude1", "Boss-Extrude2"])

        # 4. thin_ir_mapper._mirror_node fails closed when body_count > 1 and no body_names
        block_ambig = {
            "plane": "Right Plane",
            "mirror_bodies": True,
            "body_count": 3,
        }
        with self.assertRaises(thin_ir_mapper.ThinIrMappingError) as ctx:
            thin_ir_mapper._mirror_node({"name": "Mirror3", "type": "MirrorSolid"}, block_ambig, {})
        self.assertEqual(ctx.exception.reason, "RESOLVER_GAP")
        self.assertIn("body_names", str(ctx.exception))

    def test_server_add_mate_forwards_expected_kind_and_add_edge_feature_full_round(self):
        captured = []

        def fake_call(tool, params, **_kw):
            captured.append((tool, params))
            return {"success": True, "message": "ok", "data": {}}

        with patch.object(server, "_call", side_effect=fake_call):
            server.add_mate(
                mate_type="concentric",
                a_component="CompA-1",
                a_kind="face",
                a_index=12,
                a_expected_kind="cylinder",
                b_component="CompB-1",
                b_kind="face",
                b_index=5,
                b_expected_kind="cylinder",
            )
            server.add_edge_feature(
                feature_type="fillet",
                radius_or_distance=0.0,
                full_round_faces_json="[[0],[1],[2]]",
            )

        self.assertEqual(captured[0][0], "add_mate")
        self.assertEqual(captured[0][1]["a_expected_kind"], "cylinder")
        self.assertEqual(captured[0][1]["b_expected_kind"], "cylinder")
        self.assertEqual(captured[1][0], "add_edge_feature")
        self.assertEqual(captured[1][1]["radius_or_distance"], 0.0)
        self.assertEqual(captured[1][1]["full_round_faces_json"], "[[0],[1],[2]]")


if __name__ == "__main__":
    unittest.main()
