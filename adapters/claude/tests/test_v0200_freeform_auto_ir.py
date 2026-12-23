"""v0.20.0 A-class freeform auto-IR mapping & geometric anchor resolution tests."""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_ADAPTER_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for d in (_ADAPTER_DIR, _COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema  # noqa: E402


class TestV0200FreeformAutoIR(unittest.TestCase):
    def test_trim_surface_standard_and_mutual_mapping_and_schema(self):
        # Standard trim against datum plane
        n_std = thin_ir_mapper._trim_surface_node(
            {"name": "曲面-剪裁1"},
            {"trim_type": "standard", "trim_tools": ["右视基准面"], "pick_points": [[0.01, 0.0, 0.02]]},
            {},
            lambda _: None,
        )
        self.assertEqual(n_std["type"], "trim_surface")
        self.assertIs(n_std["mutual"], False)
        self.assertEqual(n_std["trim_tool"], "right")

        # Mutual trim between two surface bodies
        n_mut = thin_ir_mapper._trim_surface_node(
            {"name": "曲面-剪裁2"},
            {"trim_type": "mutual", "trim_tools": ["曲面-拉伸1", "曲面-拉伸2"], "pick_points": [[0.01, 0.0, 0.02]]},
            {"曲面-拉伸1": "n2", "曲面-拉伸2": "n4"},
            lambda _: None,
        )
        self.assertIs(n_mut["mutual"], True)
        self.assertEqual(n_mut["surface_bodies"], ["n2", "n4"])

        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"},
                 "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.02, "y2": 0}]},
                {"id": "n2", "type": "surface_extrude", "sketch": "n1", "depth": 0.02},
                {"id": "n3", "type": "sketch", "ref": {"datum": "top"},
                 "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.02, "y2": 0}]},
                {"id": "n4", "type": "surface_extrude", "sketch": "n3", "depth": 0.02},
                dict(n_std, id="n5"),
                dict(n_mut, id="n6"),
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])

    def test_delete_face_move_face_split_line_var_fillet_anchor_mapping_and_schema(self):
        n_df = thin_ir_mapper._delete_face_node(
            {"name": "删除面1"},
            {"option": "delete_and_patch", "face_anchors": [{"point": [0.01, 0.02, 0.03], "planar": True, "normal": [0, 0, 1]}]},
        )
        n_mf = thin_ir_mapper._move_face_node(
            {"name": "移动面1"},
            {"move_type": "offset", "distance": 0.002, "reverse": True,
             "face_anchors": [{"point": [0.01, 0.0, 0.01], "planar": True, "normal": [0, 1, 0]}]},
        )
        n_sl_proj = thin_ir_mapper._split_line_node(
            {"name": "分割线1"},
            {"split_type": "projection", "sketch": "草图2",
             "face_anchors": [{"point": [0.01, 0.01, 0.01]}], "single_direction": True},
            lambda nm: "n2" if nm == "草图2" else None,
        )
        n_sl_sil = thin_ir_mapper._split_line_node(
            {"name": "分割线2"},
            {"split_type": "silhouette", "plane": "上视基准面",
             "face_anchors": [{"point": [0.01, 0.01, 0.01]}]},
            lambda _: None,
        )
        n_vf = thin_ir_mapper._var_fillet_node(
            {"name": "圆角1"},
            {"radii": [0.002, 0.005], "edges": [{"mid": [0.01, 0.0, 0.0], "kind": "line"}]},
        )

        self.assertEqual(n_df["option"], "delete_and_patch")
        self.assertEqual(n_mf["reversed"], True)
        self.assertEqual(n_sl_proj["sketch"], "n2")
        self.assertEqual(n_sl_sil["plane"], "top")
        self.assertEqual(n_vf["radii"], [0.002, 0.005])

        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.02},
                {"id": "n2", "type": "sketch", "ref": {"datum": "front"},
                 "profile": [{"kind": "line", "x1": 0, "y1": 0, "x2": 0.01, "y2": 0.01}]},
                dict(n_sl_proj, id="n3"),
                dict(n_sl_sil, id="n4"),
                dict(n_mf, id="n5"),
                dict(n_vf, id="n6"),
                dict(n_df, id="n7"),
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])


if __name__ == "__main__":
    unittest.main()
