import json
import os
import sys
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_CLAUDE_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.abspath(os.path.join(_CLAUDE_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_CLAUDE_DIR, _COMPILER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
import config  # noqa: E402
import execution_client  # noqa: E402
from pycompiler.ir_schema import validate  # noqa: E402
from pycompiler.resolver import FeatureError, resolve_component_entity_by_anchor  # noqa: E402


class TestV0912AsmTorusArcTimeout(unittest.TestCase):
    def test_nested_component_path_validation_hint(self):
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "n35",
                    "type": "component",
                    "source": {"path": "subasm.SLDASM"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                },
                {
                    "id": "n139",
                    "type": "mate",
                    "mate_type": "coincident",
                    "sides": [
                        {"component": "n35", "anchor": {"kind": "datum_plane", "datum": "front"}},
                        {
                            "component": "HC-SR04 Ping Sensor Assem_txt-1/PCB_txt-1",
                            "anchor": {"kind": "datum_plane", "datum": "front"},
                        },
                    ],
                },
            ],
        }
        errs = validate(graph)
        self.assertTrue(errs)
        msg = " ".join(errs)
        self.assertIn("<earlier_component_node_id>/<child_runtime_name>", msg)
        self.assertIn("n35", msg)

    def test_circle_anchor_matches_arc_by_center_and_reports_filter_rejects(self):
        payload = {
            "edges": [
                {
                    "i": 17,
                    "kind": "arc",
                    "mid": [-0.003535, 0.002, 0.0],
                    "center": [0.0, 0.002, 0.0],
                    "axis": [0.0, 0.0, 1.0],
                    "radius": 0.003535,
                }
            ]
        }

        class FakePort:
            def execute(self, tool, params, state_version=0):
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}

        # Match arc by center + radius + axis
        kind, idx = resolve_component_entity_by_anchor(
            FakePort(),
            1,
            "SG90-1",
            {"kind": "circle", "near": [0.0, 0.002, 0.0], "radius": 0.003535, "dir": [0.0, 0.0, 1.0]},
            node_id="m68",
        )
        self.assertEqual((kind, idx), ("edge", 17))

        # Radius mismatch should explicitly note filter rejection
        with self.assertRaises(FeatureError) as ctx:
            resolve_component_entity_by_anchor(
                FakePort(),
                1,
                "SG90-1",
                {"kind": "circle", "near": [0.0, 0.002, 0.0], "radius": 0.010, "dir": [0.0, 0.0, 1.0]},
                node_id="m68",
            )
        self.assertIn("rejected by radius/axis filter", str(ctx.exception))

    def test_compare_parts_torus_and_cone_analytic_face_matching(self):
        # Same torus with opposite UV representative points (Donusturucu.SLDPRT case)
        t_a = {
            "kind": "torus",
            "planar": False,
            "center": [0.0, 0.0, 0.005],
            "axis": [0.0, 0.0, 1.0],
            "major_radius": 0.010,
            "minor_radius": 0.002,
            "area": 0.00039478,
            "point": [0.012, 0.0, 0.005],
        }
        t_b = {
            "kind": "torus",
            "planar": False,
            "center": [0.0, 0.0, 0.005],
            "axis": [0.0, 0.0, -1.0],
            "major_radius": 0.010,
            "minor_radius": 0.002,
            "area": 0.00039478,
            "point": [-0.012, 0.0, 0.005],  # 24 mm away circumferentially!
        }
        t_diff = dict(t_b, minor_radius=0.004)
        self.assertTrue(server._faces_compatible(t_a, t_b))
        self.assertFalse(server._faces_compatible(t_a, t_diff))
        missing, extra = server._diff_faces([t_a], [t_b])
        self.assertEqual((missing, extra), ([], []))

        # Same cone with different UV representative points along the cone
        c_a = {
            "kind": "cone",
            "planar": False,
            "origin": [0.0, 0.0, 0.0],
            "axis": [0.0, 0.0, 1.0],
            "half_angle": 0.523599,
            "area": 0.0005,
            "point": [0.005, 0.0, 0.005],
        }
        c_b = {
            "kind": "cone",
            "planar": False,
            "origin": [0.0, 0.0, 0.010],
            "axis": [0.0, 0.0, -1.0],
            "half_angle": 0.523599,
            "area": 0.0005,
            "point": [-0.005, 0.0, 0.005],
        }
        self.assertTrue(server._faces_compatible(c_a, c_b))

    def test_mate_http_timeout_floor_and_schema_move_copy_body(self):
        self.assertGreaterEqual(config.MATE_HTTP_TIMEOUT, 300.0)
        seen_timeouts = []

        class _FakeResp:
            status_code = 200

            def json(self):
                return {"status": "COMPLETED", "stateVersion": 2}

        class _FakeClient:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, json=None):
                return _FakeResp()

        def _fake_http_client(timeout=None):
            seen_timeouts.append(timeout)
            return _FakeClient()

        with mock.patch.object(execution_client, "_http_client", side_effect=_fake_http_client):
            execution_client.call_tool("add_mate", "op1", 1, {})
            execution_client.call_tool("analyze_model", "op2", 1, {})

        self.assertEqual(seen_timeouts[0], config.MATE_HTTP_TIMEOUT)
        self.assertEqual(seen_timeouts[1], config.HTTP_TIMEOUT)

        schema_path = os.path.join(_REPO_ROOT, "cad-planner", "contracts", "feature-graph.schema.json")
        with open(schema_path, "r", encoding="utf-8") as fh:
            schema = json.load(fh)
        self.assertIn("move_copy_body", schema["feature_types"])
        for k in ("bodies", "translate", "rotate", "rot_origin", "copy", "num_copies"):
            self.assertIn(k, schema["feature_types"]["move_copy_body"])


if __name__ == "__main__":
    unittest.main()
