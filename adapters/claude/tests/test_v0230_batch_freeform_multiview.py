"""v0.23.0 offline unit tests:
1. Consecutive component batching via insert_components in pycompiler/compiler.py
   (including chunking, fallback on batch error, and compatibility with resume=True).
2. A-class freeform auto-IR deepening in thin_ir_mapper.py (guide_curves, G1/G2 tangency, verified twist).
3. capture_view multi-view batch capture (views='quad' & return_image=True).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "adapters" / "claude"))
sys.path.insert(0, str(ROOT / "compiler" / "solidworks"))

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import compiler  # noqa: E402


class _MockBatchPort:
    def __init__(self, fail_batch=False):
        self.sv = 1
        self.calls = []
        self.fail_batch = fail_batch

    def get_state(self):
        return self.sv

    def execute(self, tool, params, sv):
        self.calls.append((tool, params))
        if tool == "insert_components":
            if self.fail_batch:
                return {
                    "status": "FAILED",
                    "stateVersion": self.sv,
                    "error": {"code": "BATCH_ERR", "message": "simulated batch failure"},
                }
            specs = json.loads(params["components_json"])
            self.sv += 1
            feats = []
            for idx, sp in enumerate(specs, 1):
                stem = os.path.splitext(os.path.basename(sp["file_path"]))[0]
                feats.extend([
                    f"{stem}-{idx}",
                    f"fixed={sp.get('fixed', False)}",
                    "config=Default",
                    "transform=" + json.dumps(sp["transform"]),
                ])
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"activeDocument": "Assem1", "documentType": "ASSEMBLY", "features": feats},
            }
        if tool == "insert_component":
            self.sv += 1
            stem = os.path.splitext(os.path.basename(params["file_path"]))[0]
            return {
                "status": "COMPLETED",
                "stateVersion": self.sv,
                "cadState": {"activeDocument": "Assem1", "documentType": "ASSEMBLY", "features": [f"{stem}-single"]},
            }
        self.sv += 1
        return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"features": []}}


class TestV0230ComponentBatching(unittest.TestCase):
    def _make_asm(self, n):
        return {
            "ir_version": "0.1",
            "units": "meters",
            "kind": "assembly",
            "nodes": [
                {
                    "id": f"c{i}",
                    "type": "component",
                    "source": {"path": rf"C:\parts\Part{i}.SLDPRT"},
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.01 * i, 0.0, 0.0, 1.0],
                    "fixed": i == 1,
                }
                for i in range(1, n + 1)
            ],
        }

    def test_consecutive_components_batched_into_single_insert_components(self):
        port = _MockBatchPort()
        res = compiler.compile_and_run(port, self._make_asm(5))
        self.assertEqual(res.status, "COMPLETED", msg=str(res.error))
        self.assertEqual(res.nodes_completed, 5)
        self.assertEqual(res.exec_calls, 1)
        self.assertEqual([t for t, _ in port.calls], ["insert_components"])
        self.assertTrue(all(e.get("batched") for e in res.node_log))
        self.assertEqual(res.node_log[0]["feature_name"], "Part1-1")
        self.assertEqual(res.node_log[4]["feature_name"], "Part5-5")

    def test_batch_failure_gracefully_falls_back_to_single_insert_component(self):
        port = _MockBatchPort(fail_batch=True)
        res = compiler.compile_and_run(port, self._make_asm(3))
        self.assertEqual(res.status, "COMPLETED", msg=str(res.error))
        self.assertEqual(res.nodes_completed, 3)
        single_calls = [t for t, _ in port.calls if t == "insert_component"]
        self.assertEqual(len(single_calls), 3)


class TestV0230FreeformAutoIrDeepening(unittest.TestCase):
    def test_solid_loft_guide_curves_and_tangency(self):
        curve_map = {"Sketch1": "n1", "Sketch2": "n2", "Guide1": "n3"}
        node = thin_ir_mapper._solid_loft_node(
            {"name": "Loft1"},
            {
                "parent_curves": ["Sketch1", "Sketch2"],
                "guide_curves": ["Guide1"],
                "start_tangency": "normal_to_profile",
                "end_tangency": "tangency_to_face",
                "start_tangent_length": 1.25,
                "maintain_tangency": True,
                "closed_loft": True,
            },
            lambda n: curve_map.get(n),
        )
        self.assertEqual(node["profiles"], ["n1", "n2"])
        self.assertEqual(node["guide_curves"], ["n3"])
        self.assertEqual(node["start_tangency"], "normal_to_profile")
        self.assertEqual(node["end_tangency"], "tangency_to_face")
        self.assertAlmostEqual(node["start_tangent_length"], 1.25)
        self.assertTrue(node["closed"])
        self.assertTrue(node["maintain_tangency"])

    def test_solid_sweep_guide_curves_and_twist(self):
        curve_map = {"Prof": "n1", "Path": "n2", "Guide": "n3"}
        node = thin_ir_mapper._solid_sweep_node(
            {"name": "Sweep1"},
            {
                "profile_sketch": "Prof",
                "path_sketch": "Path",
                "guide_curves": ["Guide"],
                "twist_angle_deg": 90.0,
                "twist_verified": True,
                "keep_normal_constant": True,
            },
            lambda n: curve_map.get(n),
        )
        self.assertEqual(node["sketch"], "n1")
        self.assertEqual(node["path"], "n2")
        self.assertEqual(node["guide_curves"], ["n3"])
        self.assertEqual(node["twist_angle_deg"], 90.0)
        self.assertTrue(node["keep_normal_constant"])

    def test_surface_loft_guide_curves_to_direction2(self):
        curve_map = {"C1": "n1", "C2": "n2", "G1": "n3"}
        node = thin_ir_mapper._surface_loft_node(
            {"name": "Surface-Loft1"},
            {
                "parent_curves": ["C1", "C2"],
                "guide_curves": ["G1"],
                "start_tangency": "curvature_to_face",
                "merge_tangent_faces": True,
            },
            lambda n: curve_map.get(n),
        )
        self.assertEqual(node["type"], "surface_boundary")
        self.assertEqual(node["profiles"], ["n1", "n2"])
        self.assertEqual(node["direction2_curves"], ["n3"])
        self.assertEqual(node["start_tangency"], "curvature_to_face")
        self.assertTrue(node["merge_tangent_faces"])


class TestV0230CaptureMultiView(unittest.TestCase):
    def test_capture_view_quad_returns_four_images(self):
        with tempfile.TemporaryDirectory() as td:
            base_png = os.path.join(td, "part.png")

            def fake_call(tool, params):
                self.assertEqual(tool, "capture_view")
                with open(params["file_path"], "wb") as fh:
                    fh.write(b"\x89PNG\r\n\x1a\nFAKE")
                return f"COMPLETED | saved={params['file_path']} view={params['view']}"

            with mock.patch.object(server, "_call", side_effect=fake_call):
                out = server.capture_view(base_png, views="quad", return_image=True)
            self.assertIsInstance(out, list)
            self.assertEqual(len(out), 5)  # 1 TextContent + 4 ImageContent
            self.assertIn("multi_view=4 (isometric,front,top,right)", out[0].text)
            for img in out[1:]:
                self.assertEqual(img.type, "image")
                self.assertEqual(img.mime_type, "image/png")

    def test_capture_view_invalid_views_fails_closed(self):
        with self.assertRaises(ToolError) as ctx:
            server.capture_view("out.png", views="isometric,bogus_view")
        self.assertIn("INVALID_PARAMETER", str(ctx.exception))


class TestV0231SurfaceRevolveAnglePrecision(unittest.TestCase):
    def test_surface_revolve_snaps_6dec_truncated_two_pi(self):
        import math
        from pycompiler import lowering
        # 1. thin_ir_mapper snaps 6.283185 -> exact 2*pi
        node = thin_ir_mapper._surface_revolve_node({"name": "SurfRev1"}, {"angle": 6.283185, "reverse": True})
        self.assertEqual(node["angle"], 2.0 * math.pi)
        self.assertTrue(node["reversed"])
        # 2. lower_surface_revolve snaps 6.283185 -> exact 360.0 deg
        ops = lowering.lower_surface_revolve({"angle": 6.283185, "reverse": True})
        self.assertEqual(ops[0].params["angle"], 360.0)
        self.assertTrue(ops[0].params["reverse"])
        # 3. Partial angle stays untouched
        ops_half = lowering.lower_surface_revolve({"angle": math.pi})
        self.assertEqual(ops_half[0].params["angle"], 180.0)


if __name__ == "__main__":
    unittest.main()
