"""Adapter-side bridge from the deterministic pycompiler to the LIVE execution layer.

This is the only place that wires the two together. It:
  - imports the pure pycompiler package — preferring an installed copy (the package is
    pip-installable via compiler/solidworks/pyproject.toml, ideally `pip install -e` so the
    installed copy IS the repo copy), falling back to a sys.path insert of the repo tree
    (the package lives one level below its backend dir, so it can't be imported by path
    name alone);
  - implements pycompiler's ExecutionPort over the EXISTING execution_client — the SAME
    /api/tool/execute + /state endpoints and the SAME idempotency / state_version machinery the
    low-level tools use (nothing forked, per the additive constraint).

pycompiler itself imports nothing from the adapter (no MCP SDK / httpx / server.py) — that one-way
dependency is what keeps the compiler relocatable to a standalone service later (IR-ADR-003).
"""
import json
import os
import sys
import uuid

try:
    from pycompiler.compiler import compile_and_run
    from pycompiler.execution_port import ExecutionPort
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    _COMPILER_ROOT = os.path.normpath(os.path.join(_HERE, "..", "..", "compiler", "solidworks"))
    if _COMPILER_ROOT not in sys.path:
        sys.path.insert(0, _COMPILER_ROOT)
    from pycompiler.compiler import compile_and_run
    from pycompiler.execution_port import ExecutionPort

from execution_client import call_tool, get_state, get_state_info, operation_status  # noqa: E402


def _is_state_mismatch(resp):
    if resp.get("status") != "FAILED":
        return False
    return (resp.get("error") or {}).get("code") == "INVALID_STATE_VERSION"


class AdapterExecutionPort(ExecutionPort):
    """Concrete ExecutionPort over the live execution REST layer.

    Owns transport robustness: one resync+retry on INVALID_STATE_VERSION (mirrors server._call),
    then returns the final response so the compiler threads the resulting state_version. A fresh
    operation_id per sub-op keeps each individually idempotent on the server's OperationGuard.
    """

    supports_live_reconcile = True

    def execute(self, tool, params, state_version):
        return self.execute_with_id(tool, params, state_version)

    def execute_with_id(self, tool, params, state_version, operation_id=None, on_op_id=None):
        op_id = operation_id or str(uuid.uuid4())
        if on_op_id is not None:
            on_op_id(op_id)
        resp = call_tool(tool, op_id, state_version, params)
        if _is_state_mismatch(resp):
            fresh = get_state()
            retry_id = str(uuid.uuid4())
            if on_op_id is not None:
                on_op_id(retry_id)
            resp = call_tool(tool, retry_id, fresh, params)
        return resp

    def get_state(self):
        return get_state()

    def get_server_info(self):
        return get_state_info()

    def get_operation_status(self, operation_id):
        return operation_status(operation_id)

    def probe_resume_model(self, state_version, is_assembly=False):
        srv_info = get_state_info()
        sv = int(srv_info.get("stateVersion", state_version))
        probe = {
            "server_instance": srv_info.get("server_instance"),
            "state_version": sv,
            "active_document": None,
            "document_type": None,
            "active_sketch": None,
            "features": [],
            "components": [],
            "error": None,
        }
        try:
            if is_assembly:
                resp = call_tool(
                    "analyze_assembly",
                    str(uuid.uuid4()),
                    sv,
                    {"analysis_type": "components"},
                )
            else:
                resp = call_tool(
                    "analyze_model",
                    str(uuid.uuid4()),
                    sv,
                    {"analysis_type": "features", "lightweight": True, "limit": 2000},
                )
        except Exception as ex:  # noqa: BLE001
            probe["error"] = str(ex)
            return probe
        if not isinstance(resp, dict):
            probe["error"] = "invalid probe response"
            return probe
        cad_state = resp.get("cadState") or {}
        if cad_state.get("activeDocument"):
            probe["active_document"] = cad_state["activeDocument"]
        if cad_state.get("documentType"):
            probe["document_type"] = cad_state["documentType"]
        if cad_state.get("activeSketch"):
            probe["active_sketch"] = cad_state["activeSketch"]
        if resp.get("server_instance"):
            probe["server_instance"] = resp["server_instance"]
        if isinstance(resp.get("stateVersion"), int):
            probe["state_version"] = resp["stateVersion"]
        if resp.get("status") != "COMPLETED":
            err = resp.get("error") or {}
            probe["error"] = f"{err.get('code') or 'PROBE_FAILED'}: {err.get('message') or ''}".strip()
            return probe
        feats = cad_state.get("features") or []
        if feats:
            try:
                payload = json.loads(feats[0])
            except (TypeError, ValueError):
                payload = {}
            if is_assembly:
                probe["components"] = payload.get("components") or []
            else:
                all_feats = list(payload.get("features") or [])
                page_guard = 0
                cur_payload = payload
                while (
                    cur_payload.get("has_more")
                    and isinstance(cur_payload.get("next_offset"), int)
                    and cur_payload["next_offset"] > 0
                    and page_guard < 10
                ):
                    page_guard += 1
                    try:
                        presp = call_tool(
                            "analyze_model",
                            str(uuid.uuid4()),
                            sv,
                            {
                                "analysis_type": "features",
                                "lightweight": True,
                                "offset": cur_payload["next_offset"],
                                "limit": 2000,
                            },
                        )
                        pfeats = (presp.get("cadState") or {}).get("features") or []
                        cur_payload = json.loads(pfeats[0]) if pfeats else {}
                        all_feats.extend(cur_payload.get("features") or [])
                    except Exception:  # noqa: BLE001
                        break
                probe["features"] = all_feats
        return probe


def run_feature_graph(graph, *, checkpoint_path=None, resume=False, doc_registry=None):
    """Compile + run a Feature Graph IR (dict) against the live execution layer.

    Returns a pycompiler CompileResult. Does NOT touch the adapter's state_version global — the
    caller (server.submit_feature_graph) resyncs that afterwards via GET /state (first-class)."""
    return compile_and_run(
        AdapterExecutionPort(), graph,
        checkpoint_path=checkpoint_path,
        resume=resume,
        doc_registry=doc_registry,
    )
