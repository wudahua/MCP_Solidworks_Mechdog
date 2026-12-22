"""v0.9.11 unit tests: curve_pattern bodies, BeltProfileFeature, partial_graph,
and multi-locale default configuration aliases (Varsayilan/Standard/Par defaut/etc.).
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "compiler" / "solidworks"))
sys.path.insert(0, str(REPO_ROOT / "adapters" / "claude"))

from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.lowering import lower_curve_pattern  # noqa: E402
import thin_ir_mapper  # noqa: E402
import server  # noqa: E402


class TestV0911ContractsCurveBodiesLocale(unittest.TestCase):
    def test_curve_pattern_bodies_schema_and_lowering(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "document_type": "part",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "front"},
                    "profile": [{"kind": "rectangle", "width": 0.1, "height": 0.05}],
                },
                {
                    "id": "b1",
                    "type": "extrude",
                    "sketch": "s1",
                    "operation": "boss",
                    "end": "blind",
                    "depth": 0.01,
                    "merge_result": False,
                },
                {
                    "id": "cp1",
                    "type": "curve_pattern",
                    "curve": "s1",
                    "bodies": [0],
                    "count": 57,
                    "equal_spacing": True,
                    "offset_curve": True,
                    "tangent_to_curve": True,
                },
            ],
        }
        self.assertEqual(validate(graph), [])
        ops = lower_curve_pattern(graph["nodes"][2], curve_name="Sketch1")
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0].tool, "create_pattern")
        self.assertEqual(json.loads(ops[0].params["bodies_json"]), [0])
        self.assertEqual(ops[0].params["count"], 57)

    def test_thin_ir_belt_profile_and_partial_graph_on_failure(self):
        features = {
            "features": [
                {
                    "name": "Sketch2",
                    "type": "BeltProfileFeature",
                    "sketch": {"counts": {"line": 4}},
                    "plane": {"ref": "Front Plane"},
                },
                {
                    "name": "Extrude-Thin1",
                    "type": "ExtruThin",
                    "parent_sketch": "Sketch2",
                    "extrude": {
                        "operation": "boss",
                        "end": "mid_plane",
                        "depth": 0.145,
                        "thin": True,
                        "thin_type": "one_direction",
                        "thin_thickness": 0.01,
                    },
                },
                {
                    "name": "Unsupported1",
                    "type": "SomeFutureFeature",
                },
            ]
        }

        def fake_read_sketch(_name):
            return {
                "plane": {"ref": "Front Plane", "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]}},
                "sketch": {
                    "segments": [
                        {"kind": "line", "x1": 0, "y1": 0, "x2": 0.1, "y2": 0},
                        {"kind": "line", "x1": 0.1, "y1": 0, "x2": 0.1, "y2": 0.05},
                        {"kind": "line", "x1": 0.1, "y1": 0.05, "x2": 0, "y2": 0.05},
                        {"kind": "line", "x1": 0, "y1": 0.05, "x2": 0, "y2": 0},
                    ],
                },
            }

        res = thin_ir_mapper.build_auto_ir(features, fake_read_sketch, validate)
        self.assertEqual(res["verification"]["status"], "failed")
        detail = res["verification"]["detail"]
        self.assertEqual(len(detail["partial_nodes"]), 2)
        self.assertIn("partial_graph", detail)
        self.assertEqual(len(detail["partial_graph"]["nodes"]), 2)
        self.assertEqual(validate(detail["partial_graph"]), [])

    def test_multi_locale_default_config_aliases(self):
        for alias in ("Default", "默认", "По умолчанию", "Varsayılan", "Varsayilan", "Standard", "Par défaut", "既定", "Predeterminado", "기본값"):
            self.assertEqual(server._normalize_asm_config(alias), "<default>", f"Failed for {alias!r}")
        self.assertEqual(server._normalize_asm_config("Config_Custom_1"), "config_custom_1")


if __name__ == "__main__":
    unittest.main()
