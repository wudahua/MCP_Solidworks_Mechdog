"""Offline tests for v0.5.9: save_analysis paged features, cylinder anchor origin fix, up_to_surface reverse enforce, IR mirror face, rotation_order echo."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
ADAPTER_DIR = ROOT / "adapters" / "claude"
PYCOMPILER_DIR = ROOT / "compiler" / "solidworks"
for p in (str(ADAPTER_DIR), str(PYCOMPILER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import server
from pycompiler import compiler, ir_schema, resolver


class _CylFacePort:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._sv = 0

    def get_state(self) -> dict:
        return {"stateVersion": self._sv, "activeDocument": "Wheel"}

    def execute(self, tool: str, params: dict, state_version: int = 0) -> dict:
        self.calls.append((tool, dict(params)))
        self._sv += 1
        if tool == "analyze_model" and params.get("analysis_type") == "faces":
            return {
                "status": "COMPLETED",
                "stateVersion": self._sv,
                "cadState": {
                    "features": [
                        json.dumps({
                            "faces": [
                                {
                                    "i": 6,
                                    "planar": False,
                                    "kind": "cylinder",
                                    "origin": [0.0, 0.0, 0.0],
                                    "axis": [0.0, 0.0, 1.0],
                                    "radius": 0.4105,
                                    # On-surface representative point (distance=0.4105 from axis!)
                                    "point": [0.4105, 0.0, 0.05],
                                    "area": 0.25,
                                },
                                {
                                    "i": 2,
                                    "planar": True,
                                    "normal": [1.0, 0.0, 0.0],
                                    "point": [0.02, 0.0, 0.0],
                                    "area": 0.01,
                                },
                            ]
                        })
                    ]
                },
            }
        return {
            "status": "COMPLETED",
            "stateVersion": self._sv,
            "cadState": {"activeDocument": "Wheel", "activeSketch": "Sketch1", "features": [f"{tool}_1"]},
        }


class V059PagingCylinderMirrorTest(unittest.TestCase):
    def test_cylinder_face_anchor_uses_origin_not_surface_point(self) -> None:
        port = _CylFacePort()
        idx, ev = resolver.resolve_face_by_anchor(
            port, 0, {"near": [0.4105, 0.0, 0.05], "kind": "cylinder", "radius": 0.4105}
        )
        self.assertEqual(idx, 6)
        self.assertEqual(ev["kind"], "cylinder")

    def test_mirror_node_supports_planar_face_anchor(self) -> None:
        graph = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": [
                {"id": "n1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02},
                {
                    "id": "n2",
                    "type": "mirror",
                    "plane": {"face": {"near": [0.02, 0.0, 0.0]}},
                    "features": ["n1"],
                },
            ],
        }
        self.assertEqual(ir_schema.validate(graph), [])
        port = _CylFacePort()
        res = compiler.compile_and_run(port, graph)
        self.assertEqual(res.status, "COMPLETED", res.to_dict())
        mirror_calls = [p for t, p in port.calls if t == "create_pattern" and p.get("pattern_type") == "mirror"]
        self.assertEqual(len(mirror_calls), 1)
        self.assertEqual(mirror_calls[0]["plane_face_index"], 2)
        self.assertNotIn("plane", mirror_calls[0])

    def test_save_analysis_pages_features_and_reports_stage_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            part = Path(tmp) / "big_part.SLDPRT"
            part.write_bytes(b"dummy-sldprt")
            pages_seen = []

            def fake_call_raw(tool, params):
                if tool == "open_document":
                    return {"status": "COMPLETED", "cadState": {"activeDocument": "big_part.SLDPRT", "activeDocumentPath": str(part)}}
                if tool == "verify_state":
                    return {"status": "COMPLETED", "cadState": {"activeDocument": "big_part.SLDPRT", "activeDocumentPath": str(part), "activeSketch": None, "solidworksVersion": "34.0.0"}}
                if tool == "analyze_model":
                    at = params["analysis_type"]
                    if at == "features":
                        off = params.get("offset", 0)
                        pages_seen.append(off)
                        if off == 0:
                            payload = {"feature_count": 25, "total_features": 30, "has_more": True, "features": [{"name": f"F{i}", "type": "Extrusion"} for i in range(25)], "equations": ["D1=10"]}
                        else:
                            payload = {"feature_count": 5, "total_features": 30, "has_more": False, "features": [{"name": f"F{i}", "type": "Extrusion"} for i in range(25, 30)], "equations": []}
                        return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
                    if at == "mass_properties":
                        return {"status": "COMPLETED", "cadState": {"features": ["volume=1e-5", "surface_area=0.01", "cx=0", "cy=0", "cz=0"]}}
                    if at == "geometry":
                        return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
                raise AssertionError(f"unexpected {tool} {params}")

            with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(str(part))
            self.assertIn("COMPLETED", out)
            self.assertEqual(pages_seen, [0, 25])
            art_path = Path(tmp) / ".solidpilot" / "big_part.SLDPRT.analysis.json"
            art = json.loads(art_path.read_text(encoding="utf-8"))
            self.assertEqual(len(art["recipe"]["features"]["features"]), 30)
            self.assertEqual(art["recipe"]["features"]["equations"], ["D1=10"])

            # Verify structured stage error on timeout
            def fail_features(tool, params):
                if tool == "analyze_model" and params.get("analysis_type") == "features":
                    raise RuntimeError("TIMEOUT after 120.0s")
                return fake_call_raw(tool, params)

            with mock.patch.object(server, "_call_raw", side_effect=fail_features):
                with self.assertRaises(Exception) as ctx:
                    server.save_analysis(str(part))
            self.assertIn("stage=analyze_model(features, offset=0, limit=25)", str(ctx.exception))

    def test_csharp_up_to_surface_reverse_and_assembly_rotation_order(self) -> None:
        feat_cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Features.cs").read_text(encoding="utf-8")
        self.assertIn("extrude up_to_surface enforce ReverseDirection=", feat_cs)
        asm_cs = (ROOT / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Assembly.cs").read_text(encoding="utf-8")
        self.assertIn('root["rotation_order"] = "row_major";', asm_cs)


if __name__ == "__main__":
    unittest.main()
