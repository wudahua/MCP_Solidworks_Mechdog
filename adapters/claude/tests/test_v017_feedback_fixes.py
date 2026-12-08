"""Offline MCP-surface tests for v0.1.7 SW2026 acceptance feedback fixes.

Covers:
  - Stage 4 MCP exposure: compute_cost_report, build_drawing_evidence,
    validate_drawing_evidence, build_run_record, compare_replay_runs
  - Stage 2 UX: capture_reference_evidence clean JSON + evidence_path,
    build_reference_request -> resolve_durable_reference roundtrip (string & file path)
  - Capability registry mcp_surface / mcp_tools & UNBOUND docstring clarity
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
import server  # noqa: E402


def _make_sample_r8_evidence(path_value: str = r"C:\tmp\box.SLDPRT") -> dict:
    faces = [
        {
            "i": 0,
            "kind": "plane",
            "errors": [],
            "owner": {"name": "Boss-Extrude1", "type": "Extrusion"},
            "point": [0.0, 0.02, 0.0],
            "normal": [0.0, 1.0, 0.0],
            "area": 0.0048,
            "adjacent_indices": [1],
            "adjacent_normals": [[1.0, 0.0, 0.0]],
        },
        {
            "i": 1,
            "kind": "plane",
            "errors": [],
            "owner": {"name": "Boss-Extrude1", "type": "Extrusion"},
            "point": [0.04, 0.01, 0.0],
            "normal": [1.0, 0.0, 0.0],
            "area": 0.0012,
            "adjacent_indices": [0],
            "adjacent_normals": [[0.0, 1.0, 0.0]],
        },
    ]
    raw_faces = [
        {"i": 0, "planar": True, "area": 0.0048, "normal": [0.0, 1.0, 0.0], "point": [0.0, 0.02, 0.0]},
        {"i": 1, "planar": True, "area": 0.0012, "normal": [1.0, 0.0, 0.0], "point": [0.04, 0.01, 0.0]},
    ]
    snapshot_payload = json.dumps({"faces": faces, "edges": []}, ensure_ascii=False, separators=(",", ":"))
    snap_sha = hashlib.sha256(snapshot_payload.encode("utf-8")).hexdigest()
    src_sha = hashlib.sha256(b"dummy-part-bytes").hexdigest()
    return {
        "schema_version": "r8-evidence/1",
        "complete": True,
        "field_status": "extracted",
        "provenance_scope": "current_face_owner; edge_adjacent_owner_pair",
        "binding": {
            "server_instance": "srv-1",
            "document_id": "doc-1",
            "configuration": "Default",
            "title": "box.SLDPRT",
            "solidworks_version": "34.0.0",
            "path": path_value,
            "state_version": 3,
            "update_stamp": 7,
            "snapshot_sha256": snap_sha,
            "source_sha256": src_sha,
            "units": "m",
            "coordinate_system": "model",
        },
        "snapshot_payload": snapshot_payload,
        "face_count": 2,
        "edge_count": 0,
        "faces": faces,
        "edges": [],
        "raw_faces": raw_faces,
        "raw_edges": [],
    }


class V017FeedbackFixesTests(unittest.TestCase):
    def test_stage4_cost_report_mcp_tool(self):
        runs = [
            {
                "run_id": "r1",
                "verified": True,
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "duration_s": 10.0,
                "ai_calls": 2,
                "exec_ops": 5,
                "repair_rounds": 0,
            },
            {
                "run_id": "r2",
                "verified": False,
                "prompt_tokens": 2000,
                "completion_tokens": 500,
                "duration_s": 20.0,
                "ai_calls": 3,
                "exec_ops": 5,
                "repair_rounds": 2,
            },
        ]
        out = json.loads(server.compute_cost_report(json.dumps(runs)))
        self.assertEqual(out["schema_version"], "mechdog-cost/1")
        self.assertEqual(out["verified_count"], 1)
        self.assertEqual(out["failed_or_unverified_runs"], 1)
        # Failed run enters numerator -> total_tokens = 4000 / 1 verified = 4000.
        self.assertEqual(out["cost_per_verified_model"]["total_tokens"], 4000.0)

        with self.assertRaises(ToolError):
            server.compute_cost_report("{not valid json")

    def test_stage4_drawing_evidence_and_validation_mcp_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            dxf = os.path.join(tmp, "sample.dxf")
            with open(dxf, "w", encoding="utf-8") as fh:
                fh.write("0\nSECTION\n2\nEOF\n")
            ev_path = os.path.join(tmp, "drawing_evidence.json")
            raw_analysis = {
                "units": "mm",
                "dimlfac": 1.0,
                "views": [{"name": "Front"}, {"name": "Top"}],
                "dimensions": [{"value": 40.0}, {"value": 20.0}],
                "notes": ["MAT: 6061-T6", "ALL FILLETS R2"],
                "title_block": {"part_no": "P-001"},
            }
            ev = json.loads(
                server.build_drawing_evidence(
                    source_path=dxf,
                    raw_analysis_json=json.dumps(raw_analysis),
                    evidence_path=ev_path,
                )
            )
            self.assertEqual(ev["schema_version"], "mechdog-drawing-evidence/1")
            self.assertTrue(os.path.isfile(ev_path))

            # Validate directly from saved file path.
            expected = {
                "view_count": 2,
                "required_dimensions": [40.0, 20.0],
                "required_notes": ["6061-T6"],
            }
            val = json.loads(
                server.validate_drawing_evidence(
                    evidence_json=ev_path,
                    expected_spec_json=json.dumps(expected),
                )
            )
            self.assertEqual(val["verdict"], "PASS")

            # Tampered analysis fails snapshot_sha256 check.
            ev["analysis"]["views"].append({"name": "Tampered"})
            tampered = json.loads(
                server.validate_drawing_evidence(
                    evidence_json=json.dumps(ev),
                    expected_spec_json=json.dumps(expected),
                )
            )
            self.assertEqual(tampered["verdict"], "FAIL")

    def test_stage4_replay_record_and_compare_mcp_tools(self):
        graph = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": []}
        ops = [{"tool": "submit_feature_graph", "status": "COMPLETED"}]
        readback = {"volume_m3": 1.5e-5}

        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "run1.json")
            p2 = os.path.join(tmp, "run2.json")
            r1 = json.loads(
                server.build_run_record(
                    run_id="run-1",
                    graph_json=json.dumps(graph),
                    operations_json=json.dumps(ops),
                    validation_report_json="",
                    measured_readback_json=json.dumps(readback),
                    record_path=p1,
                )
            )
            r2 = json.loads(
                server.build_run_record(
                    run_id="run-2",
                    graph_json=json.dumps(graph),
                    operations_json=json.dumps(ops),
                    validation_report_json="",
                    measured_readback_json=json.dumps(readback),
                    record_path=p2,
                )
            )
            self.assertFalse(r1["engineering_verified"])
            self.assertEqual(r2["validation_verdict"], "UNKNOWN")

            # Identical runs with UNKNOWN verdict => replay_consistent=True, engineering_verified=False.
            cmp_unk = json.loads(server.compare_replay_runs(json.dumps([p1, p2])))
            self.assertTrue(cmp_unk["replay_consistent"])
            self.assertFalse(cmp_unk["engineering_verified"])

            # With PASS validation => engineering_verified=True.
            r1_pass = json.loads(
                server.build_run_record(
                    run_id="run-1p",
                    graph_json=json.dumps(graph),
                    operations_json=json.dumps(ops),
                    validation_report_json=json.dumps({"verdict": "PASS"}),
                    measured_readback_json=json.dumps(readback),
                )
            )
            r2_pass = json.loads(
                server.build_run_record(
                    run_id="run-2p",
                    graph_json=json.dumps(graph),
                    operations_json=json.dumps(ops),
                    validation_report_json=json.dumps({"verdict": "PASS"}),
                    measured_readback_json=json.dumps(readback),
                )
            )
            cmp_ok = json.loads(server.compare_replay_runs(json.dumps([r1_pass, r2_pass])))
            self.assertTrue(cmp_ok["replay_consistent"])
            self.assertTrue(cmp_ok["engineering_verified"])

    def test_stage2_capture_clean_json_build_request_and_resolve_roundtrip(self):
        ev = _make_sample_r8_evidence()
        mock_raw = {
            "status": "COMPLETED",
            "cadState": {"features": [json.dumps(ev, ensure_ascii=False)]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = os.path.join(tmp, "ref_ev.json")
            with patch.object(server, "_call_raw", return_value=mock_raw):
                captured_text = server.capture_reference_evidence(evidence_path=ev_path)
            # Directly json.loads-parseable (no Python repr wrapper!).
            captured = json.loads(captured_text)
            self.assertEqual(captured["schema_version"], "r8-evidence/1")
            self.assertTrue(os.path.isfile(ev_path))

            # Build request directly from saved evidence file and resolve.
            req_text = server.build_reference_request(
                evidence_json=ev_path,
                entity_kind="face",
                source_index=0,
                role="sketch_plane",
            )
            req = json.loads(req_text)
            self.assertEqual(req["schema_version"], "r8-request/1")

            resolved = json.loads(
                server.resolve_durable_reference(
                    request_json=req_text,
                    current_evidence_json=ev_path,
                )
            )
            self.assertEqual(resolved["status"], "RESOLVED")
            self.assertEqual(resolved["selected"], {"entity_kind": "face", "index": 0})
            self.assertEqual(resolved["score"], 1.0)
            self.assertIsNotNone(resolved["reference_guard"])

        # Unsaved evidence (empty binding.path) fails cleanly with ToolError.
        unsaved_ev = _make_sample_r8_evidence(path_value="")
        with self.assertRaises(ToolError):
            server.build_reference_request(json.dumps(unsaved_ev), "face", 0)

    def test_capability_registry_exposes_mcp_surface_and_unbound_doc(self):
        reg = json.loads(server.get_capability_registry())
        self.assertEqual(reg["drift_status"], "UNBOUND")
        for cap in reg["capabilities"]:
            self.assertIn("mcp_surface", cap)
            self.assertIn("mcp_tools", cap)
        tool_obj = server.mcp._tool_manager.get_tool("get_capability_registry")
        self.assertIn("UNBOUND", tool_obj.description)


if __name__ == "__main__":
    unittest.main()
