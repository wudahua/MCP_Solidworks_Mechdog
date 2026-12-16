"""Offline tests for v0.5.12: support-surface 1:N geometry_equivalent, coaxial cylinder disambiguation, D8 Codex TOML alignment, save_analysis partial page preservation."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for p in (ROOT / "adapters" / "claude", ROOT / "compiler" / "solidworks", ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import cad_doctor
import register_mcp
import server
from pycompiler import resolver


class _TwoCoaxCylPort:
    def execute(self, tool: str, params: dict, state_version: int = 0) -> dict:
        return {
            "status": "COMPLETED",
            "stateVersion": 1,
            "cadState": {
                "features": [
                    json.dumps({
                        "faces": [
                            {
                                "i": 4, "planar": False, "kind": "cylinder",
                                "origin": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0],
                                "radius": 0.4105, "point": [-0.4105, 0.0, -0.119],
                            },
                            {
                                "i": 6, "planar": False, "kind": "cylinder",
                                "origin": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0],
                                "radius": 0.4105, "point": [-0.4105, 0.0, 0.119],
                            },
                        ]
                    })
                ]
            },
        }


class V0512PythonFixesTest(unittest.TestCase):
    def test_coaxial_cylinder_disambiguates_by_nearest_point(self) -> None:
        port = _TwoCoaxCylPort()
        # Near z=+0.119 -> uniquely closer to face 6 than face 4 (z=-0.119)
        idx, ev = resolver.resolve_face_by_anchor(
            port, 0, {"near": [-0.4105, 0.0, 0.119], "kind": "cylinder", "radius": 0.4105}
        )
        self.assertEqual(idx, 6)
        self.assertEqual(ev.get("disambiguated_by"), "nearest_point")
        self.assertEqual(sorted(ev.get("candidate_face_indices")), [4, 6])

        # Exact midpoint z=0.0 is genuinely equidistant -> still fails closed with REFERENCE_AMBIGUOUS
        with self.assertRaises(Exception) as ctx:
            resolver.resolve_face_by_anchor(
                port, 0, {"near": [-0.4105, 0.0, 0.0], "kind": "cylinder", "radius": 0.4105}
            )
        self.assertIn("ambiguous", str(ctx.exception).lower())

    def test_compare_parts_support_surface_aggregation_detects_1_to_n_split(self) -> None:
        # 1 cylinder face on B (area=0.01) vs 4 split cylinder sectors on A (total area=0.01)
        # 1:1 diff leaves 3 unmatched sectors (unmatched_area_ratio > 0.5%), but aggregated diff is 0.00%!
        mass_lines = [
            "volume=1e-05", "surface_area=0.02", "center_of_mass=[0.0, 0.0, 0.0]",
            "density=1000.0", "Ixx=1e-6", "Iyy=1e-6", "Izz=1e-6",
        ]
        faces_a = [
            {"kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.01},
            {"kind": "cylinder", "planar": False, "axis": [0, 0, 1], "origin": [0, 0, 0], "point": [0.005, 0, 0.01], "radius": 0.005, "area": 0.0025},
            {"kind": "cylinder", "planar": False, "axis": [0, 0, 1], "origin": [0, 0, 0], "point": [0, 0.005, 0.01], "radius": 0.005, "area": 0.0025},
            {"kind": "cylinder", "planar": False, "axis": [0, 0, 1], "origin": [0, 0, 0], "point": [-0.005, 0, 0.01], "radius": 0.005, "area": 0.0025},
            {"kind": "cylinder", "planar": False, "axis": [0, 0, 1], "origin": [0, 0, 0], "point": [0, -0.005, 0.01], "radius": 0.005, "area": 0.0025},
        ]
        faces_b = [
            {"kind": "plane", "planar": True, "normal": [0, 0, 1], "point": [0, 0, 0], "area": 0.01},
            {"kind": "cylinder", "planar": False, "axis": [0, 0, 1], "origin": [0, 0, 0], "point": [0.005, 0, 0.01], "radius": 0.005, "area": 0.01},
        ]
        state = {"doc": "A"}

        def fake_call_raw(tool, params):
            if tool == "activate_document":
                state["doc"] = params["title"]
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["doc"], "activeDocumentPath": ""}}
            if tool == "verify_state":
                return {"status": "COMPLETED", "cadState": {"activeDocument": state["doc"], "activeDocumentPath": "", "documentType": "PART"}}
            if tool == "analyze_model":
                at = params["analysis_type"]
                is_a = state["doc"] == "A"
                if at == "mass_properties":
                    return {"status": "COMPLETED", "cadState": {"features": mass_lines}}
                if at == "geometry":
                    return {"status": "COMPLETED", "cadState": {"features": [f"solid_bodies=1", f"face_count={len(faces_a) if is_a else len(faces_b)}", "edge_count=10", "vertex_count=4"]}}
                if at == "faces":
                    return {"status": "COMPLETED", "cadState": {"features": [json.dumps({"faces": faces_a if is_a else faces_b})]}}
            raise AssertionError(f"unexpected {tool}")

        with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw):
            out = server.compare_parts("A", "B", detail="faces")
        self.assertIn("agg_area_diff=0.00%", out)
        self.assertIn("segmented_groups=1", out)
        self.assertIn("geometry_equivalent=true(face_segmentation_only)", out)
        self.assertIn("verified_criteria=FAIL", out)

    def test_cad_doctor_d8_codex_path_matches_register_mcp_and_parses_toml(self) -> None:
        reg_codex = str(register_mcp.default_client_paths()["codex"])
        doc_map = dict(cad_doctor._default_mcp_client_configs())
        self.assertEqual(doc_map["codex"], reg_codex)
        self.assertTrue(reg_codex.endswith("config.toml"))

        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "config.toml"
            toml_path.write_text(
                '[mcp_servers.MCP_Solidworks_Mechdog]\n'
                'command = "python"\n'
                '[mcp_servers.MCP_Solidworks_Mechdog.env]\n'
                'EXECUTION_EXE_PATH = "C:\\\\old\\\\MCP_Solidworks_Mechdog.exe"\n',
                encoding="utf-8",
            )
            res = cad_doctor.check_client_exe_overrides(
                str(Path(tmp) / "Release"),
                config_paths=[("codex", str(toml_path))],
            )
            self.assertEqual(res.status, "WARN")
            self.assertEqual(len(res.details["mismatches"]), 1)
            self.assertEqual(res.details["mismatches"][0]["client"], "codex")

    def test_save_analysis_preserves_merged_features_when_later_page_fails_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            part = Path(tmp) / "partial_part.SLDPRT"
            part.write_bytes(b"dummy")

            def fake_call_raw(tool, params):
                if tool == "open_document":
                    return {"status": "COMPLETED", "cadState": {"activeDocument": "partial_part.SLDPRT", "activeDocumentPath": str(part)}}
                if tool == "verify_state":
                    return {"status": "COMPLETED", "cadState": {"activeDocument": "partial_part.SLDPRT", "activeDocumentPath": str(part), "activeSketch": None}}
                if tool == "analyze_model":
                    at = params["analysis_type"]
                    if at == "features":
                        if params.get("offset", 0) == 0:
                            payload = {"feature_count": 2, "total_features": 4, "has_more": True, "features": [{"name": "F1"}, {"name": "F2"}], "equations": ["D1=1"]}
                            return {"status": "COMPLETED", "cadState": {"features": [json.dumps(payload)]}}
                        return {"status": "COMPLETED", "cadState": {"features": ["TRUNCATED_NON_JSON"]}}
                    if at == "mass_properties":
                        return {"status": "COMPLETED", "cadState": {"features": ["volume=1e-5", "surface_area=0.01", "cx=0", "cy=0", "cz=0"]}}
                    if at == "geometry":
                        return {"status": "COMPLETED", "cadState": {"features": ["bodies=1", "faces=6", "edges=12", "vertices=8"]}}
                raise AssertionError(f"unexpected {tool}")

            with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw):
                out = server.save_analysis(str(part))
            self.assertIn("COMPLETED", out)
            art = json.loads((Path(tmp) / ".solidpilot" / "partial_part.SLDPRT.analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(len(art["recipe"]["features"]["features"]), 2)
            self.assertEqual(art["recipe"]["features"]["raw_failed_page"], ["TRUNCATED_NON_JSON"])


if __name__ == "__main__":
    unittest.main()
