"""v0.35.5 unit tests covering SW2026 Watering Can feedback fixes (P1-P4, P6-P7)."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
ADAPTER_DIR = REPO / "adapters" / "claude"
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

from adapters.claude import crosscad_package  # noqa: E402
import server  # noqa: E402


class TestV0355Sw2026WateringCanFixes(unittest.TestCase):
    def test_p3_crosscad_package_manifest_ir_schema_and_generator_version(self):
        repo_ver = (REPO / "VERSION").read_text(encoding="utf-8").strip()
        box_ir = {
            "units": "meters",
            "nodes": [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.04, "height": 0.02}],
        }
        asm_ir = {
            "units": "meters",
            "document_type": "assembly",
            "nodes": [
                {
                    "id": "c1",
                    "type": "component",
                    "source": {"part_key": "part_a", "path": r"C:\tmp\part_a.SLDPRT"},
                    "fixed": True,
                    "transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1],
                }
            ],
        }
        for prof in ("1.0", "1.2", "1.3", "1.4"):
            with self.subTest(profile=prof):
                with tempfile.TemporaryDirectory() as td:
                    res = crosscad_package.export_crosscad_package(
                        td,
                        parts=[{"source_name": "part_a.SLDPRT", "part_key": "part_a", "ir": box_ir}],
                        assemblies=[{"source_name": "asm_a.SLDASM", "part_key": "asm_a", "ir": asm_ir}],
                        profile=prof,
                        strict_profile=(prof != "1.0"),
                    )
                    self.assertEqual(res["status"], "EXPORTED")
                    manifest = json.loads((pathlib.Path(td) / "manifest.json").read_text(encoding="utf-8"))
                    compat = json.loads((pathlib.Path(td) / "compatibility.json").read_text(encoding="utf-8"))
                    self.assertEqual(manifest["schema_version"], f"crosscad-ir/{prof}")
                    self.assertEqual(manifest["entry"], "assemblies/asm_a.ir.json")
                    self.assertEqual(compat["generator"], f"MCP_Solidworks_Mechdog/{repo_ver}")
                    asm_out = json.loads((pathlib.Path(td) / "assemblies" / "asm_a.ir.json").read_text(encoding="utf-8"))
                    self.assertEqual(asm_out["schema_version"], f"crosscad-ir/{prof}")
                    self.assertEqual(crosscad_package.verify_crosscad_package(td), [])

    def _run_save_analysis(self, tmp: str, features_payload: dict, mass_lines: list[str]) -> dict:
        src = pathlib.Path(tmp) / "sample.SLDPRT"
        src.write_bytes(b"fake-sldprt-bytes")

        def fake_call_raw(tool_name: str, params: dict):
            if tool_name == "open_document":
                return {"status": "COMPLETED", "cadState": {"activeDocument": "sample.SLDPRT"}}
            if tool_name == "verify_state":
                return {
                    "status": "COMPLETED",
                    "operationId": "op-vs",
                    "stateVersion": 1,
                    "server_instance": "srv-1",
                    "cadState": {
                        "activeDocument": "sample.SLDPRT",
                        "activeDocumentPath": str(src),
                        "activeConfiguration": "Default",
                        "solidworks_version": "34.0.0",
                        "is_dirty": False,
                        "update_stamp": 1,
                    },
                }
            if tool_name == "analyze_model":
                at = params.get("analysis_type")
                if at == "features":
                    return {
                        "status": "COMPLETED",
                        "operationId": "op-feat",
                        "stateVersion": 1,
                        "cadState": {"features": [json.dumps(features_payload)]},
                    }
                if at == "geometry":
                    return {
                        "status": "COMPLETED",
                        "operationId": "op-geo",
                        "stateVersion": 1,
                        "cadState": {
                            "features": [
                                "bodies=1",
                                "faces=6",
                                "bbox_min_x=0.0",
                                "bbox_min_y=0.0",
                                "bbox_min_z=0.0",
                                "bbox_max_x=0.04",
                                "bbox_max_y=0.04",
                                "bbox_max_z=0.02",
                                "bbox_dx=0.04",
                                "bbox_dy=0.04",
                                "bbox_dz=0.02",
                            ]
                        },
                    }
                if at == "mass_properties":
                    return {
                        "status": "COMPLETED",
                        "operationId": "op-mp",
                        "stateVersion": 1,
                        "cadState": {"features": mass_lines},
                    }
            raise AssertionError(f"Unexpected call: {tool_name} {params}")

        with mock.patch.object(server, "_call_raw", side_effect=fake_call_raw):
            server.save_analysis(str(src))
        out_path = pathlib.Path(tmp) / ".mechdog" / "sample.SLDPRT.analysis.json"
        return json.loads(out_path.read_text(encoding="utf-8"))

    def test_p4_save_analysis_equations_and_material_readback(self):
        with tempfile.TemporaryDirectory() as td:
            # 1) Authoritative material_name + material_database + equations
            eqs = [{"equation": '"L"=40mm', "value": 40.0, "global": True}]
            art = self._run_save_analysis(
                td,
                {
                    "features": [{"name": "Material <未指定>", "type": "MaterialFolder"}],
                    "equations": eqs,
                    "has_more": False,
                },
                [
                    "volume=3.2e-5",
                    "surface_area=0.0064",
                    "cx=0.02",
                    "cy=0.02",
                    "cz=0.01",
                    "density=2700",
                    "material_assigned=true",
                    "material_name=6061 Alloy",
                    "material_database=solidworks materials",
                ],
            )
            self.assertEqual(art["recipe"]["equations"], eqs)
            self.assertEqual(art["evidence"]["field_status"]["equations"], "EXTRACTED")
            self.assertEqual(art["recipe"]["material"]["name"], "6061 Alloy")
            self.assertEqual(art["recipe"]["material"]["database"], "solidworks materials")
            self.assertTrue(art["recipe"]["material"]["assigned"])
            self.assertEqual(art["recipe"]["material"]["source"], "GetMaterialPropertyName2+mass_properties")
            self.assertFalse(any("material/equations extraction pending refinement" in n for n in art["notes"]))

            # 2) Fallback to MaterialFolder when mass_properties lacks material_name
            art_fb = self._run_save_analysis(
                td,
                {
                    "features": [{"name": "ABS", "type": "MaterialFolder"}],
                    "equations": [],
                    "has_more": False,
                },
                ["volume=1e-5", "surface_area=0.002", "cx=0.0", "cy=0.0", "cz=0.0", "density=1020"],
            )
            self.assertEqual(art_fb["recipe"]["material"]["name"], "ABS")
            self.assertTrue(art_fb["recipe"]["material"]["assigned"])
            self.assertEqual(art_fb["recipe"]["material"]["source"], "MaterialFolder+mass_properties")

            # 3) Unassigned material keeps assigned=False and name=None
            art_un = self._run_save_analysis(
                td,
                {
                    "features": [{"name": "<not specified>", "type": "MaterialFolder"}],
                    "equations": [],
                    "has_more": False,
                },
                [
                    "volume=1e-5",
                    "surface_area=0.002",
                    "cx=0.0",
                    "cy=0.0",
                    "cz=0.0",
                    "density=1000",
                    "material_assigned=false",
                ],
            )
            self.assertIsNone(art_un["recipe"]["material"]["name"])
            self.assertFalse(art_un["recipe"]["material"]["assigned"])
            self.assertEqual(art_un["recipe"]["material"]["source"], "mass_properties_density")

    def test_p1_rebuild_from_ir_allow_partial_contract(self):
        partial_graph = {
            "schema_version": "crosscad-ir/1.0",
            "document_type": "part",
            "units": "meters",
            "nodes": [{"id": "n1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.01}],
        }
        artifact = {
            "identity": {"source_path": "", "source_hash": ""},
            "ir": {
                "graph": None,
                "verification": {
                    "status": "failed",
                    "detail": {
                        "reason": "VOCABULARY_GAP",
                        "missing": ["Fill Pattern1 (APattern): unsupported"],
                        "partial_skeleton": {"gaps": [{"source_feature": "Fill Pattern1", "source_type": "APattern"}]},
                        "partial_graph": partial_graph,
                    },
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            apath = pathlib.Path(td) / "part.analysis.json"
            apath.write_text(json.dumps(artifact), encoding="utf-8")

            # Default strictly fails closed and hints allow_partial=True
            with self.assertRaises(server.ToolError) as ctx:
                server.rebuild_from_ir(str(apath))
            self.assertIn("NO_IR_GRAPH", str(ctx.exception))
            self.assertIn("allow_partial=True", str(ctx.exception))

            # Explicit allow_partial=True still respects allow_unverified=False
            with self.assertRaises(server.ToolError) as ctx2:
                server.rebuild_from_ir(str(apath), allow_partial=True, allow_unverified=False)
            self.assertIn("UNVERIFIED_IR_BLOCKED", str(ctx2.exception))

            # Explicit allow_partial=True executes validated partial_graph with warning & gap count
            with mock.patch.object(server, "_run_graph", return_value=("COMPLETED 1/1", True, 2)) as run_mock:
                out = server.rebuild_from_ir(str(apath), allow_partial=True)
            self.assertTrue(run_mock.called)
            self.assertEqual(out.count("WARNING=PARTIAL_GRAPH_EXECUTED"), 1)
            self.assertIn("partial_gaps=1", out)
            self.assertIn("partial_reason=VOCABULARY_GAP", out)

    def test_csharp_source_guards_for_p1_p2_p6_p7(self):
        analyze_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Analyze.cs"
        ).read_text(encoding="utf-8")
        self.assertIn('else if (type == "APattern")', analyze_src)
        self.assertIn("IFillPatternFeatureData", analyze_src)
        self.assertIn('fj["fill_pattern"] = fpj;', analyze_src)
        self.assertIn('lj0["face_surface_types"] = surfTypes;', analyze_src)
        self.assertIn('lj0["surface_area_m2"] = R6(totalLoftArea);', analyze_src)
        self.assertIn("GetMaterialPropertyName2", analyze_src)

        svc_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("ModalErrorGuardInvoke", svc_src)
        self.assertIn('Process.GetProcessesByName("SLDWORKS")', svc_src)
        self.assertIn('cls.ToString() == "#32770"', svc_src)
        self.assertIn("id == 6", svc_src)
        self.assertIn("是否保存", svc_src)

        surf_src = (
            REPO / "execution" / "solidworks" / "SolidworksExecution" / "Services" / "SolidWorksService.Surface.cs"
        ).read_text(encoding="utf-8")
        self.assertIn("ComputeFaceInteriorPoint", surf_src)
        self.assertIn('SelectByID2(\n                                                "", "SURFACEBODY", interiorPt[0], interiorPt[1], interiorPt[2], true, 2, null, 0)', surf_src)
        self.assertIn("PostTrimSurface fallback1b", surf_src)
        self.assertIn("ModalErrorGuardInvoke", surf_src)


if __name__ == "__main__":
    unittest.main()
