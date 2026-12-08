"""Offline positive & counterexample tests for Stage 4 supporting capabilities."""
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PLANNER_DIR = os.path.join(_REPO_ROOT, "cad-planner")
for _p in (_ADAPTER_DIR, _PLANNER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from capability.registry import STAGE_ORDER, build_capability_registry  # noqa: E402
from context.engine import compile_context  # noqa: E402
from cost.engine import compute_cost_report  # noqa: E402
from drawing.evidence import validate_drawing_evidence, wrap_drawing_evidence  # noqa: E402
from replay.record import build_run_record, compare_replay_runs  # noqa: E402


class Stage4SupportingTests(unittest.TestCase):
    def test_capability_registry_clean_and_drift_detection(self):
        reg = build_capability_registry(_REPO_ROOT)
        self.assertEqual(tuple(reg["stage_order"]), STAGE_ORDER)
        self.assertEqual(reg["missing_files"], [])
        self.assertEqual(reg["drift_status"], "UNBOUND")

        # Matching baseline -> CLEAN
        clean = build_capability_registry(_REPO_ROOT, baseline_fingerprints=reg["stage_fingerprints"])
        self.assertEqual(clean["drift_status"], "CLEAN")
        self.assertEqual(clean["drifted_files"], [])

        # Altered source fingerprint -> DRIFT
        drifted_base = copy.deepcopy(reg["stage_fingerprints"])
        drifted_base["validate"]["cad-planner/validation/engine.py"] = "0" * 64
        drifted = build_capability_registry(_REPO_ROOT, baseline_fingerprints=drifted_base)
        self.assertEqual(drifted["drift_status"], "DRIFT")
        self.assertEqual(len(drifted["drifted_files"]), 1)

        # MCP tool roundtrip & error guard
        mcp_out = json.loads(server.get_capability_registry(json.dumps(reg["stage_fingerprints"])))
        self.assertEqual(mcp_out["drift_status"], "CLEAN")
        with self.assertRaises(ToolError):
            server.get_capability_registry("{bad-json")

    def test_evidence_aware_context_preserves_invariants_across_levels(self):
        artifact = {
            "identity": {"source_path": r"C:\tmp\p.SLDPRT", "source_hash": "sha256:" + "a" * 64},
            "document_type": "part",
            "recipe": {
                "features": {
                    "features": [
                        {"name": "Front Plane", "type": "RefPlane"},
                        {"name": "Sketch1", "type": "ProfileFeature"},
                        {"name": "Boss1", "type": "ExtruThin", "extrude": {"depth": 0.01, "reversed": True, "thin": True, "thin_thickness": 0.002}},
                    ]
                },
                "mass_properties": {"volume_m3": 1e-6, "surface_area_m2": 0.001, "cg": {"x": 0, "y": 0, "z": -0.005}},
                "geometry": {"bodies": 1, "faces": 6, "edges": 12, "vertices": 8},
                "bbox": {"dx": 0.04, "dy": 0.002, "dz": 0.01},
            },
            "evidence": {
                "snapshot_sha256": "b" * 64,
                "server_instance": "srv-1",
                "solidworks_version": "32.4.0",
                "document": {"title": "p.SLDPRT", "configuration": "Default"},
                "operations": {"verify_state": {"operation_id": "op-1"}},
                "field_status": {"bounding_box": "EXTRACTED", "material": "NOT_EXTRACTED"},
            },
            "parameters": [{"name": "D1", "value": 0.01}],
            "ir": {"ir_schema_version": "0.8.0-mechdog-draft", "graph": {"nodes": [{"id": "n1"}]}},
        }

        l0 = compile_context(artifact, level="L0")
        l1 = compile_context(artifact, level="L1")
        l2 = compile_context(artifact, level="L2")
        l3 = compile_context(artifact, level="L3")

        # Hard invariants preserved even at L0
        for lvl in (l0, l1, l2, l3):
            self.assertEqual(lvl["units"], "SI (meters, radians)")
            self.assertEqual(lvl["provenance"]["source_hash"], "sha256:" + "a" * 64)
            self.assertEqual(lvl["provenance"]["snapshot_sha256"], "b" * 64)
            self.assertEqual(lvl["provenance"]["field_status"]["bounding_box"], "EXTRACTED")
        # Direction/reversed preserved in L1 compact features
        boss = next(f for f in l1["features_compact"] if f["name"] == "Boss1")
        self.assertTrue(boss["extrude"]["reversed"])
        self.assertNotIn("raw_artifact", l1)
        self.assertIn("operations", l2)
        self.assertIn("raw_artifact", l3)

        with tempfile.TemporaryDirectory() as tmp:
            art_path = Path(tmp) / "p.analysis.json"
            art_path.write_text(json.dumps(artifact), encoding="utf-8")
            mcp_ctx = json.loads(server.compile_evidence_context(str(art_path), level="L1"))
            self.assertEqual(mcp_ctx["level"], "L1")
        with self.assertRaises(ToolError):
            server.compile_evidence_context(r"C:\nonexistent\missing.analysis.json")

    def test_cost_metering_includes_failures_in_numerator_and_keeps_missing_unknown(self):
        runs = [
            {"run_id": "r1", "verified": True, "prompt_tokens": 1000, "completion_tokens": 500, "duration_s": 10.0, "ai_calls": 1, "exec_ops": 5, "repair_rounds": 0},
            {"run_id": "r2", "verified": False, "prompt_tokens": 2000, "completion_tokens": 1000, "duration_s": 20.0, "ai_calls": 2, "exec_ops": 8, "repair_rounds": 2},
        ]
        rep = compute_cost_report(runs)
        self.assertEqual(rep["verified_count"], 1)
        self.assertEqual(rep["failed_or_unverified_runs"], 1)
        # Failed run enters numerator! (1500 + 3000) / 1 = 4500 tokens per verified model
        self.assertEqual(rep["totals"]["total_tokens"], 4500.0)
        self.assertEqual(rep["cost_per_verified_model"]["total_tokens"], 4500.0)
        self.assertEqual(rep["cost_per_verified_model"]["repair_rounds"], 2.0)

        # Missing token data -> UNKNOWN (never 0), while known_subtotal is retained
        runs_missing = copy.deepcopy(runs)
        runs_missing[1]["prompt_tokens"] = None
        rep_m = compute_cost_report(runs_missing)
        self.assertEqual(rep_m["totals"]["prompt_tokens"], "UNKNOWN")
        self.assertEqual(rep_m["totals"]["total_tokens"], "UNKNOWN")
        self.assertEqual(rep_m["cost_per_verified_model"]["total_tokens"], "UNKNOWN")
        self.assertEqual(rep_m["known_subtotals"]["prompt_tokens"], 1000.0)

        # Zero verified runs -> unit costs UNKNOWN
        rep_zero = compute_cost_report([runs[1]])
        self.assertEqual(rep_zero["verified_count"], 0)
        self.assertEqual(rep_zero["cost_per_verified_model"]["total_tokens"], "UNKNOWN")

    def test_drawing_evidence_wrapping_and_independent_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            dxf = Path(tmp) / "part.dxf"
            dxf.write_text("0\nSECTION\n2\nEOF\n", encoding="utf-8")
            raw = {
                "units": "mm",
                "dimlfac": 1.0,
                "views": [{"name": "front"}, {"name": "top"}],
                "dimensions": [{"value": 40.0}, {"value": 30.0}, {"value": 25.0}],
                "notes": ["MATERIAL: 6061-T6", "ALL FILLETS R2"],
            }
            ev = wrap_drawing_evidence(str(dxf), raw)
            self.assertEqual(ev["field_status"]["views"], "EXTRACTED")
            self.assertEqual(ev["field_status"]["dimensions"], "EXTRACTED")

            spec = {"source_sha256": ev["source"]["sha256"], "view_count": 2, "required_dimensions": [40.0, 25.0], "required_notes": ["6061-T6"]}
            self.assertEqual(validate_drawing_evidence(ev, spec)["verdict"], "PASS")

            # Tampered analysis payload -> FAIL
            tampered = copy.deepcopy(ev)
            tampered["analysis"]["dimensions"][0]["value"] = 99.0
            self.assertEqual(validate_drawing_evidence(tampered, spec)["verdict"], "FAIL")

            # Missing dimensions -> UNKNOWN
            missing = copy.deepcopy(ev)
            missing["analysis"]["dimensions"] = None
            missing["snapshot_sha256"] = validate_drawing_evidence(missing, {})["metrics"][0]["actual"]
            # Re-wrap cleanly with dimensions=None
            ev_missing = wrap_drawing_evidence(str(dxf), {"views": [{"name": "front"}], "dimensions": None, "notes": []})
            self.assertEqual(validate_drawing_evidence(ev_missing, {"required_dimensions": [40.0]})["verdict"], "UNKNOWN")

    def test_replay_three_identical_unknown_runs_are_not_engineering_verified(self):
        g = {"schema_version": "0.8.0-mechdog-draft", "units": "meters", "nodes": [{"id": "n1"}]}
        ops = [{"tool": "open_new_part", "status": "COMPLETED"}]
        readback = {"volume_m3": 3e-5, "bodies": 1}

        unknown_runs = [
            build_run_record(f"r{i}", g, ops, {"verdict": "UNKNOWN"}, server_version="0.1.5.dev0", measured_readback=readback)
            for i in range(3)
        ]
        cmp_unk = compare_replay_runs(unknown_runs)
        self.assertTrue(cmp_unk["replay_consistent"])
        self.assertFalse(cmp_unk["engineering_verified"])

        verified_runs = [
            build_run_record(f"v{i}", g, ops, {"verdict": "PASS"}, server_version="0.1.5.dev0", measured_readback=readback)
            for i in range(3)
        ]
        cmp_ok = compare_replay_runs(verified_runs)
        self.assertTrue(cmp_ok["replay_consistent"])
        self.assertTrue(cmp_ok["engineering_verified"])


if __name__ == "__main__":
    unittest.main()
