"""Offline positive & counterexample tests for Stage 3 (Bounded Structured Repair Loop)."""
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
from repair import engine as rengine  # noqa: E402
from repair import session as rsession  # noqa: E402


def _thin_graph(depth=0.01, reversed_flag=False, thin_thickness=0.002):
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "nodes": [
            {
                "id": "n1",
                "type": "sketch",
                "ref": {"datum": "front", "offset": 0.0},
                "profile": [
                    {"kind": "line", "x1": -0.02, "y1": 0.0, "x2": 0.02, "y2": 0.0},
                ],
            },
            {
                "id": "n2",
                "type": "extrude",
                "sketch": "n1",
                "operation": "boss",
                "end": "blind",
                "depth": depth,
                "reversed": reversed_flag,
                "thin": True,
                "thin_type": "mid_plane",
                "thin_thickness": thin_thickness,
            },
        ],
    }


def _fail_report(metrics):
    return {
        "mode": "roundtrip",
        "verdict": "FAIL",
        "summary": {"status": "FAIL", "required_fail": sum(1 for m in metrics if m["status"] == "FAIL"), "required_unknown": 0},
        "metrics": metrics,
    }


def _pass_report():
    return {
        "mode": "roundtrip",
        "verdict": "PASS",
        "summary": {"status": "PASS", "required_fail": 0, "required_unknown": 0},
        "metrics": [{"metric": "mass.volume_m3", "status": "PASS"}],
    }


class Stage3RepairTests(unittest.TestCase):
    def test_diagnose_and_repair_depth_reversed_and_thin_thickness_converges_to_verified(self):
        wrong = _thin_graph(depth=0.015, reversed_flag=True, thin_thickness=0.003)
        original_copy = copy.deepcopy(wrong)
        initial_fail = _fail_report([
            {"metric": "feature[4].extrude.depth", "expected": 0.01, "actual": 0.015, "status": "FAIL"},
            {"metric": "feature[4].extrude.thin_thickness", "expected": 0.002, "actual": 0.003, "status": "FAIL"},
            {"metric": "mass.cg.z", "expected": 0.005, "actual": -0.0075, "status": "FAIL"},
            {"metric": "bbox.min_z", "expected": 0.0, "actual": -0.015, "status": "FAIL"},
            {"metric": "bbox.max_z", "expected": 0.01, "actual": 0.0, "status": "FAIL"},
        ])

        rebuilt_graphs = []

        def fake_rebuild(g, round_idx):
            rebuilt_graphs.append((round_idx, copy.deepcopy(g)))
            n2 = g["nodes"][1]
            if abs(n2["depth"] - 0.01) < 1e-9 and n2["reversed"] is False and abs(n2["thin_thickness"] - 0.002) < 1e-9:
                return _pass_report()
            return initial_fail

        with tempfile.TemporaryDirectory() as tmp:
            src_art = Path(tmp) / "source.analysis.json"
            src_art.write_text('{"expected": true}', encoding="utf-8")
            res = rsession.run_repair_session(
                wrong, initial_fail, "exp-sha-1", fake_rebuild, tmp,
                run_id="run-1", max_rounds=2, source_input_path=str(src_art),
            )
            self.assertEqual(res["status"], "VERIFIED")
            self.assertEqual(res["rounds_consumed"], 1)
            self.assertEqual(len(rebuilt_graphs), 1)
            # Original input graph must never be mutated in place
            self.assertEqual(wrong, original_copy)
            # Cached VERIFIED valid before mutation, revoked immediately after input bytes change
            ledger = rsession.RepairLedger(res["ledger_path"])
            patched_path = res["rounds"][0]["patched_graph_path"]
            v1 = rsession.verify_cached_verdict(ledger, res["root_lineage"], str(src_art), patched_path)
            self.assertTrue(v1["valid"])
            src_art.write_text('{"expected": "tampered"}', encoding="utf-8")
            v2 = rsession.verify_cached_verdict(ledger, res["root_lineage"], str(src_art), patched_path)
            self.assertFalse(v2["valid"])
            self.assertEqual(v2["status"], "REVOKED")

    def test_safety_gate_rejects_extra_fields_wrong_old_value_wrong_hash_and_out_of_scope(self):
        g = _thin_graph(depth=0.015)
        diag = rengine.diagnose_validation_failure(
            g,
            _fail_report([{"metric": "feature[0].extrude.depth", "expected": 0.01, "actual": 0.015, "status": "FAIL"}]),
        )
        prop = rengine.build_patch_proposal(g, diag, "exp-1")
        ok, errs = rengine.validate_patch_safety_gate(g, prop, "exp-1")
        self.assertTrue(ok, errs)

        # Extra field rejected
        p_extra = copy.deepcopy(prop)
        p_extra["sneaky"] = True
        self.assertFalse(rengine.validate_patch_safety_gate(g, p_extra, "exp-1")[0])

        # Wrong expected hash rejected
        self.assertFalse(rengine.validate_patch_safety_gate(g, prop, "exp-OTHER")[0])

        # Wrong old_value rejected
        p_old = copy.deepcopy(prop)
        p_old["changes"][0]["old_value"] = 0.999
        self.assertFalse(rengine.validate_patch_safety_gate(g, p_old, "exp-1")[0])

        # Out-of-scope field rejected
        p_field = copy.deepcopy(prop)
        p_field["changes"][0]["field"] = "operation"
        self.assertFalse(rengine.validate_patch_safety_gate(g, p_field, "exp-1")[0])

        # Negative depth rejected
        p_neg = copy.deepcopy(prop)
        p_neg["changes"][0]["new_value"] = -0.01
        self.assertFalse(rengine.validate_patch_safety_gate(g, p_neg, "exp-1")[0])

    def test_budget_persists_across_run_id_and_child_root_and_rejects_duplicates(self):
        g = _thin_graph(depth=0.015)
        fail1 = _fail_report([{"metric": "feature[0].extrude.depth", "expected": 0.012, "actual": 0.015, "status": "FAIL"}])
        fail2 = _fail_report([{"metric": "feature[0].extrude.depth", "expected": 0.010, "actual": 0.012, "status": "FAIL"}])
        fail3 = _fail_report([{"metric": "feature[0].extrude.depth", "expected": 0.008, "actual": 0.010, "status": "FAIL"}])

        calls = []

        def always_still_fail(_g, round_idx):
            calls.append(round_idx)
            return fail2 if round_idx == 1 else fail3

        with tempfile.TemporaryDirectory() as tmp:
            # Consumes 2 rounds and escalates to MANUAL_REVIEW
            r1 = rsession.run_repair_session(g, fail1, "exp-b", always_still_fail, tmp, run_id="run-A", max_rounds=2)
            self.assertEqual(r1["status"], "MANUAL_REVIEW")
            self.assertEqual(r1["rounds_consumed"], 2)
            self.assertEqual(len(calls), 2)

            # Changing run_id MUST NOT reset budget
            r2 = rsession.run_repair_session(g, fail1, "exp-b", always_still_fail, tmp, run_id="run-B", max_rounds=2)
            self.assertEqual(r2["status"], "MANUAL_REVIEW")
            self.assertEqual(r2["rounds_consumed"], 2)
            self.assertEqual(len(calls), 2)

            # Restarting from the failed child graph as root MUST NOT reset budget
            child_graph = r1["final_graph"]
            r3 = rsession.run_repair_session(child_graph, fail3, "exp-b", always_still_fail, tmp, run_id="run-C", max_rounds=2)
            self.assertEqual(r3["status"], "MANUAL_REVIEW")
            self.assertEqual(r3["rounds_consumed"], 2)
            self.assertEqual(len(calls), 2)

    def test_timeout_and_unknown_consume_budget_and_escalate_to_manual_review(self):
        g = _thin_graph(depth=0.015)
        fail1 = _fail_report([{"metric": "feature[0].extrude.depth", "expected": 0.01, "actual": 0.015, "status": "FAIL"}])

        with tempfile.TemporaryDirectory() as tmp:
            def raise_timeout(_g, _r):
                raise TimeoutError("simulated COM timeout")

            r_to = rsession.run_repair_session(g, fail1, "exp-t", raise_timeout, tmp, run_id="run-to", max_rounds=2)
            self.assertEqual(r_to["status"], "MANUAL_REVIEW")
            self.assertEqual(r_to["rounds_consumed"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            def return_unknown(_g, _r):
                return {"mode": "roundtrip", "verdict": "UNKNOWN", "summary": {"status": "UNKNOWN"}, "metrics": []}

            r_unk = rsession.run_repair_session(g, fail1, "exp-u", return_unknown, tmp, run_id="run-unk", max_rounds=2)
            self.assertEqual(r_unk["status"], "MANUAL_REVIEW")
            self.assertEqual(r_unk["rounds_consumed"], 1)

    def test_mcp_run_bounded_repair_invalid_inputs_raise_tool_error(self):
        with self.assertRaises(ToolError) as ctx:
            server.run_bounded_repair(r"C:\nonexistent\missing.analysis.json", "{}", r"C:\tmp")
        self.assertIn("ARTIFACT_NOT_FOUND", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
