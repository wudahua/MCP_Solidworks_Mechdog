"""v0.19.0 3D visual loop, dumb-solid compliance gate, RevolvRefSurf auto-IR, and rational NURBS weights tests."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_ADAPTER_DIR, "..", ".."))
_COMPILER_DIR = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for d in (_ADAPTER_DIR, _COMPILER_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

from mcp import types as mcp_types  # noqa: E402
import server  # noqa: E402
import thin_ir_mapper  # noqa: E402
from pycompiler import ir_schema, lowering  # noqa: E402


class TestV0190VisualAndCompliance(unittest.TestCase):
    def test_capture_view_return_image_emits_mcp_image_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "shot.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
            orig = server._call
            try:
                server._call = lambda tool, params: f"COMPLETED | file_path={png}"
                res = server.capture_view(str(png), return_image=True)
            finally:
                server._call = orig
            self.assertIsInstance(res, list)
            self.assertEqual(len(res), 2)
            self.assertIsInstance(res[0], mcp_types.TextContent)
            self.assertIsInstance(res[1], mcp_types.ImageContent)
            self.assertEqual(res[1].mime_type, "image/png")

    def test_set_component_appearance_registered_and_forwards(self):
        captured = []
        orig = server._call
        try:
            def fake_call(tool, params):
                captured.append((tool, dict(params)))
                return "COMPLETED"
            server._call = fake_call
            server.set_component_appearance(component_name="Part1-1", rgb_json="[255,0,0]", transparency=0.2, visible=True)
        finally:
            server._call = orig
        self.assertEqual(captured[0][0], "set_component_appearance")
        self.assertEqual(captured[0][1]["component_name"], "Part1-1")
        self.assertEqual(captured[0][1]["rgb_json"], "[255,0,0]")
        self.assertIs(captured[0][1]["visible"], True)

    def test_compare_parts_feature_level_compliance_flags_base_body_only(self):
        state = {"active": None}

        def fake_raw(tool, params):
            if tool == "activate_document":
                state["active"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["active"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "geometry":
                return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "mass_properties":
                return {"status": "COMPLETED", "cadState": {"features": ["volume=1.0", "surface_area=6.0", "cx=0", "cy=0", "cz=0"]}}
            if tool == "analyze_model" and params.get("analysis_type") == "features":
                feats = [{"name": "BaseBody1", "type": "BaseBody"}, {"name": "Origin", "type": "OriginProfileFeature"}]
                return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"features": feats})]}}
            raise AssertionError(f"unexpected {tool}")

        orig = server._call_raw
        server._call_raw = fake_raw
        try:
            res = server.compare_parts("Orig", "DumbCopy", verification_policy="feature_level_strict")
        finally:
            server._call_raw = orig
        self.assertIn("verified_criteria=COMPLIANCE_FAIL(base_body_only)", res)
        self.assertIn("has_base_body=true base_body_only=true", res)

    def test_thin_ir_mapper_maps_revolvrefsurf(self):
        node = thin_ir_mapper._surface_revolve_node({"name": "Surface-Revolve1"}, {"angle": 6.283185, "reverse": False})
        self.assertEqual(node["type"], "surface_revolve")
        self.assertAlmostEqual(node["angle"], 6.283185307179586)

    def test_rational_nurbs_weights_schema_and_lowering(self):
        prim = {
            "kind": "spline",
            "control_points": [0.0, 0.0, 0.01, 0.01, 0.02, 0.0, 0.03, 0.01],
            "weights": [1.0, 0.7071, 1.0, 1.0],
            "order": 4,
            "knots": [0, 0, 0, 0, 1, 1, 1, 1],
        }
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "front"}, "profile": [prim]},
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        ops = lowering.lower_sketch(graph["nodes"][0])
        sp_op = [o for o in ops if o.tool == "add_sketch_entity"][0]
        self.assertEqual(sp_op.params.get("weights"), [1.0, 0.7071, 1.0, 1.0])


if __name__ == "__main__":
    unittest.main()
