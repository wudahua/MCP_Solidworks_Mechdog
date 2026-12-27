"""Offline fault-injection tests for Commit 3: idempotent checkpoint v2 & safe resume.

Covers all 8 fault scenarios from Task 5.3:
  1. Fillet exceeds HTTP timeout -> recovered via receipt polling and continues.
  2. Feature created on server but client disconnects -> resume claims receipt, no duplicate.
  3. Interruption after pre-write checkpoint (pending_node + COMPLETED receipt) -> recovered.
  4. Mid-sketch interruption (create_sketch confirmed, add_sketch_entities interrupted) -> resumes remaining ops + frame.
  5. User switches active SolidWorks document -> CHECKPOINT_DOCUMENT_MISMATCH.
  6. IR graph content changes -> CHECKPOINT_GRAPH_MISMATCH.
  7. Executor restarts (server_instance changes, receipt UNKNOWN) -> tree reconciliation:
     (a) single matching trailing feature claimed,
     (b) zero trailing features safe rerun,
     (c) ambiguous/extra trailing features -> RESUME_UNSAFE.
  8. Re-submitting resume=True on completed graph -> zero new writes, zero duplicate features.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
import uuid

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_ADAPTER_DIR))
_PYCOMPILER_PARENT = os.path.join(_REPO_ROOT, "compiler", "solidworks")
for _p in (_ADAPTER_DIR, _PYCOMPILER_PARENT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution_client import UnconfirmedOperationError  # noqa: E402
from pycompiler import compiler  # noqa: E402


def _graph_sha(graph):
    norm = compiler.normalize_crosscad_ir(graph)
    return hashlib.sha256(
        json.dumps(norm, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _box_fillet_graph():
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "direct_edge_coords": True,
        "nodes": [
            {"id": "b1", "type": "box", "ref": {"datum": "top"}, "width": 0.04, "depth": 0.04, "height": 0.01},
            {"id": "f1", "type": "fillet", "radius": 0.002, "edges": [{"near": [0.02, 0.02, 0.005]}]},
        ],
    }


def _sketch_extrude_graph():
    return {
        "schema_version": "0.8.0-mechdog-draft",
        "units": "meters",
        "sketch_normal_reference": "ir_frame",
        "nodes": [
            {
                "id": "sk1",
                "type": "sketch",
                "ref": {"datum": "front"},
                "frame": {"origin": [0, 0, 0], "xdir": [1, 0, 0], "ydir": [0, 1, 0]},
                "profile": [
                    {"kind": "line", "x1": 0.0, "y1": 0.0, "x2": 0.02, "y2": 0.0},
                    {"kind": "line", "x1": 0.02, "y1": 0.0, "x2": 0.02, "y2": 0.02},
                    {"kind": "line", "x1": 0.02, "y1": 0.02, "x2": 0.0, "y2": 0.02},
                    {"kind": "line", "x1": 0.0, "y1": 0.02, "x2": 0.0, "y2": 0.0},
                ],
            },
            {"id": "ex1", "type": "extrude", "operation": "boss", "sketch": "sk1", "depth": 0.01, "reversed": False},
        ],
    }


class _SimulatedLivePort:
    supports_live_reconcile = True

    def __init__(self, *, server_instance="srv-A", active_document="PartTest",
                 live_features=None, active_sketch=None, receipts=None,
                 fail_on_tool=None, fail_exc_factory=None, measured_frame=None):
        self.sv = 1
        self.server_instance = server_instance
        self.active_document = active_document
        self.live_features = list(live_features or [
            {"name": "Origin", "type": "OriginProfileFeature"},
            {"name": "Front Plane", "type": "RefPlane"},
            {"name": "Top Plane", "type": "RefPlane"},
            {"name": "Right Plane", "type": "RefPlane"},
        ])
        self.active_sketch = active_sketch
        self.receipts = dict(receipts or {})
        self.fail_on_tool = fail_on_tool
        self.fail_exc_factory = fail_exc_factory
        self.measured_frame = measured_frame or {"origin": [0, 0, 0], "xdir": [-1, 0, 0], "ydir": [0, 1, 0]}
        self.write_calls = []
        self.execute_calls = []

    def get_state(self):
        return self.sv

    def get_server_info(self):
        return {"stateVersion": self.sv, "server_instance": self.server_instance}

    def get_operation_status(self, operation_id):
        return self.receipts.get(operation_id, {"status": "UNKNOWN", "operationId": operation_id, "server_instance": self.server_instance})

    def probe_resume_model(self, state_version, is_assembly=False):
        return {
            "server_instance": self.server_instance,
            "state_version": self.sv,
            "active_document": self.active_document,
            "document_type": "PART",
            "active_sketch": self.active_sketch,
            "features": list(self.live_features),
            "components": [],
            "error": None,
        }

    def execute(self, tool, params, state_version):
        return self.execute_with_id(tool, params, state_version)

    def execute_with_id(self, tool, params, state_version, operation_id=None, on_op_id=None):
        op_id = operation_id or str(uuid.uuid4())
        if on_op_id is not None:
            on_op_id(op_id)
        self.execute_calls.append((tool, op_id, dict(params)))
        if not tool.startswith("analyze_"):
            self.write_calls.append((tool, op_id, dict(params)))
        if self.fail_on_tool == tool:
            self.fail_on_tool = None
            if self.fail_exc_factory:
                raise self.fail_exc_factory(op_id)
            raise UnconfirmedOperationError(
                f"Unconfirmed {tool}; operation_id={op_id} status=UNKNOWN",
                operation_id=op_id, tool_name=tool, receipt_status="UNKNOWN", server_instance=self.server_instance,
            )
        if tool.startswith("analyze_"):
            return {"status": "COMPLETED", "stateVersion": self.sv, "cadState": {"features": ["{}"]}}

        self.sv += 1
        cad_state = {"stateVersion": self.sv, "activeDocument": self.active_document}
        res_geom = None
        if tool == "create_sketch":
            sk_name = f"草图{sum(1 for f in self.live_features if f['type']=='ProfileFeature') + 1}"
            self.live_features.append({"name": sk_name, "type": "ProfileFeature"})
            self.active_sketch = sk_name
            cad_state["activeSketch"] = sk_name
            cad_state["features"] = [sk_name]
            res_geom = {"frame": self.measured_frame}
        elif tool in ("add_sketch_entity", "add_sketch_entities"):
            cad_state["activeSketch"] = self.active_sketch
            cad_state["features"] = [self.active_sketch or "草图1"]
        elif tool == "extrude_feature":
            fname = f"凸台-拉伸{sum(1 for f in self.live_features if f['type']=='Extrusion') + 1}"
            self.live_features.append({"name": fname, "type": "Extrusion"})
            self.active_sketch = None
            cad_state["features"] = [fname]
        elif tool == "add_edge_feature":
            fname = f"圆角{sum(1 for f in self.live_features if f['type']=='Fillet') + 1}"
            self.live_features.append({"name": fname, "type": "Fillet"})
            cad_state["features"] = [fname]
        else:
            cad_state["features"] = [f"Feat_{self.sv}"]

        resp = {
            "status": "COMPLETED",
            "operationId": op_id,
            "stateVersion": self.sv,
            "server_instance": self.server_instance,
            "cadState": cad_state,
        }
        if res_geom:
            resp["result_geometry"] = res_geom
        self.receipts[op_id] = resp
        return resp


class TestIdempotentCheckpointResume(unittest.TestCase):
    def test_timeout_during_fillet_recovers_via_receipt_without_duplicate(self):
        graph = _box_fillet_graph()
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "fillet.ckpt.json")
            port = _SimulatedLivePort(fail_on_tool="add_edge_feature")
            r1 = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=False)
            self.assertEqual(r1.status, "FAILED")
            self.assertEqual(r1.error["code"], "OPERATION_UNCONFIRMED")
            pending_op = r1.error["operation_id"]

            # Server actually finished the fillet in background and cached its receipt
            port.live_features.append({"name": "圆角1", "type": "Fillet"})
            port.sv += 1
            port.receipts[pending_op] = {
                "status": "COMPLETED",
                "operationId": pending_op,
                "stateVersion": port.sv,
                "server_instance": "srv-A",
                "cadState": {"activeDocument": "PartTest", "features": ["圆角1"]},
            }
            port.write_calls.clear()

            r2 = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r2.status, "COMPLETED", r2.summary())
            self.assertEqual(r2.node_log[1]["status"], "COMPLETED_RECOVERED")
            self.assertEqual(r2.node_log[1]["feature_name"], "圆角1")
            self.assertEqual(len(port.write_calls), 0)

    def test_mid_sketch_interruption_recovers_sub_op_and_frame_reversal(self):
        graph = _sketch_extrude_graph()
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "sk.ckpt.json")
            port = _SimulatedLivePort(
                fail_on_tool="add_sketch_entities",
                measured_frame={"origin": [0, 0, 0], "xdir": [-1, 0, 0], "ydir": [0, 1, 0]},
            )
            r1 = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=False)
            self.assertEqual(r1.status, "FAILED")
            self.assertEqual(r1.error["code"], "OPERATION_UNCONFIRMED")
            self.assertEqual(port.active_sketch, "草图1")

            # Verify UNKNOWN receipt on a mid-sketch op with active_sketch still open fails closed.
            r_unk = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r_unk.status, "FAILED")
            self.assertEqual(r_unk.error["code"], "RESUME_UNSAFE")

            # Simulate server finishing add_sketch_entities with FAILED receipt (no entity write).
            with open(ckpt, "r", encoding="utf-8") as fh:
                ck_data = json.load(fh)
            self.assertEqual(len(ck_data["completed_sub_ops"]), 1)
            self.assertEqual(ck_data["pending_tool"], "add_sketch_entities")
            port.receipts[r1.error["operation_id"]] = {
                "status": "FAILED",
                "operationId": r1.error["operation_id"],
                "stateVersion": port.sv,
                "server_instance": "srv-A",
                "error": {"code": "TRANSPORT_RESET", "message": "reset before entity write"},
            }
            # Also verify frame_fn & flipped are restored from saved create_sketch receipt!
            port.write_calls.clear()
            r2 = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r2.status, "COMPLETED", r2.summary())
            tools = [t for t, _, _ in port.write_calls]
            self.assertNotIn("create_sketch", tools)
            self.assertIn("add_sketch_entities", tools)
            self.assertIn("extrude_feature", tools)
            ext_params = next(p for t, _, p in port.write_calls if t == "extrude_feature")
            self.assertTrue(ext_params["reverse"])

    def test_document_switch_refuses_resume(self):
        graph = _box_fillet_graph()
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "doc.ckpt.json")
            with open(ckpt, "w", encoding="utf-8") as fh:
                json.dump({
                    "checkpoint_schema": 2,
                    "graph_sha256": _graph_sha(graph),
                    "document": "ChassisFrame",
                    "active_document": "ChassisFrame",
                    "server_instance": "srv-A",
                    "completed_nodes": 1,
                    "nodes_total": 2,
                    "last_completed_id": "b1",
                    "node_features": {"b1": "凸台-拉伸1"},
                }, fh)
            port = _SimulatedLivePort(
                active_document="WrongOtherPart",
                live_features=[{"name": "凸台-拉伸1", "type": "Extrusion"}],
            )
            r = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r.status, "FAILED")
            self.assertEqual(r.error["code"], "CHECKPOINT_DOCUMENT_MISMATCH")
            self.assertEqual(len(port.write_calls), 0)

    def test_graph_hash_mismatch_refuses_resume(self):
        graph = _box_fillet_graph()
        other = dict(graph, nodes=graph["nodes"][:1])
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "hash.ckpt.json")
            with open(ckpt, "w", encoding="utf-8") as fh:
                json.dump({"graph_sha256": _graph_sha(graph), "completed_nodes": 1}, fh)
            port = _SimulatedLivePort()
            r = compiler.compile_and_run(port, other, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r.status, "FAILED")
            self.assertEqual(r.error["code"], "CHECKPOINT_GRAPH_MISMATCH")
            self.assertEqual(len(port.write_calls), 0)

    def test_server_restart_reconciles_single_trailing_or_fails_closed(self):
        graph = _box_fillet_graph()
        base_ck = {
            "checkpoint_schema": 2,
            "graph_sha256": _graph_sha(graph),
            "document": "PartTest",
            "active_document": "PartTest",
            "server_instance": "srv-OLD",
            "completed_nodes": 1,
            "nodes_total": 2,
            "last_completed_id": "b1",
            "pending_node": "f1",
            "pending_op_index": 0,
            "pending_tool": "add_edge_feature",
            "operation_id": str(uuid.uuid4()),
            "completed_sub_ops": [],
            "node_features": {"b1": "凸台-拉伸1"},
        }
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "restart.ckpt.json")

            # (a) Single matching Fillet trailing -> reconciled, zero writes
            with open(ckpt, "w", encoding="utf-8") as fh:
                json.dump(base_ck, fh)
            p_claim = _SimulatedLivePort(
                server_instance="srv-NEW",
                live_features=[{"name": "凸台-拉伸1", "type": "Extrusion"}, {"name": "圆角1", "type": "Fillet"}],
            )
            r_claim = compiler.compile_and_run(p_claim, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r_claim.status, "COMPLETED", r_claim.summary())
            self.assertEqual(r_claim.node_log[1]["status"], "COMPLETED_RECONCILED")
            self.assertEqual(len(p_claim.write_calls), 0)

            # (b) Zero trailing -> safe rerun of f1
            with open(ckpt, "w", encoding="utf-8") as fh:
                json.dump(base_ck, fh)
            p_rerun = _SimulatedLivePort(
                server_instance="srv-NEW",
                live_features=[{"name": "凸台-拉伸1", "type": "Extrusion"}],
            )
            r_rerun = compiler.compile_and_run(p_rerun, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r_rerun.status, "COMPLETED", r_rerun.summary())
            self.assertEqual(len(p_rerun.write_calls), 1)
            self.assertEqual(p_rerun.write_calls[0][0], "add_edge_feature")

            # (c) Two unexpected trailing features -> RESUME_UNSAFE with diagnostics
            with open(ckpt, "w", encoding="utf-8") as fh:
                json.dump(base_ck, fh)
            p_amb = _SimulatedLivePort(
                server_instance="srv-NEW",
                live_features=[
                    {"name": "凸台-拉伸1", "type": "Extrusion"},
                    {"name": "圆角1", "type": "Fillet"},
                    {"name": "圆角2", "type": "Fillet"},
                ],
            )
            r_amb = compiler.compile_and_run(p_amb, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r_amb.status, "FAILED")
            self.assertEqual(r_amb.error["code"], "RESUME_UNSAFE")
            self.assertEqual(r_amb.error["unaccounted_features"], ["圆角1", "圆角2"])
            self.assertEqual(r_amb.error["last_completed_feature"], "凸台-拉伸1")
            self.assertEqual(len(p_amb.write_calls), 0)

    def test_completed_graph_resume_is_idempotent_noop(self):
        graph = _box_fillet_graph()
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "done.ckpt.json")
            port = _SimulatedLivePort()
            r1 = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=False)
            self.assertEqual(r1.status, "COMPLETED", r1.summary())
            port.write_calls.clear()
            r2 = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r2.status, "COMPLETED", r2.summary())
            self.assertEqual(len(port.write_calls), 0)

    def test_prior_feature_deleted_triggers_model_drift(self):
        graph = _box_fillet_graph()
        with tempfile.TemporaryDirectory() as td:
            ckpt = os.path.join(td, "drift.ckpt.json")
            with open(ckpt, "w", encoding="utf-8") as fh:
                json.dump({
                    "checkpoint_schema": 2,
                    "graph_sha256": _graph_sha(graph),
                    "document": "PartTest",
                    "server_instance": "srv-A",
                    "completed_nodes": 1,
                    "nodes_total": 2,
                    "last_completed_id": "b1",
                    "node_features": {"b1": "凸台-拉伸1"},
                }, fh)
            port = _SimulatedLivePort(live_features=[{"name": "Origin", "type": "OriginProfileFeature"}])
            r = compiler.compile_and_run(port, graph, checkpoint_path=ckpt, resume=True)
            self.assertEqual(r.status, "FAILED")
            self.assertEqual(r.error["code"], "CHECKPOINT_MODEL_DRIFT")
            self.assertEqual(len(port.write_calls), 0)


if __name__ == "__main__":
    unittest.main()
