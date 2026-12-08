"""Offline positive & counterexample tests for Stage 1 (Evidence, bbox, dual-mode validation)."""
import copy
import hashlib
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PLANNER_DIR = os.path.join(_REPO_ROOT, "cad-planner")
for _p in (_ADAPTER_DIR, _PLANNER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from validation import engine as vengine  # noqa: E402

_EXEC_ROOT = Path(_REPO_ROOT) / "execution" / "solidworks" / "SolidworksExecution"


def _sample_recipe():
    bbox = {
        "min_x": -0.02, "min_y": -0.015, "min_z": 0.0,
        "max_x": 0.02, "max_y": 0.015, "max_z": 0.025,
        "dx": 0.04, "dy": 0.03, "dz": 0.025,
    }
    return {
        "features": {
            "features": [
                {"name": "Front Plane", "type": "RefPlane"},
                {"name": "Sketch1", "type": "ProfileFeature"},
                {"name": "Boss-Extrude1", "type": "Extrusion", "extrude": {"depth": 0.025}},
            ]
        },
        "mass_properties": {
            "volume_m3": 3.0e-5,
            "surface_area_m2": 0.0059,
            "cg": {"x": 0.0, "y": 0.0, "z": 0.0125},
        },
        "geometry": {
            "bodies": 1, "faces": 6, "edges": 12, "vertices": 8,
            "bounding_box": bbox,
        },
        "bbox": bbox,
        "material": None,
        "equations": [],
    }


def _sample_source_artifact(source_path: str = r"C:\tmp\src.SLDPRT", source_sha: str = "a" * 64):
    recipe = _sample_recipe()
    return {
        "identity": {
            "source_path": source_path,
            "source_hash": "sha256:" + source_sha,
        },
        "document_type": "part",
        "recipe": recipe,
        "evidence": {
            "schema_version": "1.0.0-mechdog",
            "server_instance": "srv-1",
            "document": {"title": "src.SLDPRT", "path": source_path, "configuration": "Default"},
            "snapshot_sha256": vengine.canonical_snapshot_sha256(recipe),
        },
    }


def _sample_actual_evidence(title: str = "RebuildPart1", path: str = ""):
    recipe = _sample_recipe()
    return {
        "server_instance": "srv-1",
        "document": {"title": title, "path": path, "configuration": "Default"},
        "operations": {
            "verify_state": {"operation_id": "op-1", "server_instance": "srv-1"},
            "geometry": {"operation_id": "op-2", "server_instance": "srv-1"},
            "mass_properties": {"operation_id": "op-3", "server_instance": "srv-1"},
            "features": {"operation_id": "op-4", "server_instance": "srv-1"},
        },
        "geometry": copy.deepcopy(recipe["geometry"]),
        "mass_properties": copy.deepcopy(recipe["mass_properties"]),
        "features": copy.deepcopy(recipe["features"]),
    }


class Stage1ValidationTests(unittest.TestCase):
    def test_csharp_bbox_and_cadstate_evidence_contracts(self):
        analyze = (_EXEC_ROOT / "Services" / "SolidWorksService.Analyze.cs").read_text(encoding="utf-8")
        self.assertIn("TryReadBoundingBox", analyze)
        self.assertIn("GetBodyBox()", analyze)
        self.assertIn('s["body_count"] = bodyCount;', analyze)
        self.assertIn('s["bounding_box"] = new JObject', analyze)
        self.assertIn("bbox_min_x=", analyze)
        cad = (_EXEC_ROOT / "Models" / "CadState.cs").read_text(encoding="utf-8")
        for field in ("ActiveConfiguration", "IsDirty", "SolidWorksVersion", "UpdateStamp"):
            self.assertIn(field, cad)

    def test_mode_a_positive_roundtrip_passes(self):
        report = vengine.validate_roundtrip_evidence(_sample_source_artifact(), _sample_actual_evidence())
        self.assertEqual(report["mode"], "roundtrip")
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["summary"]["required_fail"], 0)
        self.assertEqual(report["summary"]["required_unknown"], 0)

    def test_counterexample_1_same_volume_area_but_wrong_orientation_or_position_fails(self):
        actual = _sample_actual_evidence()
        # Same volume/area/topology, but extruded along -Z instead of +Z
        actual["mass_properties"]["cg"]["z"] = -0.0125
        actual["geometry"]["bounding_box"]["min_z"] = -0.025
        actual["geometry"]["bounding_box"]["max_z"] = 0.0
        report = vengine.validate_roundtrip_evidence(_sample_source_artifact(), actual)
        self.assertEqual(report["verdict"], "FAIL")
        failed = {m["metric"] for m in report["metrics"] if m["status"] == "FAIL"}
        self.assertIn("mass.cg.z", failed)
        self.assertIn("bbox.min_z", failed)
        self.assertIn("bbox.max_z", failed)

    def test_counterexample_2_same_topology_but_wrong_feature_param_fails(self):
        actual = _sample_actual_evidence()
        actual["features"]["features"][2]["extrude"]["depth"] = 0.030
        report = vengine.validate_roundtrip_evidence(_sample_source_artifact(), actual)
        self.assertEqual(report["verdict"], "FAIL")
        failed = {m["metric"] for m in report["metrics"] if m["status"] == "FAIL"}
        self.assertIn("feature[0].extrude.depth", failed)

    def test_counterexample_3_single_bbox_axis_out_of_tolerance_fails(self):
        actual = _sample_actual_evidence()
        actual["geometry"]["bounding_box"]["dx"] = 0.041
        report = vengine.validate_roundtrip_evidence(_sample_source_artifact(), actual)
        self.assertEqual(report["verdict"], "FAIL")
        failed = {m["metric"] for m in report["metrics"] if m["status"] == "FAIL"}
        self.assertIn("bbox.dx", failed)

    def test_counterexample_4_missing_required_readings_yield_unknown_never_pass(self):
        actual = _sample_actual_evidence()
        actual["mass_properties"]["surface_area_m2"] = None
        actual["geometry"]["bounding_box"] = None
        report = vengine.validate_roundtrip_evidence(_sample_source_artifact(), actual)
        self.assertEqual(report["verdict"], "UNKNOWN")
        unknown = {m["metric"] for m in report["metrics"] if m["status"] == "UNKNOWN"}
        self.assertIn("mass.surface_area_m2", unknown)
        self.assertIn("bbox.dx", unknown)

    def test_counterexample_5_nan_inf_wrong_type_and_duplicate_features_rejected(self):
        actual = _sample_actual_evidence()
        actual["mass_properties"]["volume_m3"] = float("nan")
        actual["mass_properties"]["surface_area_m2"] = float("inf")
        actual["geometry"]["faces"] = "6"  # wrong type
        actual["features"]["features"].append({"name": "Boss-Extrude1", "type": "Extrusion"})  # duplicate name
        report = vengine.validate_roundtrip_evidence(_sample_source_artifact(), actual)
        self.assertEqual(report["verdict"], "FAIL")
        failed = {m["metric"] for m in report["metrics"] if m["status"] == "FAIL"}
        self.assertTrue({"mass.volume_m3", "mass.surface_area_m2", "topology.faces", "feature_records_unique"}.issubset(failed))

    def test_counterexample_6_provenance_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_file = Path(tmp) / "src.SLDPRT"
            src_file.write_bytes(b"actual-bytes")
            art = _sample_source_artifact(str(src_file), source_sha=hashlib.sha256(b"different").hexdigest())
            art["evidence"]["snapshot_sha256"] = "0" * 64  # tampered snapshot
            actual = _sample_actual_evidence(path=str(src_file))  # self-comparison!
            actual["document"]["configuration"] = "OtherConfig"
            actual["operations"]["features"]["server_instance"] = "srv-OTHER"
            report = vengine.validate_roundtrip_evidence(art, actual, verify_source_file=True)
            self.assertEqual(report["verdict"], "FAIL")
            failed = {m["metric"] for m in report["metrics"] if m["status"] == "FAIL"}
            self.assertTrue({
                "distinct_document",
                "server_instance_consistent",
                "source_snapshot_sha256",
                "source_file_sha256",
                "configuration_match",
            }.issubset(failed))

    def test_counterexample_7_fail_and_unknown_coexisting_never_hides_fail(self):
        actual = _sample_actual_evidence()
        actual["mass_properties"]["volume_m3"] = 9.0e-5  # known FAIL
        actual["mass_properties"]["surface_area_m2"] = None  # UNKNOWN
        actual["operations"]["geometry"]["operation_id"] = None  # UNKNOWN
        report = vengine.validate_roundtrip_evidence(_sample_source_artifact(), actual)
        self.assertEqual(report["verdict"], "FAIL")
        self.assertGreater(report["summary"]["required_fail"], 0)
        self.assertGreater(report["summary"]["required_unknown"], 0)

    def test_mode_b_external_spec_positive_and_negative(self):
        spec = {
            "policy_version": "custom-spec/1",
            "tolerances": {"length_m": 1e-5, "bbox_m": 1e-5},
            "expected": {
                "bodies": 1,
                "faces": 6,
                "volume_m3": 3.0e-5,
                "bounding_box": {"dx": 0.04, "dy": 0.03, "dz": 0.025},
                "feature_types": ["Extrusion"],
                "sketch_dimensions": {"width": 0.04},
            },
        }
        actual = _sample_actual_evidence()
        actual["sketch_dimensions"] = {"width": 0.04}
        ok = vengine.validate_against_spec(spec, actual)
        self.assertEqual(ok["verdict"], "PASS")

        # Missing sketch dimension -> UNKNOWN
        actual_missing = _sample_actual_evidence()
        unk = vengine.validate_against_spec(spec, actual_missing)
        self.assertEqual(unk["verdict"], "UNKNOWN")

        # Wrong dimension -> FAIL
        actual_wrong = _sample_actual_evidence()
        actual_wrong["sketch_dimensions"] = {"width": 0.05}
        bad = vengine.validate_against_spec(spec, actual_wrong)
        self.assertEqual(bad["verdict"], "FAIL")

    def test_save_analysis_emits_evidence_block_and_bbox_and_tool_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "block.SLDPRT"
            src.write_bytes(b"cad-fixture-bytes")
            report_out = Path(tmp) / "val_report.json"

            def fake_call(tool, params):
                if tool == "open_document":
                    return {"status": "COMPLETED", "operationId": "op-open", "stateVersion": 1, "server_instance": "srv-A"}
                if tool == "verify_state":
                    return {
                        "status": "COMPLETED", "operationId": "op-vs", "stateVersion": 1, "server_instance": "srv-A",
                        "cadState": {
                            "activeDocument": "block.SLDPRT" if len(calls) <= 5 else "Rebuild1",
                            "activeDocumentPath": str(src) if len(calls) <= 5 else "",
                            "activeConfiguration": "Default",
                            "is_dirty": False,
                            "solidworks_version": "32.4.0",
                            "update_stamp": 42,
                        },
                    }
                if tool == "analyze_model":
                    at = params["analysis_type"]
                    if at == "features":
                        return {
                            "status": "COMPLETED", "operationId": "op-f", "stateVersion": 1, "server_instance": "srv-A",
                            "cadState": {"features": [json.dumps(_sample_recipe()["features"])]},
                        }
                    if at == "mass_properties":
                        return {
                            "status": "COMPLETED", "operationId": "op-m", "stateVersion": 1, "server_instance": "srv-A",
                            "cadState": {"features": ["volume=3e-05", "surface_area=0.0059", "cx=0", "cy=0", "cz=0.0125"]},
                        }
                    if at == "geometry":
                        return {
                            "status": "COMPLETED", "operationId": "op-g", "stateVersion": 1, "server_instance": "srv-A",
                            "cadState": {"features": [
                                "bodies=1", "faces=6", "edges=12", "vertices=8",
                                "bbox_min_x=-0.02", "bbox_min_y=-0.015", "bbox_min_z=0",
                                "bbox_max_x=0.02", "bbox_max_y=0.015", "bbox_max_z=0.025",
                                "bbox_dx=0.04", "bbox_dy=0.03", "bbox_dz=0.025",
                            ]},
                        }
                raise AssertionError(f"unexpected call: {tool} {params}")

            calls = []

            def tracking_call(tool, params):
                calls.append((tool, params))
                return fake_call(tool, params)

            with mock.patch.object(server, "_call_raw", side_effect=tracking_call):
                save_res = server.save_analysis(str(src))
                self.assertIn("COMPLETED", save_res)
                art_path = Path(tmp) / ".solidpilot" / "block.SLDPRT.analysis.json"
                art = json.loads(art_path.read_text(encoding="utf-8"))
                self.assertEqual(art["evidence"]["field_status"]["bounding_box"], "EXTRACTED")
                self.assertEqual(art["recipe"]["bbox"]["dx"], 0.04)
                self.assertEqual(art["evidence"]["document"]["configuration"], "Default")
                self.assertEqual(art["evidence"]["snapshot_sha256"], vengine.canonical_snapshot_sha256(art["recipe"]))

                val_res = server.validate_part_reconstruction(
                    source_artifact_path=str(art_path),
                    report_path=str(report_out),
                )
                self.assertIn("verdict=PASS", val_res)
                self.assertTrue(report_out.is_file())
                saved_report = json.loads(report_out.read_text(encoding="utf-8"))
                self.assertEqual(saved_report["verdict"], "PASS")

            # Mutually exclusive parameter guard
            with self.assertRaises(ToolError) as ctx:
                server.validate_part_reconstruction()
            self.assertIn("INVALID_PARAMETER", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
