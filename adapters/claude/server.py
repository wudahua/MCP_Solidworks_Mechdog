import base64
import hashlib
import inspect
import json
import logging
import math
import os
import sys
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Optional
from pydantic import Field
from mcp import types as mcp_types
from mcp.server import MCPServer
from mcp.server.caching import CacheHint
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.exceptions import MCPError
from atomic_io import atomic_write_text
from execution_client import call_tool, get_state, get_health, ensure_ready as _ensure_ready, ExecutionLayerError
from response_mapper import map_response
import thin_ir_mapper

# v0.27.2: Prevent httpx/httpcore INFO logs from filling the 4KB Windows stderr pipe buffer
# when an MCP stdio client does not continuously drain stderr.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# NOTE: pycompiler is reached via `from ir_execution_port import run_feature_graph` imported
# LAZILY inside rebuild_from_ir and submit_feature_graph — a missing compiler tree degrades to a
# clean tool error instead of killing the whole MCP server at startup.

# P0.4 MCP hardening: discriminators are `Literal[...]` (invalid values rejected at the
# MCP schema level, before any REST/COM round-trip) and numeric params carry Pydantic
# `Field` constraints (units/ranges). Coordinates stay plain float (negative/zero are
# legitimate); open-ended selector strings (entity1_type, plane/material names) stay str
# so valid selectors are never rejected. Editing this file requires reconnecting the
# `MCP_Solidworks_Mechdog` MCP server (no hot-reload — KNOWN-LIMITATIONS #4).

# Every tool is registered with `structured_output=False`. All tools return a `str`, so the
# SDK's structured mirror is `{"result": "<the same string>"}` — the whole payload a second
# time, for zero added information (measured: exactly 2.00x on both SDKs). Switching it off
# halves the wire cost of every reader (the 33 KB `schema://feature-graph` read went over at
# 66 KB before this) and drops the per-tool `outputSchema` from the tools/list prompt. Restore
# it only for a tool that returns real structure, never for a `-> str` one.

# Cache hints for the resource surface (SEP-2549; negotiated protocol depends on installed MCP SDK,
# e.g. 2025-11-25 on mcp==2.3.0). NOTE: `ttl_ms`/
# `cache_scope` are set PER METHOD at construction, NOT per resource — the high-level
# `@mcp.resource` decorator returns str/bytes, so an individual handler cannot carry its own TTL.
# One value therefore covers every resource. `scope="public"`: the recipe rules and contract
# schemas are byte-identical for every caller, with nothing authorization-dependent in them.
# ttl_ms=1h is deliberately shorter than it could be — recipe-usage.md is read FRESH from disk on
# every read so an edit goes live without a reconnect, and a long TTL would defeat that.
# MEASURED 2026-07-30, and it settles the matter: the host does NOT honor these hints. A marker
# appended to recipe-usage.md showed up in `recipe://usage/coverage` immediately, with no
# reconnect, on a URI already read minutes earlier in the same session — a TTL-honoring client
# would have served the stale copy. Good news (reads are genuinely fresh), but the caching win is
# ZERO. And no host setting can change the deeper limit: a cached body STILL enters the model's
# context on every read, so TTL caching can only save a round-trip, never tokens. The whole
# measured saving of this migration is the per-turn `tools/list` shrinkage. Hints stay declared —
# spec-correct, free, and a future host may use them.
def _load_mechdog_version() -> str:
    ver_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "VERSION"))
    try:
        with open(ver_path, "r", encoding="utf-8") as fh:
            v = fh.read().strip()
            if v:
                return v
    except OSError:
        pass
    return "0.2.4"


MECHDOG_VERSION: str = _load_mechdog_version()

_RECIPE_CACHE = CacheHint(ttl_ms=3_600_000, scope="public")  # 1 h
mcp = MCPServer(
    "MCP_Solidworks_Mechdog",
    version=MECHDOG_VERSION,
    cache_hints={
        "resources/read": _RECIPE_CACHE,
        "resources/list": _RECIPE_CACHE,
        "resources/templates/list": _RECIPE_CACHE,
    },
)

# Tracks state_version in memory. Starts at 0, updated after every response.
# Auto-resyncs from the execution layer on an INVALID_STATE_VERSION mismatch
# (e.g. the execution server was restarted after a rebuild).
_state_version: int = 0


def _next_operation_id() -> str:
    return str(uuid.uuid4())


def _update_state_version(response: dict) -> None:
    global _state_version
    sv = response.get("stateVersion")
    if sv is not None:
        _state_version = sv


def _is_state_mismatch(response: dict) -> bool:
    if response.get("status") != "FAILED":
        return False
    return (response.get("error") or {}).get("code") == "INVALID_STATE_VERSION"


def _parse_analyze_value(raw: str) -> Any:
    """Parse a single key=value value string from analyze_model into a JSON-native Python value."""
    text = raw.strip()
    if text == "":
        return ""
    low = text.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    if text[0] in "{[":
        try:
            return json.loads(text)
        except Exception:  # noqa: BLE001
            pass
    if text[0] == "(" and text.endswith(")"):
        parts = [p.strip() for p in text[1:-1].split(",")]
        nums = []
        ok_nums = True
        for part in parts:
            try:
                nums.append(float(part.replace(",", ".")))
            except ValueError:
                ok_nums = False
                break
        if ok_nums and nums:
            return nums
    try:
        is_plain_int = text.isdigit() or (text.startswith("-") and text[1:].isdigit())
        if is_plain_int:
            return int(text)
        num = float(text.replace(",", "."))
        if math.isfinite(num):
            return num
    except ValueError:
        pass
    return text


def _parse_analyze_features_payload(items: list) -> Any:
    """Convert raw C# `cadState.features` payload list into a strict JSON-serializable structure."""
    if not items:
        return {}
    if len(items) == 1 and isinstance(items[0], str):
        s = items[0].strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:  # noqa: BLE001
                pass
    if all(isinstance(it, str) and "=" in it for it in items):
        out: dict[str, Any] = {}
        for it in items:
            key, _, val = it.partition("=")
            out[key.strip()] = _parse_analyze_value(val)
        return out
    parsed: list[Any] = []
    for it in items:
        if isinstance(it, str):
            s = it.strip()
            if s.startswith(("{", "[")):
                try:
                    parsed.append(json.loads(s))
                    continue
                except Exception:  # noqa: BLE001
                    pass
        parsed.append(it)
    return parsed


def _format_analyze_model_response(
    response: dict,
    analysis_type: str = "",
    *,
    extra: dict[str, Any] | None = None,
) -> str:
    """Format `analyze_model` responses as strict standard JSON (SW-1)."""
    if response.get("status") != "COMPLETED":
        return map_response(response)
    state = response.get("cadState") or {}
    payload: dict[str, Any] = {
        "status": "COMPLETED",
        "analysis_type": analysis_type,
        "state_version": response.get("stateVersion"),
        "document": state.get("activeDocument"),
        "sketch": state.get("activeSketch"),
        "data": _parse_analyze_features_payload(list(state.get("features") or [])),
    }
    if response.get("result_geometry") is not None:
        payload["result_geometry"] = response.get("result_geometry")
    if response.get("verified") is False:
        payload["verified"] = False
    if extra:
        payload.update(extra)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _compute_assembly_pose_check(
    graph_obj: dict,
    component_name_map: dict[str, str],
    actual_components: list[dict],
) -> dict[str, Any]:
    """Compare live `analyze_assembly('components')` transforms against expected IR component transforms."""
    by_exact: dict[str, dict] = {}
    by_lower: dict[str, dict] = {}
    for comp in actual_components:
        if not isinstance(comp, dict) or not comp.get("name"):
            continue
        nm = str(comp["name"])
        by_exact[nm] = comp
        by_lower[nm.casefold()] = comp

    checked = 0
    total_with_tf = 0
    max_trans_err = 0.0
    max_rot_err = 0.0
    mismatches: list[dict[str, Any]] = []
    for node in graph_obj.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type") != "component":
            continue
        exp_tf = node.get("transform")
        if not (isinstance(exp_tf, list) and len(exp_tf) >= 12):
            continue
        total_with_tf += 1
        nid = str(node.get("id") or "")
        rname = component_name_map.get(nid)
        if not rname:
            mismatches.append({"node_id": nid, "reason": "missing_runtime_name"})
            continue
        act_comp = by_exact.get(rname) or by_lower.get(rname.casefold())
        if act_comp is None:
            # Strip trailing -<n> instance suffix fallback only if unique exact match isn't present
            base_r = rname.rsplit("-", 1)[0].casefold()
            cands = [c for k, c in by_lower.items() if k == base_r]
            if len(cands) == 1:
                act_comp = cands[0]
        if act_comp is None or not (isinstance(act_comp.get("transform"), list) and len(act_comp["transform"]) >= 12):
            mismatches.append({"node_id": nid, "component": rname, "reason": "missing_actual_transform"})
            continue
        act_tf = act_comp["transform"]
        rot_err = max(abs(float(act_tf[i]) - float(exp_tf[i])) for i in range(9))
        trans_err = math.sqrt(sum((float(act_tf[i]) - float(exp_tf[i])) ** 2 for i in range(9, 12)))
        max_rot_err = max(max_rot_err, rot_err)
        max_trans_err = max(max_trans_err, trans_err)
        checked += 1
        if trans_err > 1e-4 or rot_err > 1e-3:
            mismatches.append({
                "node_id": nid,
                "component": rname,
                "translation_err_m": round(trans_err, 9),
                "rotation_err": round(rot_err, 9),
            })
    matched = (total_with_tf > 0 and checked == total_with_tf and not mismatches)
    return {
        "status": "matched" if matched else ("unavailable" if total_with_tf == 0 else "mismatched"),
        "checked": checked,
        "total": total_with_tf,
        "mismatch_count": len(mismatches),
        "max_translation_err_m": round(max_trans_err, 9),
        "max_rotation_err": round(max_rot_err, 9),
        "mismatches": mismatches[:20],
    }


def _call(tool_name: str, params: dict) -> str:
    """Send a tool call to the execution layer.

    If the server reports an INVALID_STATE_VERSION mismatch (it was restarted and
    its state_version reset while this adapter kept its old value), fetch the
    authoritative state_version and retry once with a fresh operation_id. This
    removes the need to restart the adapter after every execution-layer rebuild.
    """
    global _state_version
    response = call_tool(tool_name, _next_operation_id(),
                         _state_version, params)
    if _is_state_mismatch(response):
        _state_version = get_state()
        response = call_tool(
            tool_name, _next_operation_id(), _state_version, params)
    _update_state_version(response)
    if tool_name == "analyze_model":
        return _format_analyze_model_response(response, str(params.get("analysis_type") or ""))
    return map_response(response)


# ---------------------------------------------------------------------------
# Tool: ensure_ready  (lifecycle / bootstrap — not a state-versioned CAD op)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def ensure_ready() -> str:
    """Bring the SolidWorks environment up and confirm it is ready to use.

    Starts the execution server if it isn't running, and launches SolidWorks if it is closed
    (just attaches if it's already open). Does NOT open or create any document — use
    open_new_part / create_drawing for that (so assembly/drawing workflows aren't forced into a
    part). Safe to call anytime; idempotent. Call this first at the start of a session, or
    whenever a tool fails with a connection / COM-attach error."""
    global _state_version
    body = _ensure_ready()
    if body.get("modal_dialog_blocking"):
        dialogs = body.get("modal_dialogs") or []
        titles = ", ".join(str(d.get("title") or "") for d in dialogs if isinstance(d, dict)) or "unknown"
        if not body.get("comAttached"):
            _fail(
                "FAILED | SOLIDWORKS_NOT_READY | modal_dialog_blocking=True | "
                f"dialogs=[{titles}] | "
                f"launch_error={body.get('launchError') or body.get('ensureError') or body.get('comError') or 'unknown'}"
            )
    if not body.get("comAttached"):
        _fail(
            "FAILED | SOLIDWORKS_NOT_READY | "
            f"launch_error={body.get('launchError') or body.get('ensureError') or body.get('comError') or 'unknown'}"
        )
    sv = body.get("stateVersion")
    if sv is not None:
        _state_version = sv
    out = (
        f"READY | server=UP | "
        f"com_attached={body.get('comAttached')} | "
        f"sw_launched={body.get('swLaunched')} | "
        f"active_document={body.get('activeDocument')} | "
        f"sw_version={body.get('swVersion')} | "
        f"state_version={body.get('stateVersion')}"
    )
    if body.get("modal_dialog_blocking"):
        dialogs = body.get("modal_dialogs") or []
        titles = ", ".join(str(d.get("title") or "") for d in dialogs if isinstance(d, dict)) or "unknown"
        out += f" | modal_dialog_blocking=True | modal_dialogs=[{titles}]"
    return out


@mcp.tool(structured_output=False)
def server_info() -> str:
    """Return read-only MCP server metadata: version, tool_count, SolidWorks attachment/version,
    state_version, and active_document (does not launch SolidWorks or mutate any document)."""
    import asyncio
    try:
        tool_count = len(asyncio.run(mcp.list_tools()))
    except RuntimeError:
        # Already inside a running event loop (e.g. MCP stdio dispatch) — read internal registry.
        tool_count = len(getattr(getattr(mcp, "_tool_manager", None), "_tools", {}) or {})
    try:
        import crosscad_ir as _cc_ir
        _cc_ver = getattr(_cc_ir, "__version__", "unknown")
    except Exception:
        _cc_ver = "not_installed"
    info = {
        "name": "MCP_Solidworks_Mechdog",
        "role": "cad_modeling_and_reverse_engineering",
        "companion_servers": {
            "Solidworks_AssetMate_MechDog": "read_only_audit_bom_and_drawing_export",
        },
        "version": MECHDOG_VERSION,
        "version_matrix": {
            "server": MECHDOG_VERSION,
            "ir_schema": "0.8.0-mechdog-draft",
            "recipe_usage": thin_ir_mapper.RECIPE_VERSION,
            "analysis_artifact": ANALYSIS_SCHEMA_VERSION,
        },
        "crosscad": {
            "package_version": _cc_ver,
            "profiles_supported": ["1.4", "1.3", "1.2", "1.1", "1.0"],
            "export_default": "1.2",
            "extensions_namespace": "solidworks",
            "conformance_level": "L1",
        },
        "tool_count": tool_count,
        "execution_server_up": False,
        "com_attached": False,
        "connection_state": "lazy_not_started",
        "connection_note": (
            "Execution server has not been started yet (lazy startup). "
            "SolidWorks may already be running; call open_document or ensure_ready to attach."
        ),
        "sw_version": None,
        "state_version": _state_version,
        "active_document": None,
    }
    try:
        hb = get_health()
        if isinstance(hb, dict) and hb.get("status") == "UP":
            info["execution_server_up"] = True
            info["com_attached"] = bool(hb.get("comAttached", False))
            if info["com_attached"]:
                info["connection_state"] = "connected"
                info.pop("connection_note", None)
            else:
                info["connection_state"] = "execution_up_com_detached"
                info["connection_note"] = (
                    "Execution server is UP but not yet attached to SolidWorks COM; "
                    "call open_document or ensure_ready to attach."
                )
            info["state_version"] = hb.get("stateVersion", _state_version)
            info["active_document"] = hb.get("activeDocument")
            info["server_instance"] = hb.get("server_instance")
            info["sw_version"] = hb.get("swVersion") or hb.get("solidworks_version")
            if hb.get("mcp_version"):
                info["execution_mcp_version"] = hb.get("mcp_version")
            if hb.get("exe_sha256"):
                info["execution_exe_sha256"] = hb.get("exe_sha256")
            if "modal_dialog_blocking" in hb:
                info["modal_dialog_blocking"] = bool(hb.get("modal_dialog_blocking"))
                info["modal_dialogs"] = hb.get("modal_dialogs") or []
    except Exception:
        pass
    return json.dumps(info, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tool: open_new_part
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def list_documents() -> str:
    """List all currently open SolidWorks documents (read-only, does NOT change state).
    Returns JSON with count, active_document, active_document_path, and documents[]
    (title, path, type, is_active, dirty, configuration). Use before save_document or
    close_document in multi-document sessions to avoid saving or closing the wrong document."""
    return _call("list_documents", {})


@mcp.tool(structured_output=False)
def open_new_part(template_path: str = "", close_previous: bool = False) -> str:
    """Open a new SolidWorks part document.
    close_previous=True: safely closes the previous active document ONLY if it is an unsaved
    temporary document (empty disk path), preventing open-document buildup in batch builds."""
    params = {}
    if template_path:
        params["template_path"] = template_path
    if close_previous:
        params["close_previous"] = True
    return _call("open_new_part", params)


# ---------------------------------------------------------------------------
# Tool: open_document
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def open_document(file_path: str, as_assembly: bool = False) -> str:
    """Open an EXISTING document from disk (counterpart to open_new_part, which makes a BLANK doc).
    file_path: full path to the file.
      - Native .sldprt / .sldasm / .slddrw open directly.
      - Foreign .step / .iges / .x_t / NX .prt / .ipt / .CATPart import via a STAGED path: the
        CLASSIC translator (LoadFile4) first — proven for STEP/IGES and NX .prt — with a
        3D-Interconnect retry as the last resort. A clear OPEN_FAILED means no usable translator:
        convert to STEP or defer that file.
      - as_assembly=True (foreign files only): the file is an ASSEMBLY STEP — the classic import
        would flatten it to a MULTIBODY PART; this asks for a real assembly import instead.
    Makes the opened document active and bumps state_version."""
    params = {"file_path": _norm_long_path(file_path)}
    if as_assembly:
        params["as_assembly"] = True
    return _call("open_document", params)


# ---------------------------------------------------------------------------
# Tool: open_new_assembly  (Phase B, ADR-047)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def open_new_assembly(template_path: str = "", close_previous: bool = False) -> str:
    """Open a new blank SolidWorks ASSEMBLY document (the twin of open_new_part).
    Use before insert_component / add_mate. template_path: optional .asmdot template
    (default: the user-configured assembly template).
    close_previous=True: safely closes the previous active document ONLY if unsaved."""
    params = {}
    if template_path:
        params["template_path"] = template_path
    if close_previous:
        params["close_previous"] = True
    return _call("open_new_assembly", params)


# ---------------------------------------------------------------------------
# Tool: analyze_assembly  (Phase B read tool, ADR-047 B1)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def analyze_assembly(
    analysis_type: Literal["components", "components_flat", "mates", "faces", "edges", "geometry", "features"],
    component: str = "",
    document: str = "",
    include_children: bool = False,
    offset: Annotated[int, Field(ge=0, description="0-based pagination offset for components/mates/faces/edges on large assemblies")] = 0,
    limit: Annotated[int, Field(ge=0, description="Max items to return for components/mates/faces/edges (0 = all)")] = 0,
    space: Literal["component", "world"] = "component",
    bbox_mode: Literal["auto", "conservative", "tight"] = "auto",
    precision: Annotated[int, Field(ge=6, le=12, description="Decimal places for assembly geometry bbox; default 6, strict comparison typically 9")] = 6,
) -> str:
    """Analyze an ASSEMBLY document (read-only, does NOT change state).
    document: optional title or full path of an open assembly document (defaults to active).
    analysis_type='components': top-level component occurrences in FEATURE-TREE order — per
        instance: name (instance-numbered, e.g. 'Shaft-1'), source file path, config, fixed flag,
        suppression_state ('suppressed' / 'lightweight' / 'resolved'; lightweight is NOT suppressed),
        children count (a subassembly — out of scope, recorded as a gap), and
        the FULL transform (13 numbers: 3x3 rotation row-major + translation in meters + scale)
        — the position ground truth for round-trip verification.
    analysis_type='components_flat': LEAF occurrences across ALL nesting levels (depth-first
        tree order, transforms in ROOT space, each with its parent's name) — flattens a
        wrapper/subassembly level for ground-truth acquisition; the IR itself stays flat.
    analysis_type='mates': all mates in CREATION order — type and alignment from the SolidWorks
        ENUMS (locale-proof), the SI value for distance/angle mates, and per mate entity: owning
        component, entity kind (plane/cylinder/circle/...), and its geometric params in ASSEMBLY
        space (location + direction + radii).
    analysis_type='faces' / 'edges': ONE component's face/edge list with stable indices — feeds
        add_mate's index-based entity selection. Requires `component` (the Name2 from
        'components'). Coordinates are COMPONENT-LOCAL by default (space='component', payload
        carries the row-major transform), or ASSEMBLY-WORLD when space='world' (v0.9.17).
    analysis_type='geometry': assembly-level bounding box (bbox_min/max/dx/dy/dz in meters)
        plus top-level component_count."""
    params = {"analysis_type": analysis_type}
    if component:
        params["component"] = component
    if document:
        params["document"] = document
    if include_children:
        params["include_children"] = True
    if offset > 0:
        params["offset"] = offset
    if limit > 0:
        params["limit"] = limit
    if space == "world":
        params["space"] = "world"
    if bbox_mode != "auto":
        params["bbox_mode"] = bbox_mode
    if precision != 6:
        params["precision"] = precision
    return _call("analyze_assembly", params)


# ---------------------------------------------------------------------------
# Tool: insert_component  (Phase B build tool, ADR-047 B3)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def insert_component(
    file_path: str,
    x: float = 0.0,
    y: float = 0.0,
    z: float = 0.0,
    config: str = "",
    fixed: bool = False,
    transform_json: str = "[]",
    instance_name: str = "",
) -> str:
    """Insert a part file as a component of the ACTIVE assembly (open_new_assembly first).
    This is the backward-compatible single-item wrapper of insert_components/AddComponents3.
    file_path: the .SLDPRT to insert (meters for all coordinates).
    x/y/z: insertion point — used when transform_json is not given.
    transform_json: OPTIONAL full placement as a JSON array STRING of 13 numbers
        (3x3 rotation row-major + translation xyz + scale — exactly the layout
        analyze_assembly(components) reports). Needed for rotated placements.
    fixed: True fixes the occurrence (its transform becomes authoritative); False leaves it
        floating for mates to position. The state is applied explicitly either way.
    Returns the runtime component name (e.g. 'Shaft-2') + fixed/transform readbacks."""
    params = {"file_path": file_path, "x": x, "y": y, "z": z, "fixed": fixed}
    if config:
        params["config"] = config
    if transform_json and transform_json != "[]":
        params["transform_json"] = transform_json
    if instance_name and instance_name.strip():
        params["instance_name"] = instance_name.strip()
    return _call("insert_component", params)


# ---------------------------------------------------------------------------
# Tools: batch component insertion + post-insert state correction
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def insert_components(components_json: str = "", components_file: str = "") -> str:
    """Insert ONE OR MORE components into the ACTIVE assembly via IAssemblyDoc.AddComponents3.
    Provide EITHER components_json (JSON array string) OR components_file (path to a local JSON
    file containing the array — recommended for large batches of 20+ instances to avoid JSON
    double-escaping). Each item is:
        {file_path, x?, y?, z?, transform_json?, transform?, config?, fixed?, coordinate_system?}
    Every item is pre-validated with per-index field errors before AddComponents3 runs."""
    raw_json = components_json
    if components_file and components_file.strip():
        fpath = os.path.abspath(components_file.strip())
        if not os.path.isfile(fpath):
            _fail(f"FAILED | FILE_NOT_FOUND | components_file not found: {fpath}")
        try:
            with open(fpath, "r", encoding="utf-8-sig") as fh:
                raw_json = fh.read()
        except OSError as ex:
            _fail(f"FAILED | FILE_UNREADABLE | components_file could not be read: {ex}")
    if not raw_json or not raw_json.strip():
        _fail("FAILED | MISSING_PARAMETER | provide components_json or components_file")
    try:
        parsed = json.loads(raw_json)
    except Exception as ex:
        _fail(f"FAILED | INVALID_PARAMETER | components JSON parse error: {ex}")
    if not isinstance(parsed, list) or len(parsed) == 0:
        _fail("FAILED | INVALID_PARAMETER | components payload must be a non-empty JSON array")
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            _fail(f"FAILED | INVALID_PARAMETER | components[{idx}] must be a JSON object")
        if not isinstance(item.get("file_path"), str) or not item["file_path"].strip():
            _fail(f"FAILED | MISSING_PARAMETER | components[{idx}].file_path is required")
        tr = item.get("transform")
        if tr is not None:
            if not isinstance(tr, list) or len(tr) != 13 or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in tr):
                _fail(f"FAILED | INVALID_PARAMETER | components[{idx}].transform must have 13 numbers")
        tr_json = item.get("transform_json")
        if tr_json is not None and tr_json != "":
            try:
                tr_parsed = json.loads(tr_json) if isinstance(tr_json, str) else tr_json
            except Exception as ex:
                _fail(f"FAILED | INVALID_PARAMETER | components[{idx}].transform_json parse error: {ex}")
            if not isinstance(tr_parsed, list) or len(tr_parsed) != 13 or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in tr_parsed):
                _fail(f"FAILED | INVALID_PARAMETER | components[{idx}].transform_json must have 13 numbers")
    return _call("insert_components", {"components_json": json.dumps(parsed, ensure_ascii=False)})


@mcp.tool(structured_output=False)
def create_component_pattern(
    pattern_type: Literal["linear", "circular"],
    component_names: str,
    direction: str = "X",
    spacing: Annotated[float, Field(gt=0, description="Linear spacing in METERS")] = 0.02,
    count: Annotated[int, Field(ge=2, description="Total instances incl. seed (>= 2)")] = 2,
    flip: bool = False,
    direction2: str = "",
    spacing2: Annotated[float, Field(ge=0, description="Second-direction linear spacing in METERS")] = 0.0,
    count2: Annotated[int, Field(ge=1, description="Second-direction instances (1 = off)")] = 1,
    flip2: bool = False,
    axis_name: str = "Z",
    spacing_deg: Annotated[float, Field(gt=0, le=360, description="Circular pattern angle/spacing in DEGREES")] = 360.0,
    equal_spacing: bool = True,
    skip_instances: str = "[]",
) -> str:
    """Create a native assembly component pattern (linear or circular) in the ACTIVE assembly.
    component_names: JSON array of seed occurrence Name2 strings (e.g. '[\"Bolt-1\"]').
    pattern_type='linear': repeats along direction ('X'/'Y'/'Z', plane, or axis) with spacing (m) and count;
        optional 2nd direction via direction2/spacing2/count2/flip2.
    pattern_type='circular': repeats around axis_name ('X'/'Y'/'Z' or reference axis) with count and spacing_deg.
    skip_instances: optional JSON array of 1-based instance indices to skip."""
    params: dict = {
        "pattern_type": pattern_type,
        "component_names": component_names,
        "count": count,
        "flip": flip,
    }
    if pattern_type == "linear":
        params.update({"direction": direction, "spacing": spacing})
        if count2 > 1 and spacing2 > 0 and direction2:
            params.update({"direction2": direction2, "spacing2": spacing2, "count2": count2, "flip2": flip2})
    else:
        params.update({"axis_name": axis_name, "spacing_deg": spacing_deg, "equal_spacing": equal_spacing})
    if skip_instances and skip_instances.strip() not in ("", "[]"):
        params["skip_instances"] = skip_instances
    return _call("create_component_pattern", params)


@mcp.tool(structured_output=False)
def set_component_transform(
    component_name: str = "",
    transform_json: str = "",
    rebuild: bool = True,
    transforms_json: str = "",
) -> str:
    """Write existing component occurrence Transform2(s), optionally rebuild and read back.
    component_name: exact Name2 from analyze_assembly(components) (omit when using transforms_json).
    transform_json: JSON STRING of EXACTLY 13 numbers — row-major 3x3 rotation + translation
        xyz (METERS) + scale, exactly analyze_assembly's transform layout. Native 16-double
        ArrayData is NOT accepted; conversion is explicit and tested.
    transforms_json (optional): batch JSON array of {"component_name": "...", "transform": [13 floats]}
        (writes all transforms first, then rebuilds once if rebuild=True).
    rebuild (default True): set False to defer ForceRebuild3 during multi-step pose recovery.
    When a floating component is pulled back by the mate solver during rebuild, returns
    POSE_REVERTED_BY_SOLVER with requested/readback/position_err_m/rotation_err/was_floating.
    Bumps state_version."""
    params: dict[str, Any] = {"rebuild": rebuild}
    if transforms_json:
        params["transforms_json"] = transforms_json
    else:
        params["component_name"] = component_name
        params["transform_json"] = transform_json
    return _call("set_component_transform", params)


@mcp.tool(structured_output=False)
def set_component_fixed(
    component_name: str = "",
    fixed: bool = True,
    rebuild: bool = True,
    components_json: str = "",
) -> str:
    """Set existing component occurrence(s) fixed/floating, optionally rebuild and verify IsFixed().
    component_name: exact Name2 from analyze_assembly(components) (omit when using components_json).
    components_json (optional): batch JSON array of {"component_name": "...", "fixed": true|false}
        (applies all flags first, then rebuilds once if rebuild=True).
    rebuild (default True): set False to defer EditRebuild3 during multi-step pose recovery.
    Bumps state_version."""
    params: dict[str, Any] = {"rebuild": rebuild}
    if components_json:
        params["components_json"] = components_json
    else:
        params["component_name"] = component_name
        params["fixed"] = fixed
    return _call("set_component_fixed", params)


# ---------------------------------------------------------------------------
# Tool: add_mate  (Phase B build tool, ADR-047 B3)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_mate(
    mate_type: Literal["coincident", "concentric", "perpendicular", "parallel",
                       "tangent", "distance", "angle", "gear", "width", "lock", "screw"],
    a_component: str,
    a_index: int,
    b_component: str,
    b_index: int,
    a_kind: Literal["face", "edge", "datum_plane"] = "face",
    b_kind: Literal["face", "edge", "datum_plane"] = "face",
    c_component: str = "",
    c_index: int = -1,
    c_kind: Literal["face", "edge", "datum_plane"] = "face",
    d_component: str = "",
    d_index: int = -1,
    d_kind: Literal["face", "edge", "datum_plane"] = "face",
    alignment: Literal["aligned", "anti_aligned", "closest"] = "closest",
    flip: bool = False,
    value: float = 0.0,
    value_min: float | None = None,
    value_max: float | None = None,
    gear_ratio_num: float = 1.0,
    gear_ratio_den: float = 1.0,
    pitch: float = 0.0,
    lock_rotation: bool = False,
    for_positioning_only: bool = False,
    rebuild: bool = True,
    a_expected_kind: str = "",
    b_expected_kind: str = "",
    c_expected_kind: str = "",
    d_expected_kind: str = "",
) -> str:
    """Add a mate between two component entities in the ACTIVE assembly.
    PathMate is NOT supported for creation; analyze_assembly(mates) reports it as type='path'.
    Entity selection is INDEX-based (robust — coordinate picks miss real geometry): each side is
    (component, kind, index):
      - kind: 'face' | 'edge' | 'datum_plane'
      - for 'face' | 'edge': index from analyze_assembly(faces|edges, component=...)
      - optional a_expected_kind..d_expected_kind: fail-fast geometry kind check ('plane'|'cylinder'|'cone'|'sphere'|'line'|'circle') before AddMate5 (prevents solver hangs on mismatched indices)
      - for 'datum_plane': index 0=front, 1=top, 2=right (zero extra analyze_assembly query needed; locale-proof)
      - component: Name2 | nested path 'subasm-1/child-1' | '@assembly' (datum_plane only — top-level assembly datum).
    value: METERS for distance mates, DEGREES for angle mates (ignored otherwise).
    value_min / value_max (optional): lower/upper limits for limit distance (meters) or limit angle (degrees).
    gear_ratio_num / gear_ratio_den: gear ratio for mate_type='gear' (e.g. 24 / 12 = 2:1).
    c_* / d_* (optional; required for mate_type='width'): tab-pair entities (selected with mark 16;
      a_* / b_* are the width-pair entities selected with mark 1; centered WidthMateOption=0).
    lock_rotation: True locks rotation on concentric mates.
    for_positioning_only: True positions once without adding a persistent mate constraint.
    rebuild: True (default) calls EditRebuild3() after AddMate5; set False to defer full rebuild
      while batching mates on large assemblies (then call edit/rebuild once at the end).
    alignment 'closest' lets SolidWorks pick the nearer solution; the mates reader reports the
    RESOLVED alignment afterwards.
    Restores the active assembly document if SolidWorks switches focus to a component part.
    Returns the mate name + a_transform/b_transform (plus c_transform/d_transform for width mates)."""
    params = {"mate_type": mate_type, "alignment": alignment,
              "a_component": a_component, "a_kind": a_kind, "a_index": a_index,
              "b_component": b_component, "b_kind": b_kind, "b_index": b_index}
    if c_component:
        params["c_component"] = c_component
        params["c_kind"] = c_kind
        params["c_index"] = c_index
    if d_component:
        params["d_component"] = d_component
        params["d_kind"] = d_kind
        params["d_index"] = d_index
    if flip:
        params["flip"] = True
    if mate_type in ("distance", "angle"):
        params["value"] = value
        if value_min is not None:
            params["value_min"] = value_min
        if value_max is not None:
            params["value_max"] = value_max
    if mate_type == "gear":
        params["gear_ratio_num"] = gear_ratio_num
        params["gear_ratio_den"] = gear_ratio_den
    if mate_type == "screw" and pitch > 0:
        params["pitch"] = pitch
    if lock_rotation:
        params["lock_rotation"] = True
    if for_positioning_only:
        params["for_positioning_only"] = True
    if not rebuild:
        params["rebuild"] = False
    for ek_key, ek_val in (
        ("a_expected_kind", a_expected_kind),
        ("b_expected_kind", b_expected_kind),
        ("c_expected_kind", c_expected_kind),
        ("d_expected_kind", d_expected_kind),
    ):
        if ek_val:
            params[ek_key] = ek_val
    return _call("add_mate", params)


# ---------------------------------------------------------------------------
# Tool: add_mates  (v0.9.3 — batch AddMate5 with UI freeze & single rebuild)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_mates(
    mates_json: str,
    rebuild: bool = True,
    freeze_ui: bool = True,
    stop_on_error: bool = True,
) -> str:
    """Add MULTIPLE mates in the ACTIVE assembly in ONE execution call (mirrors insert_components).
    Caches component handles and face/edge arrays per batch, optionally freezes the FeatureManager
    tree and graphics updates (guaranteed restored in finally), restores the active assembly document
    if SolidWorks shifts focus to a part after any mate, and executes at most ONE EditRebuild3() at
    the end of the batch.
    mates_json: JSON array of mate objects — each uses the same fields as add_mate
      (mate_type, a_component, a_kind?, a_index, b_component, b_kind?, b_index, plus optional
       c_*/d_* for width, alignment?, flip?, value?, value_min?, value_max?,
       gear_ratio_num?, gear_ratio_den?, lock_rotation?, for_positioning_only?).
    rebuild: True (default) calls EditRebuild3() once after the batch if >=1 mate succeeded.
    freeze_ui: True (default) temporarily disables EnableFeatureTree and EnableGraphicsUpdate.
    stop_on_error: True (default) stops on the first failing mate; False continues remaining mates.
    Returns compact JSON summary in Features[0] with total, succeeded, failed, rebuild_ms, total_ms,
    and per-mate results[] (resolve_ms, select_ms, solve_ms, error_status)."""
    try:
        parsed = json.loads(mates_json)
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | INVALID_PARAMETER | mates_json is not valid JSON: {ex}")
    if not isinstance(parsed, list) or not parsed:
        _fail("FAILED | INVALID_PARAMETER | mates_json must be a non-empty JSON array")
    return _call("add_mates", {
        "mates_json": mates_json,
        "rebuild": rebuild,
        "freeze_ui": freeze_ui,
        "stop_on_error": stop_on_error,
    })


# ---------------------------------------------------------------------------
# Tool: save_body_as_part  (Phase B — flattened-assembly reconstruction, ADR-048)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def save_body_as_part(body_index: int, file_path: str) -> str:
    """Extract ONE solid body of the ACTIVE multibody part into its own .SLDPRT file.
    body_index: from analyze_model(analysis_type='bodies'). The body's geometry stays in the
    SOURCE coordinates (recover the instance transform separately); the new part is saved to
    file_path and closed, and the source document is re-activated. Use for flattened assembly
    imports whose per-part files don't exist: one file per DISTINCT body (fingerprint-deduped),
    then instances reference it with recovered transforms.
    NOTE: produces a BaseBody-only dumb solid (0 sketches, 0 parametric features) and appends
    warning=DUMB_SOLID_COMPLIANCE_RISK(BaseBody_only_not_feature_level) on COMPLETED — do not
    substitute it for feature-level reconstruction when parametric feature trees are required."""
    res = _call("save_body_as_part", {"body_index": body_index, "file_path": file_path})
    if res.startswith("COMPLETED"):
        res += " | warning=DUMB_SOLID_COMPLIANCE_RISK(BaseBody_only_not_feature_level)"
    return res


# ---------------------------------------------------------------------------
# Tool: recognize_features  (v0.12.0 — Phase 1 FeatureWorks thin STA adapter)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def recognize_features(
    feature_families: str = "extrude,revolve,hole,fillet_chamfer",
    options_mask: int = 0,
    add_constraints: bool = True,
    allow_wizard_holes: bool = True,
    allow_fail_creation: bool = False,
    document: str = "",
    rollback_to_feature: str = "",
) -> str:
    """Run SolidWorks FeatureWorks automatic feature recognition on the active imported PART (STEP / dumb solid).
    feature_families: comma-separated list from {extrude, revolve, hole, fillet_chamfer, rib, sheet_metal, volume};
        default 'extrude,revolve,hole,fillet_chamfer' (bitmask 29).
    options_mask: optional explicit fwAutomaticRecognitionOptions_e bitmask (>0 overrides feature_families).
    add_constraints: add sketch relations/constraints during CreateFeatures (default True).
    allow_wizard_holes: allow Hole Wizard recognition (default True; auto-degrades to False with warning if
        Toolbox database swbrowser.sldedb is missing to prevent blocking modal dialogs).
    allow_fail_creation: default False (fail-closed — do NOT create broken features silently).
    document: optional title or full path of an open PART document.
    rollback_to_feature: optional feature tree name to roll back right after before running recognition
        (restored to end on NO_FEATURES_CREATED / failure).
    Returns structured JSON with recognized_count, native_feature_count, imported_feature_count,
    error_feature_count, wizard_holes_degraded, warnings, failure_diagnosis, and status_hint
    (COMPLETE | PARTIAL | NO_FEATURES_CREATED). Increments state_version."""
    fams = [s.strip() for s in (feature_families or "").split(",") if s.strip()]
    params: dict = {
        "feature_families": fams,
        "add_constraints": add_constraints,
        "allow_wizard_holes": allow_wizard_holes,
        "allow_fail_creation": allow_fail_creation,
    }
    if options_mask > 0:
        params["options_mask"] = options_mask
    if document:
        params["document"] = document
    if rollback_to_feature:
        params["rollback_to_feature"] = rollback_to_feature
    resp = _call_raw("recognize_features", params)
    out = map_response(resp)
    if out.startswith("COMPLETED | "):
        items = _analysis_items(resp)
        if items:
            try:
                fw_obj = json.loads(items[0])
                if isinstance(fw_obj, dict) and fw_obj.get("status_hint") == "NO_FEATURES_CREATED":
                    out = "NO_FEATURES_CREATED | " + out[len("COMPLETED | "):]
            except Exception:  # noqa: BLE001
                pass
    return out


# ---------------------------------------------------------------------------
# Tool: create_sketch
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def create_sketch(
    plane: str = "",
    on_face: bool = False,
    face_index: int = -1,
    face_x: float = 0.0,
    face_y: float = 0.0,
    face_z: float = 0.0,
    reference_guard_json: str = "",
) -> str:
    """Create a new sketch on a plane OR on an existing model face.
    Default (on_face=False): provide plane (e.g. 'Front Plane', 'Top Plane', or a named ref plane like 'Plane1').
    On a model face (on_face=True), pick the face one of two ways:
      • face_index (PREFERRED) — the integer index of the target face from analyze_model(analysis_type='faces').
        Robust: it selects the face directly, so it works on a revolve end-cap / shaft end where a coordinate
        pick is ambiguous (the flat circular face's centre lies on the revolve axis → FACE_NOT_FOUND).
      • face_x/face_y/face_z — a point in METERS lying ON the target planar face (interior, NOT on an edge).
    Use on_face for features on existing geometry (recess/hub/keyway on a part face, a bore on a shaft end);
    plane names cannot reach model faces. face_index takes priority over face_x/y/z when >= 0.
    Optional reference_guard_json: JSON object string from capture_reference_evidence.binding — when supplied,
    the C# STA thread re-verifies full document/configuration/state/snapshot identity before writing."""
    params = {"plane": plane, "on_face": on_face,
              "face_x": face_x, "face_y": face_y, "face_z": face_z}
    if face_index >= 0:
        params["face_index"] = face_index
    if reference_guard_json:
        try:
            guard_obj = json.loads(reference_guard_json)
        except Exception as ex:
            _fail(f"FAILED | INVALID_PARAMETER | reference_guard_json is not valid JSON: {ex}")
        if not isinstance(guard_obj, dict):
            _fail("FAILED | INVALID_PARAMETER | reference_guard_json must be a JSON object")
        params["reference_guard"] = guard_obj
    return _call("create_sketch", params)


# ---------------------------------------------------------------------------
# Tool: exit_sketch
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def exit_sketch() -> str:
    """Exit the active sketch and rebuild the document.

    Use when a standalone sketch is the final modeling operation. Feature-creating tools already
    consume/exit their profile sketches automatically. Calling with no active sketch is a verified
    no-change completion; a successful exit increments state_version."""
    return _call("exit_sketch", {})


# ---------------------------------------------------------------------------
# Tool: add_sketch_entity
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_sketch_entity(
    entity_type: Literal["rectangle", "circle", "line", "arc", "arc_3point", "arc_center", "ellipse", "spline", "slot", "slot_arc", "point", "fillet", "chamfer"],
    x: float = 0.0,
    y: float = 0.0,
    x1: float = 0.0,
    y1: float = 0.0,
    x2: float = 0.0,
    y2: float = 0.0,
    xm: float = 0.0,
    ym: float = 0.0,
    cx: float = 0.0,
    cy: float = 0.0,
    radius: float = 0.0,
    width: float = 0.0,
    slot_length_type: Literal["center_to_center", "overall"] = "center_to_center",
    vx: float = 0.0,
    vy: float = 0.0,
    distance: float = 0.0,
    direction: float = 0.0,
    points: str = "[]",
    closed: bool = False,
    construction: bool = False,
    merge_endpoints: bool = False,
) -> str:
    """Add a sketch entity to the active sketch.
    entity_type='rectangle':  uses x1,y1 (first corner) and x2,y2 (opposite corner).
    entity_type='circle':     uses cx,cy (center) and radius.
    entity_type='line':       uses x1,y1 (start) and x2,y2 (end).
    entity_type='arc'/'arc_3point': uses x1,y1 (start), x2,y2 (end), xm,ym (mid-arc point) — a 3-point
                              arc (Create3PointArc). Unambiguous for exact 180° semicircles and >180°
                              major arcs because (xm,ym) lies ON the arc itself. All sketch drawing runs
                              inside AddToDB=True + DisplayWhenAdded=False so SW auto-inference never
                              silently snaps exact coordinates.
    entity_type='arc_center': uses cx,cy (exact center), x1,y1 (start), x2,y2 (end) and optional
                              direction. PREFER this over 'arc' whenever the exact centre/radius are
                              known: it guarantees the radius, and the 3-point fit is unreliable on
                              shallow or near-collinear arcs.
    entity_type='ellipse':    uses cx,cy (center), x1,y1 (a point on the MAJOR axis), x2,y2 (a point
                              on the MINOR axis).
    entity_type='spline':     uses points — a JSON array STRING of flat through-points
                              '[x1,y1,x2,y2,...]' (>= 2 points), round-tripped via CreateSpline3.
                              Pass closed=True to close the NURBS loop smoothly.
    entity_type='slot':       straight slot — x1,y1 and x2,y2 (arc centers or overall ends per
                              slot_length_type='center_to_center'|'overall') and width (> 0 meters).
    entity_type='slot_arc':   3-point arc slot — x1,y1 (start), x2,y2 (end), xm,ym (mid-arc) and width (> 0).
    entity_type='fillet':     uses vx,vy (vertex to round) and radius.
    entity_type='chamfer':    uses vx,vy (vertex to cut) and distance.
    direction: only for 'arc_center' — sweep sense from start to end. OMIT IT (or pass 0) for the
               MINOR (<=180°) arc, which a corner round virtually always is; a wrong explicit sign
               SILENTLY draws the >180° complement. Pass +1 (CCW) or -1 (CW) only for a deliberate
               major sweep (a round-trip replays analyze's 'dir' verbatim).
    construction: True makes the entity CONSTRUCTION/reference geometry — it guides the profile but
               adds no edge. Mirrors analyze_model's per-segment 'construction' flag.

    This tool MIRRORS analyze_model 1:1 — every segment it emits (line, arc/circle, ellipse, spline,
    with cx/cy/x1/y1/x2/y2/radius/points/construction, and 'dir' on partial arcs) maps onto an
    entity_type here, so an analyzed sketch rebuilds without dropping or simplifying a curve.
    On COMPLETED the result carries result_geometry: what SolidWorks actually created, READ BACK
    rather than echoed — check the radius/endpoints against your intent before moving on.
    Rebuilding from exact coordinates: do NOT add coincident constraints between segments. Shared
    endpoint coordinates already close the profile, and a constraint that fails rolls the sketch back.
    All coordinates in METERS."""
    return _call(
        "add_sketch_entity",
        {
            "entity_type": entity_type,
            "x": x, "y": y,
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "xm": xm, "ym": ym,
            "cx": cx, "cy": cy, "radius": radius,
            "width": width,
            "slot_length_type": slot_length_type,
            "vx": vx, "vy": vy,
            "distance": distance,
            "direction": direction,
            "points": json.loads(points) if points else [],
            "closed": closed,
            "construction": construction,
            **({"merge_endpoints": True} if merge_endpoints else {}),
        },
    )


@mcp.tool(structured_output=False)
def create_3d_sketch() -> str:
    """Open a new 3D sketch (Stage S1: Insert3DSketch) in the active PART.

    Exits any active 2D sketch first. Returns the runtime 3D sketch name in activeSketch (e.g.
    3DSketch1 / 3D草图1). Add 3D lines, splines, 3-point arcs, or points via add_3d_sketch_entity,
    then close with exit_sketch."""
    return _call("create_3d_sketch", {})


@mcp.tool(structured_output=False)
def add_3d_sketch_entity(
    entity_type: Literal["line", "spline", "arc_3point", "point"],
    x: float = 0.0,
    y: float = 0.0,
    z: float = 0.0,
    x1: float = 0.0,
    y1: float = 0.0,
    z1: float = 0.0,
    x2: float = 0.0,
    y2: float = 0.0,
    z2: float = 0.0,
    xm: float = 0.0,
    ym: float = 0.0,
    zm: float = 0.0,
    points: str = "[]",
    construction: bool = False,
) -> str:
    """Add a 3D entity to the active 3D sketch (all coordinates in METERS).

    entity_type='line':       uses x1,y1,z1 to x2,y2,z2.
    entity_type='spline':     uses points — JSON array string '[x1,y1,z1,x2,y2,z2,...]' (>= 2 pts, multiple of 3).
    entity_type='arc_3point': uses x1,y1,z1 (start), x2,y2,z2 (end), xm,ym,zm (mid point).
    entity_type='point':      uses x,y,z."""
    try:
        parsed_points = json.loads(points) if points else []
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | INVALID_JSON | points: {ex}")
    return _call(
        "add_3d_sketch_entity",
        {
            "entity_type": entity_type,
            "x": x, "y": y, "z": z,
            "x1": x1, "y1": y1, "z1": z1,
            "x2": x2, "y2": y2, "z2": z2,
            "xm": xm, "ym": ym, "zm": zm,
            "points": parsed_points,
            "construction": construction,
        },
    )


@mcp.tool(structured_output=False)
def create_helix(
    defined_by: Literal["pitch_and_revolution", "height_and_revolution", "height_and_pitch"] = "pitch_and_revolution",
    pitch: Annotated[float, Field(ge=0.0, description="Pitch in METERS (required > 0 for pitch_and_revolution / height_and_pitch)")] = 0.0,
    revolutions: Annotated[float, Field(ge=0.0, description="Number of turns (required > 0 for pitch_and_revolution / height_and_revolution)")] = 0.0,
    height: Annotated[float, Field(ge=0.0, description="Total height in METERS (required > 0 for height_and_revolution / height_and_pitch)")] = 0.0,
    start_angle_deg: float = 0.0,
    clockwise: bool = False,
    reverse: bool = False,
    taper_angle_deg: Annotated[float, Field(ge=0.0, lt=90.0)] = 0.0,
    taper_outward: bool = False,
    base_sketch: str = "",
) -> str:
    """Create a Helix curve (Stage S1: IModelDoc2.InsertHelix) from the active circle sketch or base_sketch.

    Returns the runtime Helix feature name in `features[0]` (localized by SolidWorks UI language, e.g.
    'Helix/Spiral1' in EN or '螺旋线/涡状线1' in ZH — always pass the returned runtime name as `path_sketch`
    to `extrude_feature(feature_type='sweep')` rather than hardcoding a localized guess)."""
    params = {
        "defined_by": defined_by,
        "pitch": pitch,
        "revolutions": revolutions,
        "height": height,
        "start_angle_deg": start_angle_deg,
        "clockwise": clockwise,
        "reverse": reverse,
        "taper_angle_deg": taper_angle_deg,
        "taper_outward": taper_outward,
    }
    if base_sketch and base_sketch.strip():
        params["base_sketch"] = base_sketch.strip()
    return _call("create_helix", params)


# ---------------------------------------------------------------------------
# Tool: add_sketch_entities (batch)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_sketch_entities(segments: str) -> str:
    """Add MANY sketch entities to the active sketch in ONE call (the batch form of
    add_sketch_entity — prefer this whenever a profile has more than ~3 segments).
    segments: a JSON array STRING of entity records, each record = add_sketch_entity's
    parameters for one entity, e.g.
      '[{"entity_type":"line","x1":0,"y1":0,"x2":0.05,"y2":0},
        {"entity_type":"arc_center","cx":0.05,"cy":0.005,"x1":0.05,"y1":0,"x2":0.055,"y2":0.005},
        {"entity_type":"circle","cx":0.02,"cy":0.02,"radius":0.004,"construction":true}]'
    Corner rounds / fillet arcs: use arc_center WITHOUT "direction" — the tool then draws the
    MINOR (<=180°) arc deterministically (an explicit wrong sign silently draws the 270°
    complement); pass direction ±1 only for a deliberate major arc.
    Supported entity_type values and their parameters are IDENTICAL to add_sketch_entity
    (rectangle/circle/line/arc/arc_center/ellipse/spline/fillet/chamfer; per-record
    'construction': true supported; one difference: a 'spline' record's "points" is a plain
    JSON array [x1,y1,x2,y2,...], not a nested string). Segments are created in array order —
    list a profile's segments in contour order with EXACT shared endpoints (no coincident
    constraints needed).
    NOT transactional: on the first failing record the call returns FAILED naming segments[i]
    and how many earlier records were created — those remain in the sketch.
    On COMPLETED, result_geometry echoes {segment_count, counts per entity_type} (compact —
    NO per-segment geometry echo; read back with analyze_model(sketch, name=...) if needed).
    All coordinates in document units (meters)."""
    return _call("add_sketch_entities", {"segments": json.loads(segments) if segments else []})


# ---------------------------------------------------------------------------
# Tool: add_sketch_constraint
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_sketch_constraint(
    constraint_type: Literal[
        "horizontal", "vertical", "fix", "fix_center", "lock_arc_polar", "anchor_to_ref_point",
        "coincident", "pierce", "parallel",
        "perpendicular", "tangent", "equal", "midpoint",
        "concentric", "collinear", "fully_define", "auto_dimension", "apply_sketch_intent",
    ],
    px1: float = 0.0,
    py1: float = 0.0,
    px2: float = 0.0,
    py2: float = 0.0,
    entity_type1: Literal["SKETCHSEGMENT", "SKETCHPOINT", "EXTSKETCHPOINT"] = "SKETCHSEGMENT",
    entity_type2: Literal["SKETCHSEGMENT", "SKETCHPOINT"] = "SKETCHSEGMENT",
    entity_index1: int = -1,
    entity_index2: int = -1,
    entity_name1: str = "",
    entity_name2: str = "",
    lock_center: bool = True,
    lock_angles: bool = True,
    intent_json: str = "",
) -> str:
    """Apply a geometric constraint or native solver pass to the active sketch (works across Front/Top/Right/offset/face planes).
    constraint_type:
      - 'apply_sketch_intent': Phase 8 sandboxed batch replay of sketch geometric constraints and driving dimensions
        using `intent_json='{"eids":["e1",...],"constraints":[{"type":"...","refs":[{"eid":"e1","point":"whole|start|end|center|mid"}]}],"dimensions":[{"type":"...","value":0.01,"refs":[...]}],"rollback_tol_m":1e-6}'`.
        Applies each item inside a frozen <= 1e-6 m single-item rollback sandbox (deleting any relation/dimension
        causing over_defined/no_solution/invalid_solution or >1e-6 m vertex drift) and returns `design_intent_metrics`.
      - 'auto_dimension': runs SolidWorks native auto-dimensioning (dimensions only, no extra relations).
        RECOMMENDED for preserving exact imported/rebuilt geometry (e.g. tangent arc chains / splines):
        unlike 'fully_define', it does not add inferred geometric relations that can shift tangent arc joints.
        Note on open/periodic splines: SolidWorks leaves 2 translational DOFs on a spline after 'auto_dimension';
        lock ONE control/endpoint with constraint_type='fix' and entity_type1='SKETCHPOINT' (NEVER apply 'fix'
        to the entire spline SKETCHSEGMENT, which causes over_defined).
      - 'fully_define': runs SolidWorks native FullyDefineSketch (adds geometric relations + driving dimensions;
        may subtly shift tangent arc joints when SolidWorks infers extra relations).
      - 'horizontal', 'vertical', 'fix', 'fix_center', 'lock_arc_polar', 'anchor_to_ref_point': single entity
        (pass entity_index1 >= 0, entity_name1, OR sketch coords px1, py1; lock_arc_polar uses lock_center/lock_angles).
      - 'coincident', 'pierce', 'parallel', 'perpendicular', 'tangent', 'equal', 'midpoint', 'concentric', 'collinear':
        two entities (pass entity_index1/entity_index2 >= 0 OR sketch coords px1/py1 & px2/py2).
    entity_index1/2 (optional, v0.9.14): 0-based segment index from analyze_model(sketch) — view/plane-invariant.
    All coordinates in 2D sketch meters (automatically transformed to 3D model space via ModelToSketchTransform.Inverse)."""
    params = {
        "constraint_type": constraint_type,
        "px1": px1, "py1": py1,
        "px2": px2, "py2": py2,
        "entity_type1": entity_type1,
        "entity_type2": entity_type2,
    }
    if entity_index1 >= 0:
        params["entity_index1"] = entity_index1
    if entity_index2 >= 0:
        params["entity_index2"] = entity_index2
    if entity_name1:
        params["entity_name1"] = entity_name1
    if entity_name2:
        params["entity_name2"] = entity_name2
    if constraint_type == "lock_arc_polar":
        params["lock_center"] = bool(lock_center)
        params["lock_angles"] = bool(lock_angles)
    if intent_json:
        params["intent_json"] = intent_json
    return _call("add_sketch_constraint", params)


# ---------------------------------------------------------------------------
# Tool: add_dimension
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_dimension(
    px: float = 0.0,
    py: float = 0.0,
    value: Annotated[float, Field(ge=0, description="Dimension value in METERS (e.g. 0.05 = 50mm; 0 keeps current geometric value)")] = 0.0,
    label_offset_x: float = 0.0,
    label_offset_y: float = -0.015,
    entity_index: int = -1,
    entity_index2: int = -1,
) -> str:
    """Apply a smart dimension to a sketch segment (or pair of segments) in the active sketch.
    Works across Front, Top, Right, offset planes, inclined faces, and flipped frames (v0.9.14):
      - Pass entity_index >= 0 (0-based index from analyze_model(sketch)) for view/coordinate-independent selection
        (plus optional entity_index2 >= 0 for two-entity distance/angle dimensions); OR
      - Pass 2D sketch coords (px, py) on or near the target segment (matched in 2D sketch space and
        label position automatically transformed to 3D model space via ModelToSketchTransform.Inverse).
      - Pass value > 0 (meters) to drive the dimension, or 0 to keep the current geometric value."""
    params = {
        "px": px, "py": py, "value": value,
        "label_offset_x": label_offset_x, "label_offset_y": label_offset_y,
    }
    if entity_index >= 0:
        params["entity_index"] = entity_index
    if entity_index2 >= 0:
        params["entity_index2"] = entity_index2
    return _call("add_dimension", params)


# ---------------------------------------------------------------------------
# Tool: extrude_feature
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def extrude_feature(
    depth: Annotated[float, Field(
        ge=0, description="Extrusion depth in METERS (required > 0 for boss/cut)")] = 0.0,
    feature_type: Literal["boss", "cut", "revolve", "sweep", "loft"] = "boss",
    angle: Annotated[float, Field(
        gt=0, le=360, description="Revolve angle in DEGREES")] = 360.0,
    revolve_type: Literal["one_direction", "mid_plane", "two_direction"] = "one_direction",
    angle2: Annotated[float, Field(
        ge=0, le=360, description="Second-direction revolve angle in DEGREES (two_direction only)")] = 0.0,
    axis_x1: float = 0.0,
    axis_y1: float = 0.0,
    axis_x2: float = 0.0,
    axis_y2: float = 0.001,
    axis_name: str = "",
    path_sketch: str = "",
    profiles: str = "[]",
    reverse: bool = False,
    through: bool = False,
    up_to_next: bool = False,
    through_all_both: bool = False,
    up_to_face_index: int = -1,
    offset_from_surface: bool = False,
    offset_reverse: bool = False,
    translate_surface: bool = False,
    from_offset: float = 0.0,
    from_offset_reverse: bool = False,
    up_to_body_index: Annotated[int, Field(ge=-1, description="Boss only: terminate at the WHOLE solid body with this analyze_model(bodies) index; -1 = off")] = -1,
    mid_plane: bool = False,
    flip_side_to_cut: bool = False,
    draft_angle_deg: Annotated[float, Field(ge=0.0, lt=90.0, description="Draft angle in DEGREES (boss/cut only; 0 = off)")] = 0.0,
    draft_outward: bool = False,
    depth2: Annotated[float, Field(ge=0.0, description="Second-direction blind extrusion depth in METERS (boss/cut only; 0 = single direction; conflicts with mid_plane)")] = 0.0,
    allow_direction_recovery: bool = True,
    operation: Literal["boss", "cut"] = "boss",
    thin: bool = False,
    thin_type: Literal["one_direction", "opposite_direction", "mid_plane", "two_direction"] = "one_direction",
    thin_thickness: Annotated[float, Field(ge=0, description="Thin-wall thickness in METERS; required > 0 when thin=True. For thin_type='mid_plane' this is the TOTAL thickness")] = 0.0,
    thin_thickness2: Annotated[float, Field(ge=0, description="Second-direction thickness in METERS; required > 0 only for thin_type='two_direction'")] = 0.0,
    guide_curves: str = "",
    circular_diameter: Annotated[float, Field(ge=0.0, description="Sweep only: native circular-profile pipe diameter in METERS (0 = disabled; when > 0, no profile sketch is required)")] = 0.0,
    closed_loft: bool = False,
    maintain_tangency: bool = False,
    start_tangency: Literal["none", "normal_to_profile", "default"] = "none",
    end_tangency: Literal["none", "normal_to_profile", "default"] = "none",
    start_tangent_length: Annotated[float, Field(gt=0.0)] = 1.0,
    end_tangent_length: Annotated[float, Field(gt=0.0)] = 1.0,
    reverse_start_tangent: bool = False,
    reverse_end_tangent: bool = False,
    merge_result: bool = True,
    region_indices: str = "",
    twist_ctrl: str = "",
    twist_angle: float = 0.0,
    target_bodies: str = "",
    via_boss_then_subtract: bool = False,
) -> str:
    """Extrude/feature the active sketch profile.
    feature_type='boss' (default): solid extrusion, requires depth.
    feature_type='cut': material removal, requires depth and existing solid body.
    feature_type='revolve': solid of revolution — angle in DEGREES (default 360 = full revolve); axis defined by axis_x1/y1 to axis_x2/y2 (midpoint of that segment selects the centerline).
        operation='cut' selects FeatureRevolve2's official IsCut flag; default boss.
    THIN FEATURES (boss/cut extrude and boss/cut revolve): thin=True enables a thin wall.
        thin_type='one_direction' (default), 'opposite_direction', 'mid_plane', or 'two_direction'.
        thin_thickness is in METERS and must be > 0; for 'mid_plane' it is the TOTAL thickness.
        thin_thickness2 is required > 0 ONLY for 'two_direction'. An OPEN profile is supported for
        typical thin walls. Thin cut on sheet metal (Normal Cut) is explicitly unsupported.
    feature_type='sweep': sweeps profile along a path — requires path_sketch (name of the path sketch).
        Optional twist_ctrl ('follow_path'|'keep_normal_constant'|'constant_twist_along_path'|'normal_constant_twist_along_path')
        and twist_angle (radians, e.g. 2*pi*10 for a 10-turn spring) enable native twisted sweeps.
    feature_type='loft': lofts through multiple profiles — requires profiles (JSON array of sketch names, e.g. '[\"Sketch1\",\"Sketch2\"]').
    END CONDITION (boss/cut) — MUTUALLY EXCLUSIVE: pick AT MOST ONE; depth is required only for BLIND or mid_plane:
      through=True          ONE-SIDED through-all (+normal, or -normal with reverse=True); depth ignored.
                            WARNING: if a solid straddles the sketch plane, through=True cuts ONLY ONE SIDE
                            and still returns COMPLETED — use through_all_both=True instead!
      through_all_both=True TWO-SIDED through-all (cuts/extrudes BOTH directions from the sketch plane);
                            depth ignored. MUTUALLY EXCLUSIVE with through=True (pass ONLY through_all_both=True).
      up_to_next=True       terminate at the next body face along extrusion direction.
      up_to_face_index >= 0 terminates exactly ON that model face (index from
                            analyze_model('faces'), same indexing as create_sketch face_index);
                            depth ignored unless offset_from_surface=True (swEndCondOffsetFromSurface,
                            depth = offset distance in meters; optional offset_reverse=True flips
                            offset side, translate_surface=True translates instead of true offset). -1 (default) = off.
      from_offset > 0: swStartOffset start-plane offset in meters (optional from_offset_reverse=True).
      region_indices: 'all', JSON int array '[0,1,...]', or JSON region_anchors. Legacy anchors carry
                            center [x,y,z] (m, model space), edge_count, perimeter (m). SW anchors also carry
                            interior_point [u,v] (m, sketch-local strict interior point), min_clearance (m),
                            sketch_frame (model-space origin/xdir/ydir/normal) and ordered loops (outer first,
                            then holes; edges have curve_id, start_param/end_param/u_min/u_max/reversed and
                            start_uv/end_uv). Selection matches by sketch-local interior_point containment and
                            fails closed with anchor_unresolved when unresolved (no whole-sketch fallback).
      up_to_body_index >= 0 BOSS ONLY: terminate against the WHOLE target body from
                            analyze_model('bodies'), not one face's extension. The body is selected
                            as SOLIDBODY at mark=1 and UseFeatScope=false. Conflicts with all other
                            end conditions. If the target lies on the opposite side, flip reverse once.
      mid_plane=True        SYMMETRIC about the sketch plane; depth is the TOTAL width.
    reverse (boss/cut): flip the direction — needed when a cut/boss sketched on a part FACE has its
        material on the opposite side from the default. DIRECTION IS THE SILENT ONE: a feature built
        on the wrong side leaves volume, area and topology identical (recipe R6b/R14), so bind the
        sketch plane to a face explicitly and read one coordinate back afterwards.
    flip_side_to_cut (cut only): True removes material OUTSIDE the sketch contour (FeatureCut4 Flip).
    draft_angle_deg + draft_outward (boss/cut): native taper angle in DEGREES (0 = off; < 90°).
    depth2 (boss/cut): asymmetric second-direction blind depth in METERS (> 0 enables two-direction
        extrude with D1=depth and D2=depth2; conflicts with mid_plane).
    Sheet metal: a 'cut' on a sheet-metal body (holes after a bend included) is handled
        automatically — Normal Cut, inserted before the Flat-Pattern; no special params.
    On COMPLETED the result carries result_geometry {volume, faces, edges} after the feature — verify
        the step from that rather than a separate analyze_model.
    Exits sketch mode automatically before executing."""
    if through and through_all_both:
        _fail(
            "FAILED | INVALID_PARAMETER | through=True and through_all_both=True are mutually exclusive — "
            "pass ONLY through_all_both=True for two-sided through-all cut/boss."
        )
    params = {
        "depth": depth,
        "feature_type": feature_type,
        "angle": angle,
        "revolve_type": revolve_type,
        "angle2": angle2,
        "axis_x1": axis_x1, "axis_y1": axis_y1,
        "axis_x2": axis_x2, "axis_y2": axis_y2,
        "path_sketch": path_sketch,
        "profiles": profiles,
        "reverse": reverse,
        "through": through,
        "up_to_next": up_to_next,
        "through_all_both": through_all_both,
        "up_to_face_index": up_to_face_index,
        "offset_from_surface": offset_from_surface,
        "offset_reverse": offset_reverse,
        "translate_surface": translate_surface,
        "from_offset": from_offset,
        "from_offset_reverse": from_offset_reverse,
        "up_to_body_index": up_to_body_index,
        "mid_plane": mid_plane,
    }
    if twist_ctrl:
        params["twist_ctrl"] = twist_ctrl
    if twist_angle != 0.0:
        params["twist_angle"] = twist_angle
    if flip_side_to_cut:
        params["flip_side_to_cut"] = True
    if draft_angle_deg > 0:
        params["draft_angle_deg"] = draft_angle_deg
    if draft_outward:
        params["draft_outward"] = True
    if depth2 > 0:
        params["depth2"] = depth2
    if feature_type == "cut" and not allow_direction_recovery:
        params["allow_direction_recovery"] = False
    if feature_type in ("revolve", "sweep") and operation == "cut":
        params["operation"] = "cut"
    if feature_type == "sweep" and operation == "cut" and via_boss_then_subtract:
        params["via_boss_then_subtract"] = True
    if thin:
        params.update({
            "thin": True,
            "thin_type": thin_type,
            "thin_thickness": thin_thickness,
        })
        if thin_type == "two_direction":
            params["thin_thickness2"] = thin_thickness2
    if feature_type in ("sweep", "loft"):
        if guide_curves and guide_curves.strip():
            params["guide_curves"] = guide_curves.strip()
    if feature_type in ("boss", "cut") and region_indices and region_indices.strip():
        params["region_indices"] = region_indices.strip()
    if feature_type == "cut" and target_bodies and target_bodies.strip():
        params["target_bodies"] = target_bodies.strip()
    if feature_type == "revolve" and axis_name and axis_name.strip():
        params["axis_name"] = axis_name.strip()
    if feature_type in ("boss", "revolve", "sweep", "loft") and not merge_result:
        params["merge_result"] = False
    if feature_type == "sweep" and circular_diameter > 0:
        params["circular_diameter"] = circular_diameter
    if feature_type == "loft":
        if closed_loft:
            params["closed_loft"] = True
        if maintain_tangency:
            params["maintain_tangency"] = True
        if start_tangency != "none":
            params["start_tangency"] = start_tangency
            params["start_tangent_length"] = start_tangent_length
            if reverse_start_tangent:
                params["reverse_start_tangent"] = True
        if end_tangency != "none":
            params["end_tangency"] = end_tangency
            params["end_tangent_length"] = end_tangent_length
            if reverse_end_tangent:
                params["reverse_end_tangent"] = True
    return _call("extrude_feature", params)


# ---------------------------------------------------------------------------
# Tool: create_hole_wizard (v0.2.7 #10 — IFeatureManager.HoleWizard5)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def create_hole_wizard(
    hole_type: Literal["tap", "counterbore", "countersink", "hole"] = "tap",
    size: str = "M6",
    standard: Literal["iso", "ansi_metric", "din", "gb"] = "iso",
    through: bool = True,
    depth: Annotated[float, Field(ge=0.0, description="Hole depth in METERS (required > 0 when through=False)")] = 0.0,
    diameter: Annotated[float, Field(ge=0.0, description="Optional override hole/tap-drill diameter in METERS (0 = auto ISO default from size)")] = 0.0,
    thread_depth: Annotated[float, Field(ge=0.0, description="Optional tap thread depth in METERS when through=False (0 = SW default)")] = 0.0,
    face_index: int = -1,
    x: float = 0.0,
    y: float = 0.0,
    z: float = 0.0,
) -> str:
    """Create a standard Hole Wizard feature (IFeatureManager.HoleWizard5) on a planar face.
    hole_type: 'tap' (tapped thread hole, e.g. size='M6'), 'counterbore' (socket head cap, size='M6'),
        'countersink' (flat head screw, size='M6'), or 'hole' (drill size, e.g. size='6.0').
    standard: 'iso' (default) | 'ansi_metric' | 'din' | 'gb'.
    Placement: pass face_index (from analyze_model('faces'), preferred) + (x, y, z) on the face
        (projected onto the face via GetClosestPointOn), or (x, y, z) directly on the face."""
    params = {
        "hole_type": hole_type,
        "size": size,
        "standard": standard,
        "through": through,
        "depth": depth,
        "face_index": face_index,
        "x": x, "y": y, "z": z,
    }
    if diameter > 0:
        params["diameter"] = diameter
    if thread_depth > 0:
        params["thread_depth"] = thread_depth
    return _call("create_hole_wizard", params)


# ---------------------------------------------------------------------------
# Tool: surface_feature (Stage S3)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def surface_feature(
    feature_type: Literal["extrude", "revolve", "loft", "sweep", "planar", "offset", "extend", "fill", "boundary", "projected_curve", "intersection_curve", "ruled_surface"],
    depth: Annotated[float, Field(ge=0, description="Surface extrude depth in METERS")] = 0.0,
    reverse: bool = False,
    mid_plane: bool = False,
    cap_ends: bool = False,
    sketch_name: str = "",
    angle: Annotated[float, Field(gt=0, le=360, description="Surface revolve angle in DEGREES")] = 360.0,
    axis_x1: float = 0.0,
    axis_y1: float = 0.0,
    axis_x2: float = 0.0,
    axis_y2: float = 0.001,
    profiles: str = "",
    path_sketch: str = "",
    guide_curves: str = "",
    closed_loft: bool = False,
    maintain_tangency: bool = False,
    start_tangency: Literal["none", "normal_to_profile", "default", "direction_vector", "tangent", "g1", "curvature", "g2"] = "none",
    end_tangency: Literal["none", "normal_to_profile", "default", "direction_vector", "tangent", "g1", "curvature", "g2"] = "none",
    start_tangent_length: Annotated[float, Field(gt=0, description="Boundary start tangent weight (default 1.0)")] = 1.0,
    end_tangent_length: Annotated[float, Field(gt=0, description="Boundary end tangent weight (default 1.0)")] = 1.0,
    start_draft_angle_deg: float = 0.0,
    end_draft_angle_deg: float = 0.0,
    distance: Annotated[float, Field(ge=0, description="Offset/Extend distance in METERS")] = 0.0,
    surface_body: str = "",
    surface_bodies: str = "",
    sketches: str = "",
    planes: str = "",
    face_indices: str = "",
    offset_direction: str = "",
    edge_indices: str = "",
    extend_linear: bool = False,
    boundaries: str = "",
    constraint_curves: str = "",
    resolution: Annotated[int, Field(ge=1, le=5, description="Filled surface resolution (default 3)")] = 3,
    optimize_surface: bool = True,
    try_to_form_solid: bool = False,
    merge_result: bool = False,
    direction2_curves: str = "",
    profile_edge_indices: str = "",
    dir2_edge_indices: str = "",
    wants_solid: bool = False,
    merge_body: bool = True,
    ruled_type: Literal["tangent", "normal", "tapered", "perpendicular", "sweep"] = "normal",
    flip_pull: bool = False,
    trim_and_knit: bool = False,
    connect_surface: bool = True,
    angle_deg: float = 0.0,
) -> str:
    """Create a native SolidWorks surface body or 3D curve (Stage S3 + Stage S5 + Wave S5-D).
    feature_type:
      - 'extrude': FeatureExtruRefSurface3 from active sketch or sketch_name (depth > 0 m; optional reverse/mid_plane/cap_ends).
      - 'revolve': surface revolve around axis (axis_x1,axis_y1)-(axis_x2,axis_y2) by angle degrees.
      - 'loft': InsertLoftRefSurface2 across >=2 profiles JSON array (optional guide_curves JSON array at Mark=2, closed_loft, tangency).
      - 'sweep': InsertSweepSurface2 of profile (active or sketch_name) along path_sketch (optional guide_curves).
      - 'planar': InsertPlanarRefSurface from a closed planar sketch (active or sketch_name).
      - 'offset' (Stage S5): InsertOffsetSurface on surface_body or face_indices by distance >= 0 m (0 = copy surface).
      - 'extend' (Stage S5): InsertExtendSurface on surface_body or edge_indices by distance > 0 m (extend_linear=False SameSurface / True Linear).
      - 'fill' (Stage S5): InsertFillSurface2 across closed boundaries (sketch/3D sketch names) or edge_indices.
      - 'boundary' (Stage S5 + S5-D + v0.16.2): InsertNetBlend2 (Boundary-Surface) across >= 2 Direction-1 profiles OR 1 Direction-1 + >= 1 Direction-2 curves (`direction2_curves`, `profile_edge_indices`, `dir2_edge_indices`), with G1/G2 `start_tangency`/`end_tangency`, optional `wants_solid`/`merge_body`.
      - 'projected_curve' (Wave S5-D): InsertProjectedSketch2 (Sketch-on-Sketch via sketches=[sk1,sk2], or Sketch-on-Face via sketch_name + surface_body/face_indices).
      - 'intersection_curve' (Wave S5-D): Sketch3DIntersections across intersecting surface_bodies, planes, and/or face_indices.
      - 'ruled_surface' (v0.15.5): InsertRuledSurfaceFromEdge (`ruled_type`: tangent|normal|tapered|perpendicular|sweep, `depth` m, `angle_deg`, `flip_pull`, `trim_and_knit`, `connect_surface`).
    Returns the new sheet body or curve feature runtime name in cadState.features[0]."""
    params: dict = {"feature_type": feature_type}
    if sketch_name and sketch_name.strip():
        params["sketch_name"] = sketch_name.strip()
    if feature_type == "extrude":
        params.update({
            "depth": depth,
            "reverse": reverse,
            "mid_plane": mid_plane,
            "cap_ends": cap_ends,
        })
    elif feature_type == "revolve":
        params.update({
            "angle": angle,
            "axis_x1": axis_x1,
            "axis_y1": axis_y1,
            "axis_x2": axis_x2,
            "axis_y2": axis_y2,
        })
    elif feature_type == "loft":
        params["profiles"] = profiles
        if guide_curves and guide_curves.strip():
            params["guide_curves"] = guide_curves.strip()
        if closed_loft:
            params["closed_loft"] = True
        if maintain_tangency:
            params["maintain_tangency"] = True
        if start_tangency != "none":
            params["start_tangency"] = start_tangency
        if end_tangency != "none":
            params["end_tangency"] = end_tangency
    elif feature_type == "sweep":
        params["path_sketch"] = path_sketch
        if guide_curves and guide_curves.strip():
            params["guide_curves"] = guide_curves.strip()
    elif feature_type == "offset":
        params["distance"] = distance
        params["reverse"] = reverse
        if surface_body and surface_body.strip():
            params["surface_body"] = surface_body.strip()
        if face_indices and face_indices.strip():
            params["face_indices"] = face_indices.strip()
        if offset_direction and offset_direction.strip():
            params["offset_direction"] = offset_direction.strip()
    elif feature_type == "extend":
        params["distance"] = distance
        params["extend_linear"] = extend_linear
        if surface_body and surface_body.strip():
            params["surface_body"] = surface_body.strip()
        if edge_indices and edge_indices.strip():
            params["edge_indices"] = edge_indices.strip()
        if constraint_curves and constraint_curves.strip():
            params["constraint_curves"] = constraint_curves.strip()
    elif feature_type == "fill":
        params["resolution"] = resolution
        params["optimize_surface"] = optimize_surface
        params["try_to_form_solid"] = try_to_form_solid
        params["merge_result"] = merge_result
        if boundaries and boundaries.strip():
            params["boundaries"] = boundaries.strip()
        if edge_indices and edge_indices.strip():
            params["edge_indices"] = edge_indices.strip()
        if constraint_curves and constraint_curves.strip():
            params["constraint_curves"] = constraint_curves.strip()
    elif feature_type == "boundary":
        if profiles and profiles.strip():
            params["profiles"] = profiles.strip()
        if profile_edge_indices and profile_edge_indices.strip():
            params["profile_edge_indices"] = profile_edge_indices.strip()
        if dir2_edge_indices and dir2_edge_indices.strip():
            params["dir2_edge_indices"] = dir2_edge_indices.strip()
        params["wants_solid"] = wants_solid
        params["merge_body"] = merge_body
        d2 = (direction2_curves or guide_curves or "").strip()
        if d2:
            params["direction2_curves"] = d2
        if start_tangency != "none":
            params["start_tangency"] = start_tangency
            params["start_tangent_length"] = start_tangent_length
            if abs(start_draft_angle_deg) > 1e-9:
                params["start_draft_angle_deg"] = start_draft_angle_deg
        if end_tangency != "none":
            params["end_tangency"] = end_tangency
            params["end_tangent_length"] = end_tangent_length
            if abs(end_draft_angle_deg) > 1e-9:
                params["end_draft_angle_deg"] = end_draft_angle_deg
    elif feature_type == "projected_curve":
        params["reverse"] = reverse
        if sketches and sketches.strip():
            params["sketches"] = sketches.strip()
        if surface_body and surface_body.strip():
            params["surface_body"] = surface_body.strip()
        if face_indices and face_indices.strip():
            params["face_indices"] = face_indices.strip()
    elif feature_type == "intersection_curve":
        if surface_bodies and surface_bodies.strip():
            params["surface_bodies"] = surface_bodies.strip()
        if planes and planes.strip():
            params["planes"] = planes.strip()
        if face_indices and face_indices.strip():
            params["face_indices"] = face_indices.strip()
    elif feature_type == "ruled_surface":
        params.update({
            "ruled_type": ruled_type,
            "distance": distance,
            "reverse": reverse,
            "flip_pull": flip_pull,
            "trim_and_knit": trim_and_knit,
            "connect_surface": connect_surface,
            "angle_deg": angle_deg,
        })
        if surface_body and surface_body.strip():
            params["surface_body"] = surface_body.strip()
        if edge_indices and edge_indices.strip():
            params["edge_indices"] = edge_indices.strip()
        if constraint_curves and constraint_curves.strip():
            params["constraint_curves"] = constraint_curves.strip()
    return _call("surface_feature", params)


# ---------------------------------------------------------------------------
# Tool: surface_finish_feature (Stage S3)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def surface_finish_feature(
    operation: Literal["knit", "thicken", "mirror_body", "combine", "trim", "move_copy_body", "split_body", "delete_face", "surface_cut", "split_line", "move_face", "var_fillet", "dome", "delete_body", "untrim_surface", "draft", "scale"],
    surface_bodies: str = "",
    try_to_form_solid: bool = False,
    merge_entities: bool = True,
    gap_control: bool = False,
    knit_tolerance: Annotated[float, Field(gt=0, description="Knit tolerance in METERS (default 0.0001 = 0.1mm)")] = 0.0001,
    surface_body: str = "",
    thickness: Annotated[float, Field(ge=0, description="Thicken wall thickness in METERS")] = 0.0,
    side: Literal["side1", "side2", "both"] = "side1",
    fill_volume: bool = False,
    merge_result: bool = True,
    plane: str = "",
    bodies: str = "",
    merge_solids: bool = False,
    knit_surfaces: bool = False,
    combine_type: Literal["add", "subtract", "common"] = "add",
    main_body: str = "",
    tool_bodies: str = "",
    trim_tool: str = "",
    mutual: bool = False,
    keep_or_remove: Literal["keep", "remove"] = "keep",
    pick_points: str = "[]",
    face_indices: str = "[]",
    sew_surface: bool = False,
    translate_x: float = 0.0,
    translate_y: float = 0.0,
    translate_z: float = 0.0,
    rot_origin_x: float = 0.0,
    rot_origin_y: float = 0.0,
    rot_origin_z: float = 0.0,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
    rot_z_deg: float = 0.0,
    copy: bool = False,
    num_copies: Annotated[int, Field(ge=1, description="Number of copies when copy=True (default 1)")] = 1,
    tool_names: str = "[]",
    consume_cut_bodies: bool = False,
    option: Literal["delete", "delete_and_patch", "delete_and_fill"] = "delete",
    flip: bool = False,
    keep_piece_index: int = 0,
    sketch_name: str = "",
    split_type: Literal["projection", "silhouette"] = "projection",
    single_direction: bool = False,
    flip_direction: bool = False,
    move_type: Literal["offset", "translate", "rotate"] = "offset",
    distance: Annotated[float, Field(ge=0, description="Move face offset/translate distance in METERS")] = 0.0,
    angle_deg: float = 0.0,
    reverse: bool = False,
    edge_indices: str = "[]",
    radii: str = "[]",
    propagate_tangent: bool = True,
    elliptical: bool = False,
    keep_bodies: bool = False,
    scale_type: Literal["centroid", "origin", "coordinate_system"] = "centroid",
    uniform: bool = True,
    scale_factor: float = 0.0,
    scale_x: float = 0.0,
    scale_y: float = 0.0,
    scale_z: float = 0.0,
    coordinate_system: str = "",
) -> str:
    """Finish surfaces into solids or perform body-level mirror/combine/trim/move_copy_body (Stage S3+).
    operation:
      - 'knit': InsertSewRefSurface over surface_bodies JSON array; set try_to_form_solid=True to close into a solid.
      - 'thicken': FeatureBossThicken on surface_body with thickness > 0 m and side ('side1'|'side2'|'both').
      - 'mirror_body': InsertMirrorFeature2 (BMirrorBody=true) mirroring bodies JSON array across plane (canonical datum or ref plane).
      - 'combine': InsertCombineFeature (add|subtract|common) combining main_body with tool_bodies JSON array.
      - 'trim': PreTrimSurface + PostTrimSurface trimming surface(s) by trim_tool (mutual=False) or mutual surface_bodies (mutual=True), selecting regions to keep/remove via pick_points JSON [[x,y,z],...] or face_indices.
      - 'move_copy_body': InsertMoveCopyBody2 translating/rotating (and optionally copying) solid or surface bodies JSON array.
      - 'split_body': InsertSplitLine/SplitBody splitting solid/surface bodies by trim_tool/plane (optional `consume_bodies`).
      - 'delete_face': InsertDeleteFace2 removing `face_indices` with `delete_face_option` (delete|patch|fill).
      - 'surface_cut': FeatureCutSurface cutting solid body with `surface_body` (`flip_cut` reverses side).
      - 'split_line': InsertSplitLineProject (`split_type='projection'`, `sketch_name` + `face_indices`, `single_direction`) or InsertSplitLineSil (`split_type='silhouette'`, `plane` + `face_indices`, `flip_direction`).
      - 'move_face': InsertMoveFace3 (`move_type`: offset|translate|rotate, `face_indices`, `distance` m, `angle_deg`, `reverse`).
      - 'var_fillet': Variable-radius fillet across `edge_indices` and `radii` JSON arrays (`propagate_tangent`).
      - 'dome': InsertDome on `face_indices` with `distance` m (`elliptical`, `reverse`).
      - 'delete_body': InsertDeleteBody deleting `bodies` JSON array (or keeping `keep_bodies=True`).
      - 'untrim_surface' (v0.25.0): InsertUntrimSurface extending trimmed surface `face_indices` or `surface_body` (`distance` m, `merge_result`).
      - 'draft' (v0.25.0): InsertMultiFaceDraft drafting `face_indices` relative to neutral `plane` by `angle_deg` (`reverse`).
      - 'scale': InsertScale scaling `bodies` (or all solid bodies if empty) about `scale_type` ('centroid'|'origin'|'coordinate_system')."""
    params: dict = {"operation": operation}
    if operation == "knit":
        params.update({
            "surface_bodies": surface_bodies,
            "try_to_form_solid": try_to_form_solid,
            "merge_entities": merge_entities,
            "gap_control": gap_control,
            "knit_tolerance": knit_tolerance,
        })
    elif operation == "thicken":
        params.update({
            "surface_body": surface_body,
            "thickness": thickness,
            "side": side,
            "fill_volume": fill_volume,
            "merge_result": merge_result,
        })
    elif operation == "mirror_body":
        params.update({
            "plane": plane,
            "bodies": bodies,
            "merge_solids": merge_solids,
            "knit_surfaces": knit_surfaces,
        })
    elif operation == "combine":
        params.update({
            "combine_type": combine_type,
            "main_body": main_body,
            "tool_bodies": tool_bodies,
        })
    elif operation == "trim":
        params.update({
            "trim_tool": trim_tool,
            "surface_bodies": surface_bodies,
            "mutual": mutual,
            "keep_or_remove": keep_or_remove,
            "pick_points": pick_points,
            "face_indices": face_indices,
            "sew_surface": sew_surface,
        })
    elif operation == "move_copy_body":
        params.update({
            "bodies": bodies,
            "translate_x": translate_x,
            "translate_y": translate_y,
            "translate_z": translate_z,
            "rot_origin_x": rot_origin_x,
            "rot_origin_y": rot_origin_y,
            "rot_origin_z": rot_origin_z,
            "rot_x_deg": rot_x_deg,
            "rot_y_deg": rot_y_deg,
            "rot_z_deg": rot_z_deg,
            "copy": copy,
            "num_copies": num_copies,
        })
    elif operation == "split_body":
        params.update({
            "tool_names": tool_names,
            "consume_cut_bodies": consume_cut_bodies,
        })
    elif operation == "delete_face":
        params.update({
            "face_indices": face_indices,
            "option": option,
        })
    elif operation == "surface_cut":
        params.update({
            "surface_body": surface_body,
            "flip": flip,
            "keep_piece_index": keep_piece_index,
        })
    elif operation == "split_line":
        params.update({
            "split_type": split_type,
            "sketch_name": sketch_name,
            "plane": plane,
            "face_indices": face_indices,
            "single_direction": single_direction,
            "flip_direction": flip_direction,
        })
    elif operation == "move_face":
        params.update({
            "move_type": move_type,
            "face_indices": face_indices,
            "distance": distance,
            "angle_deg": angle_deg,
            "reverse": reverse,
            "translate_x": translate_x,
            "translate_y": translate_y,
            "translate_z": translate_z,
            "rot_origin_x": rot_origin_x,
            "rot_origin_y": rot_origin_y,
            "rot_origin_z": rot_origin_z,
            "rot_x_deg": rot_x_deg,
            "rot_y_deg": rot_y_deg,
            "rot_z_deg": rot_z_deg,
        })
    elif operation == "var_fillet":
        params.update({
            "edge_indices": edge_indices,
            "radii": radii,
            "propagate_tangent": propagate_tangent,
        })
    elif operation == "dome":
        params.update({
            "face_indices": face_indices,
            "distance": distance,
            "reverse": reverse,
            "elliptical": elliptical,
        })
    elif operation == "delete_body":
        params.update({
            "bodies": bodies,
            "keep_bodies": keep_bodies,
        })
    elif operation == "untrim_surface":
        params.update({
            "face_indices": face_indices,
            "surface_body": surface_body,
            "distance": distance,
            "merge_result": merge_result,
        })
    elif operation == "draft":
        params.update({
            "plane": plane,
            "face_indices": face_indices,
            "angle_deg": angle_deg,
            "reverse": reverse,
        })
    elif operation == "scale":
        params.update({
            "scale_type": scale_type,
            "uniform": uniform,
        })
        if uniform:
            params["scale_factor"] = scale_factor
        else:
            params["scale_x"] = scale_x
            params["scale_y"] = scale_y
            params["scale_z"] = scale_z
        if bodies:
            params["bodies"] = bodies
        if coordinate_system:
            params["coordinate_system"] = coordinate_system
    return _call("surface_finish_feature", params)


# ---------------------------------------------------------------------------
# Tool: create_rib
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def create_rib(
    thickness: Annotated[float, Field(gt=0, description="Rib thickness in METERS (e.g. 0.005 = 5mm)")],
    two_sided: bool = True,
    reverse_thickness_dir: bool = False,
    reverse_material_dir: bool = False,
    is_norm_to_sketch: bool = False,
) -> str:
    """Create a RIB from the ACTIVE sketch (consumes it, like extrude_feature). The rib profile
    is OPEN geometry — typically a single line (e.g. the diagonal between an L-bracket's legs);
    SolidWorks extends it to the surrounding walls and thickens it.
    thickness: rib thickness in METERS.
    two_sided: True (default) thickens symmetrically on both sides of the sketch; False = single
        side (then reverse_thickness_dir picks which side).
    reverse_material_dir: flip which side of the profile the rib material FILLS toward. Wrong
        direction is auto-recovered: if no feature results, the tool retries flipped (your
        explicit value is tried first).
    is_norm_to_sketch: False (default) = extrusion parallel to the sketch (the classic line-rib
        on a mid/symmetry plane); True = normal to the sketch.
    Draft is deliberately not exposed (grow on demand). On COMPLETED the result includes
    result_geometry {volume, faces, edges} — verify the step from this. Requires an existing
    solid body for the rib to attach to."""
    return _call(
        "create_rib",
        {
            "thickness": thickness,
            "two_sided": two_sided,
            "reverse_thickness_dir": reverse_thickness_dir,
            "reverse_material_dir": reverse_material_dir,
            "is_norm_to_sketch": is_norm_to_sketch,
        },
    )


# ---------------------------------------------------------------------------
# Tool: add_edge_feature
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_edge_feature(
    feature_type: Literal["fillet", "chamfer"],
    radius_or_distance: Annotated[float, Field(ge=0, description="Fillet radius / chamfer FIRST-face setback (D1) in METERS (e.g. 0.01 = 10mm); 0 allowed only with full_round_faces_json")],
    edge_indices: str = "",
    ex: float = 0.0,
    ey: float = 0.0,
    ez: float = 0.0,
    edges_json: str = "[]",
    chamfer_type: Literal["distance_angle", "distance_distance"] = "distance_angle",
    angle: Annotated[float, Field(gt=0, lt=90, description="Chamfer angle in DEGREES (distance_angle mode only; default 45)")] = 45.0,
    distance2: Annotated[float, Field(ge=0, description="Chamfer SECOND-face setback (D2) in METERS (distance_distance mode only; must be > 0 there)")] = 0.0,
    chamfer_flip: bool = False,
    select_all_edges: bool = False,
    edge_conditions_json: str = "",
    reference_guard_json: str = "",
    propagate_tangent: bool = True,
    keep_features: bool | None = None,
    conic_type: int = 0,
    conic_rho: float = 0.0,
    full_round_faces_json: str = "",
    resolve_only: bool = False,
    fillet_policy: Literal["legacy", "strict", "verified"] = "legacy",
    watch_targets_json: str = "",
) -> str:
    """Apply a 3D edge modifier to solid body edges (post-extrusion). Distinct from sketch fillet/chamfer.
    feature_type='fillet': rounds selected edge(s) with given radius_or_distance. Optional conic_type
      (0=Circular, 1=ConicRho, 2=ConicRadius, 3=CurvatureContinuous) + conic_rho ((0,1) for conic_type=1,
      >0 meters for conic_type=2). For full-round fillets (fillet_type=3), pass radius_or_distance=0 and
      full_round_faces_json='[[side1...],[center...],[side2...]]' (3 face-index arrays; SolidWorks marks 2/512/4).
    feature_type='chamfer': cuts a chamfer on selected edge(s). Two modes via chamfer_type:
      - 'distance_angle' (default): radius_or_distance = setback (D1), angle = the chamfer angle in DEGREES
        (default 45 → the classic equal 45° chamfer). angle is ignored in the other mode.
      - 'distance_distance': radius_or_distance = first-face setback (D1), distance2 = second-face setback
        (D2, METERS, required > 0). A distance-distance chamfer is DIRECTIONAL — if D1/D2 land on the wrong
        faces (the chamfer leans the wrong way), set chamfer_flip=True to swap the sides (FlipDirection).
    Deterministic bulk selection (mutually exclusive with edge_indices / edges_json):
      • select_all_edges=True selects EVERY current solid-body edge.
      • edge_conditions_json is a JSON object string with any of: kind='line'|'circle'|'arc'|'other';
        axis=[x,y,z] (unsigned parallel direction, LINE/CIRCLE edges); min_length/max_length in METERS;
        near=[x,y,z] plus max_distance in METERS (distance from true on-curve midpoint);
        center=[x,y,z] + center_tol, radius + radius_tol (meters, circular/arc edges);
        face_index (0-based solid face index) + optional loop='outer'|'inner'|'all' (select face boundary loop).
        Conditions are ANDed; zero matches fail before feature creation. Success echoes selection_mode,
        selected_count and selected_edge_indices in result_geometry and cadState.
    Explicit selection: edge_indices — a JSON array of integer indices from analyze_model(analysis_type='edges'),
    e.g. '[3,5]'. The execution layer selects each indexed IEdge directly with mark=1. It never proceeds
    with a missing selection. Fallback — single edge: ex/ey/ez (3D point on the edge); multiple edges:
    edges_json e.g. '[{\"ex\":0.05,\"ey\":0.05,\"ez\":0.05}]'.
    All coordinates/distances in METERS. Requires an active part document with an existing solid body.
    Failures distinguish select_edges from create_edge_feature and report selected_count/required_count;
    COM failures include hresult. A null feature AFTER complete selection is a geometry/kernel failure."""
    params = {
        "feature_type": feature_type,
        "radius_or_distance": radius_or_distance,
        "ex": ex, "ey": ey, "ez": ez,
        "edges_json": edges_json,
    }
    if edge_indices:
        params["edge_indices"] = edge_indices
    if select_all_edges:
        params["select_all_edges"] = True
    if edge_conditions_json:
        params["edge_conditions_json"] = edge_conditions_json
    if reference_guard_json:
        try:
            guard_obj = json.loads(reference_guard_json)
        except Exception as ex:
            _fail(f"FAILED | INVALID_PARAMETER | reference_guard_json is not valid JSON: {ex}")
        if not isinstance(guard_obj, dict):
            _fail("FAILED | INVALID_PARAMETER | reference_guard_json must be a JSON object")
        params["reference_guard"] = guard_obj
    params["propagate_tangent"] = propagate_tangent
    if keep_features is not None:
        params["keep_features"] = keep_features
    if feature_type == "fillet" and full_round_faces_json:
        params["full_round_faces_json"] = full_round_faces_json
    elif radius_or_distance <= 0:
        _fail("FAILED | INVALID_PARAMETER | radius_or_distance must be > 0 (unless full_round_faces_json is provided)")
    if feature_type == "fillet" and conic_type != 0:
        params["conic_type"] = conic_type
        params["conic_rho"] = conic_rho
    if resolve_only:
        params["resolve_only"] = True
    if feature_type == "fillet" and fillet_policy != "legacy":
        params["fillet_policy"] = fillet_policy
    if feature_type == "fillet" and watch_targets_json:
        params["watch_targets_json"] = watch_targets_json
    if feature_type == "chamfer":
        params["chamfer_type"] = chamfer_type
        params["angle"] = angle
        params["distance2"] = distance2
        params["chamfer_flip"] = chamfer_flip
    return _call("add_edge_feature", params)


# ---------------------------------------------------------------------------
# Tool: shell_feature
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def shell_feature(
    thickness: Annotated[float, Field(gt=0, description="Shell wall thickness in METERS")],
    outward: bool = False,
    remove_face_indices: str = "[]",
) -> str:
    """Create a shell from the active PART's existing solid body via InsertFeatureShell.
    thickness: wall thickness in METERS (>0). outward=False thickens inward; True outward.
    remove_face_indices: JSON array STRING of face indices from analyze_model(faces), e.g.
        '[2,5]'. Each is selected at mark=1; empty means no explicit remove-face selection.
    Creation is verified by a feature-tree change plus result_geometry readback. Failures
    distinguish select_remove_faces from create_shell and report selected/required counts.
    Face indices are replay indices, NOT durable topological names after upstream edits."""
    return _call("shell_feature", {"thickness": thickness, "outward": outward,
                                   "remove_face_indices": remove_face_indices})


# ---------------------------------------------------------------------------
# Tool: create_drawing
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def create_drawing(model_path: str = "") -> str:
    """Open a new SolidWorks drawing document (A3 sheet, 1:1 scale).
    model_path: optional path to the part/assembly to reference. If omitted, an empty drawing is created.
    Note: add_drawing_view requires the referenced part to be saved to disk."""
    return _call("create_drawing", {"model_path": model_path})


# ---------------------------------------------------------------------------
# Tool: add_drawing_view
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_drawing_view(
    view_type: Literal["front", "top", "right", "isometric", "back", "bottom", "left"],
    pos_x: float = 0.1,
    pos_y: float = 0.1,
    scale: Annotated[float, Field(
        gt=0, description="View scale (1.0 = 1:1)")] = 1.0,
    model_path: str = "",
    display_mode: Literal["", "hlv", "hlr", "wireframe", "shaded", "shaded_edges", "default"] = "",
) -> str:
    """Add a model view to the active drawing sheet.
    view_type: 'front', 'top', 'right', 'isometric', 'back', 'bottom', 'left'.
    pos_x/pos_y: position on the drawing sheet in meters.
    scale: view scale (default 1.0 = 1:1).
    model_path: path to the part file; if omitted, uses the first open part document.
    display_mode: view display style — 'hlv' (Hidden Lines Visible), 'hlr' (Hidden Lines Removed),
        'wireframe', 'shaded', 'shaded_edges', or 'default' (document default). Leave '' to apply the
        DRAFTING-CONVENTION default: orthographic views (front/top/right/back/bottom/left) become HLV
        (hidden lines shown for reference — but never dimension to them), isometric keeps the document
        default. Section views (add_section_view) are separate and show the cut, not hidden lines.
    Requires the part to be saved to disk (in-memory parts cannot be projected)."""
    return _call(
        "add_drawing_view",
        {"view_type": view_type, "pos_x": pos_x, "pos_y": pos_y,
            "scale": scale, "model_path": model_path, "display_mode": display_mode},
    )


# ---------------------------------------------------------------------------
# Tool: add_flat_pattern_view
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_flat_pattern_view(
    pos_x: float = 0.1,
    pos_y: float = 0.1,
    scale: Annotated[float, Field(
        gt=0, description="View scale (1.0 = 1:1)")] = 1.0,
    model_path: str = "",
    config_name: str = "",
    hide_bend_lines: bool = False,
    flip_view: bool = False,
) -> str:
    """Add a FLAT PATTERN view of a SHEET-METAL part to the active drawing — the unfolded blank with
    bend lines/notes. Sheet metal is dimensioned on its FLAT PATTERN (blank size, hole positions,
    bend lines), not on the folded orthographic views, so use this rather than them; then call
    auto_dimension_drawing.

    pos_x/pos_y: position on the drawing sheet in meters.
    scale: view scale (default 1.0 = 1:1).
    model_path: path to the sheet-metal part; if omitted, uses the first open part document.
    config_name: configuration to flatten; if omitted, the part's active configuration is used
        (falling back to 'Default').
    hide_bend_lines: hide the bend lines in the flat pattern (default False).
    flip_view: flip the flat pattern view (default False).

    The part must be sheet metal (have a Flat-Pattern feature) and saved to disk, else returns
    FLAT_PATTERN_VIEW_FAILED. Bumps state_version; result_geometry echoes {view_name, config}."""
    return _call(
        "add_flat_pattern_view",
        {"pos_x": pos_x, "pos_y": pos_y, "scale": scale, "model_path": model_path,
            "config_name": config_name, "hide_bend_lines": hide_bend_lines,
            "flip_view": flip_view},
    )


# ---------------------------------------------------------------------------
# Tool: add_drawing_dimension
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_drawing_dimension(
    px: float,
    py: float,
    value: Annotated[float, Field(gt=0, description="Dimension value in METERS")],
    label_offset_x: float = 0.0,
    label_offset_y: float = -0.015,
) -> str:
    """Add a smart dimension to a drawing view segment nearest to point (px, py).
    Works the same way as add_dimension but operates in a drawing document context.
    px/py should be on or very near the target segment in drawing sheet coordinates (meters).
    Requires an active drawing document."""
    return _call(
        "add_drawing_dimension",
        {"px": px, "py": py, "value": value, "label_offset_x": label_offset_x,
            "label_offset_y": label_offset_y},
    )


# ---------------------------------------------------------------------------
# Tool: auto_dimension_drawing
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def auto_dimension_drawing(
    all_views: bool = True,
    include_unmarked: bool = False,
    eliminate_duplicates: bool = True,
) -> str:
    """Transfer the MODEL's driving dimensions into the active drawing's views (SolidWorks 'Insert
    Model Items > Dimensions'). PREFER this over add_drawing_dimension's coordinate pick — the
    values come from the model's own parametric dimensions and are placed for you. Call it AFTER
    create_drawing + add_drawing_view(s), then verify with analyze_slddrw_test (dimension_count > 0,
    values matching the model).

    all_views: insert into all drawing views (True) or only the currently selected view (False). Default True.
    include_unmarked: also insert driving dimensions NOT marked for drawing (i.e. ALL driving dims), not just
        those flagged 'marked for drawing'. More complete but noisier. Default False — if a marked-only pass
        inserts 0 dimensions (the part's dims weren't marked for drawing), re-call with include_unmarked=True.
    eliminate_duplicates: avoid inserting the same model dimension into more than one view. Default True.

    Returns COMPLETED with result_geometry.inserted_count (the number of dimensions placed; 0 is a valid
    outcome). Requires an active drawing with at least one model view. Bumps state_version."""
    return _call(
        "auto_dimension_drawing",
        {"all_views": all_views, "include_unmarked": include_unmarked,
            "eliminate_duplicates": eliminate_duplicates},
    )


# ---------------------------------------------------------------------------
# Tool: auto_center_marks
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def auto_center_marks(
    include_slots: bool = True,
    extended_lines: bool = True,
) -> str:
    """Automatically place center marks (with extended centerlines) on every hole/slot in every
    model view of the active drawing (SolidWorks 'Auto Insert > Center Marks'). This is the robust,
    automatic way to add centerlines to a holed part's drawing — no coordinate picking. Call it
    after the views exist (create_drawing + add_drawing_view), typically alongside
    auto_dimension_drawing, for a difficulty-2-grade drawing of a bracket/flange with holes.

    include_slots: also add slot center marks/centerlines for linear & arc slots (not just round holes). Default True.
    extended_lines: draw the extended centerlines through each hole rather than a small cross. Default True.

    Returns COMPLETED with result_geometry.center_marks (total marks placed across all views; 0 if the
    part has no holes/slots). Bumps state_version. Requires an active drawing with model views."""
    return _call(
        "auto_center_marks",
        {"include_slots": include_slots, "extended_lines": extended_lines},
    )


# ---------------------------------------------------------------------------
# Tool: add_hole_callout
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_hole_callout(px: float, py: float) -> str:
    """Insert a hole callout (e.g. '4× Ø8 THRU') on the hole edge nearest the sheet point (px, py)
    in the active drawing. Coordinate-based selection — same fragile point pick as add_drawing_dimension
    (KNOWN-LIMITATIONS #6), so place px/py right on the hole's projected circular edge. For centerlines
    prefer auto_center_marks (robust/automatic); use this for explicit per-hole callouts where wanted.
    px/py: a point on the target hole's projected circle, in drawing sheet coordinates (meters).
    Requires an active drawing document. Bumps state_version."""
    return _call("add_hole_callout", {"px": px, "py": py})


# ---------------------------------------------------------------------------
# Tool: add_section_view
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_section_view(
    px: float,
    py: float,
    edge_x: Optional[float] = None,
    edge_y: Optional[float] = None,
    x1: Optional[float] = None,
    y1: Optional[float] = None,
    x2: Optional[float] = None,
    y2: Optional[float] = None,
    label: str = "A",
    flip: bool = False,
    scale: float = 0.0,
) -> str:
    """Create a SECTION VIEW that cuts the model so internal/blind features become visible, dimensionable
    edges. Use this when a feature's size can't be shown in a projected view — most importantly a BLIND
    POCKET's DEPTH (its floor is a hidden edge in an orthographic view, so auto_dimension_drawing can't
    place the depth).

    Two ways to define the cut (provide ONE pair-set):
    - EDGE mode (edge_x, edge_y): cut collinear with an existing straight edge already projected in
      a view — point at it.
    - LINE mode (x1,y1 → x2,y2): draw the cut line, for cutting THROUGH a feature's interior where
      no edge exists. It must fully cross the view through the feature.
    All coordinates are drawing sheet coordinates in meters (KNOWN-LIMITATIONS #6 — coordinate-based).

    px,py: where to place the section view (meters) — also picks which side the section projects toward.
    label: section label (default 'A' → 'SECTION A-A'). flip: reverse the cut/viewing direction.
    scale: optional section view scale; inherits the parent view's scale if 0/omitted.

    After the section lands, call auto_dimension_drawing or add_drawing_dimension to dimension the
    now-visible depth. Bumps state_version. Requires an active drawing with a parent model view. If it
    returns SECTION_VIEW_FAILED, the drawing state may be wedged by prior failed attempts — a fresh
    server/drawing state clears it."""
    params: dict = {"px": px, "py": py, "label": label, "flip": flip}
    for k, v in (("edge_x", edge_x), ("edge_y", edge_y),
                 ("x1", x1), ("y1", y1), ("x2", x2), ("y2", y2)):
        if v is not None:
            params[k] = v
    if scale and scale > 0:
        params["scale"] = scale
    return _call("add_section_view", params)


# ---------------------------------------------------------------------------
# Tool: export_document
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def export_document(format: Literal["STEP", "IGES", "STL", "PDF", "DWG", "DXF"], file_path: str) -> str:
    """Export the active SolidWorks document to a file. The document remains open after export.
    format: 'STEP', 'IGES', 'STL', 'PDF', 'DWG', 'DXF'.
    file_path: full output path including filename and extension (e.g. 'C:/output/part.step').
    Note: DWG and DXF require an active drawing document (use create_drawing first).
    PDF uses SolidWorks PDF export options. STEP/IGES/STL work with part or assembly documents.
    For assembly STL export, swSTLComponentsIntoOneFile and swSTLDontTranslateToPositive are
    temporarily enabled (and restored afterwards) so a single combined STL is written in assembly
    coordinates. The target file is verified on disk (exists and non-zero size) before returning
    COMPLETED; otherwise fails with EXPORT_TARGET_MISSING or EXPORT_EMPTY_FILE. Receipt details are
    returned in result_geometry ({exported_file, format, file_size_bytes, verified_on_disk});
    CadState.DocumentType accurately reports PART/ASSEMBLY/DRAWING and CadState.Features is empty.
    IGES must use a .igs extension (.iges is auto-corrected to .igs)."""
    # export does NOT change CAD state; the execution layer returns the same state_version.
    return _call("export_document", {"format": format, "file_path": file_path})


# ---------------------------------------------------------------------------
# Tool: batch_export
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def batch_export(file_path_base: str, formats_json: str) -> str:
    """Export the active document to multiple formats in one call.
    file_path_base: output path without extension (e.g. 'C:/output/mypart').
    formats_json: JSON array of format strings (e.g. '[\"STEP\",\"STL\",\"PDF\"]').
    Each format is exported as file_path_base.<ext> with on-disk verification (and single-file
    STL mode for assemblies). DWG/DXF skipped if active doc is not a drawing. Partial success and
    exported paths are reported in result_geometry ({exported_files, failed, verified_on_disk});
    CadState.DocumentType accurately reports PART/ASSEMBLY/DRAWING and CadState.Features is empty."""
    return _call("batch_export", {"file_path_base": file_path_base, "formats_json": formats_json})


# ---------------------------------------------------------------------------
# Tool: verify_state
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def verify_state(allow_empty: bool = False) -> str:
    """Read current CAD state without modifying it.

    allow_empty=True treats no active document as a verified empty session (COMPLETED with an
    empty cadState), useful for lifecycle probes. The default retains NO_ACTIVE_DOCUMENT."""
    return _call("verify_state", {"allow_empty": allow_empty})


# ---------------------------------------------------------------------------
# Tool: close_document
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def close_document(save: bool = False, close_all: bool = False, close_all_unsaved: bool = False, document: str = "") -> str:
    """Close a SolidWorks document. Set save=True to save before closing.
    document: optional title or full path of a specific open document to close without closing
    other open documents (ignored when close_all=True). Defaults to the active document.
    close_all=True closes ALL open documents (incl. invisibly-loaded component docs that a
    per-document close loop can never reach), DISCARDING unsaved changes — use to fully reset
    the document space between assembly jobs.
    close_all_unsaved=True closes ONLY unsaved temporary documents (empty disk path), never
    touching saved disk files."""
    params = {"save": save}
    if close_all:
        params["close_all"] = True
    if close_all_unsaved:
        params["close_all_unsaved"] = True
    if document:
        params["document"] = document
    return _call("close_document", params)


# ---------------------------------------------------------------------------
# Tool: save_document
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def save_document(file_path: str = "", document: str = "") -> str:
    """Save a SolidWorks document to disk.
    file_path: full output path including the document extension
    (.sldprt for parts, .sldasm for assemblies, .slddrw for drawings).
    If omitted, saves in place (only works if the document was saved before).
    document: optional title or full path of the specific open document to save (recommended in
    multi-document sessions to guarantee the intended document is saved even if the foreground
    window changed). Fails closed with DOCUMENT_NOT_FOUND if that document is not open.
    A part must be saved to disk before it can be referenced by a drawing view."""
    params = {"file_path": _norm_long_path(file_path) if file_path else ""}
    if document:
        params["document"] = document
    return _call("save_document", params)


# ---------------------------------------------------------------------------
# Tool: analyze_model
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def get_operation_status(operation_id: str) -> str:
    """Poll an interrupted write by UUID. RUNNING means wait. UNKNOWN never authorizes replay.
    Receipts are local to the current executor and retained for the last 512 writes.
    """
    from execution_client import operation_status
    try:
        res = operation_status(operation_id)
        if isinstance(res, dict) and res.get("status") == "RUNNING" and not res.get("recovery_hint"):
            res = dict(res)
            res["recovery_hint"] = (
                "SolidWorks runs COM on a single STA thread (no in-flight cancel). "
                "Wait while sldworks_responding=true; if hung on a helical cut, "
                "terminate SLDWORKS.exe and call ensure_ready() before retrying with "
                "near_tangent_policy='snap'."
            )
        return json.dumps(res, ensure_ascii=False)
    except ValueError as exc:
        return json.dumps(
            {"status": "INVALID_ID", "operationId": operation_id, "error": str(exc)},
            ensure_ascii=False,
        )


@mcp.tool(structured_output=False)
def analyze_model(
    analysis_type: Literal["mass_properties", "geometry", "bodies", "edges", "faces", "features", "sketch", "feature_map", "loops", "decompose_25d", "quiddity", "step_fuse"],
    name: str = "",
    from_feature: str = "",
    to_feature: str = "",
    near: str | list[float] = "",
    k: int = 0,
    axis: str = "",
    precision: Annotated[int, Field(ge=6, le=12, description="Decimal places for geometry reads; default 6, strict reconstruction typically 9")] = 6,
    document: str = "",
    offset: Annotated[int, Field(ge=0, description="0-based pagination offset for features/faces/edges/feature_map/loops on large parts (default 0)")] = 0,
    limit: Annotated[int, Field(ge=0, description="Max items to return for features/faces/edges/feature_map/loops (0 = all; e.g. 8-25 to prevent 120s timeout on 600+ face parts)")] = 0,
    lightweight: bool = False,
    density: Annotated[float, Field(ge=0, description="Optional override density in kg/m^3 for mass_properties (0 = use document material density; pass 1.0 for unit-density baseline comparison)")] = 0.0,
    inertia_convention: Literal["solidworks_engineering", "physics_iso"] = "solidworks_engineering",
    bbox_mode: Literal["auto", "conservative", "tight"] = "auto",
    rollback_budget_s: Annotated[float, Field(ge=0.0, le=120.0, description="Optional rollback/AccessSelections time budget in seconds for features mode (0 = default 25s cutoff)")] = 0.0,
) -> str:
    """Analyze the active SolidWorks PART or ASSEMBLY document (read-only, does NOT change state).
    Return format (strict standard JSON envelope on COMPLETED; errors raise ToolError):
        {"status":"COMPLETED","analysis_type":"...","state_version":<int>,"document":"...","sketch":<str|null>,"data":<dict|list>}
        Optional fields when present: result_geometry, verified (false only), and on feature_map timeout:
        partial=true and next_offset.
    analysis_type='mass_properties': returns volume, surface_area, center of gravity (cx, cy, cz), mass,
        density, moments/products of inertia (Ixx..Iyz, inertia_frame=center_of_mass_aligned),
        inertia_product_sign=solidworks_engineering (+∫xy dm), and standard physics/ISO tensor off-diagonals
        (tensor_Ixy, tensor_Ixz, tensor_Iyz = -Ixy/-Ixz/-Iyz).
        Works for the active ASSEMBLY too (auto-resolves lightweight components; compare_assemblies uses this
        same path); the other modes require a PART as stated below. Values are SI readback, not display-unit strings.
    analysis_type='geometry': returns bodies, faces, edges, vertices counts, bounding box, and
        face_type_census (JSON grouped by surface kind: plane/cylinder/cone/torus/sphere/bspline/other
        with {count, area}) of all solid bodies (or surface bodies when solid bodies == 0). On large parts
        (>300 faces), face_type_census is skipped by default and reported via face_type_census_skipped.
    analysis_type='bodies': PER-BODY fingerprints for multibody parts (e.g. a flattened assembly
        STEP import): volume, area, centroid, edge/vertex counts, and the body's face-index RANGE
        in the same enumeration 'faces' walks — segment the faces list per body with it.
    analysis_type='edges': returns a JSON object listing EVERY solid edge with its start/end/MIDPOINT 3D coords
        in meters (rounded to 6 decimals; closed/circular edges also report length) and a stable index `i`. Use
        the index `i` for add_edge_feature(edge_indices=...) — robust for crowded/concave edges — or a MIDPOINT
        for coordinate-based selection (e.g. edge_flange's ex/ey/ez). On a very large part (many hundreds of edges)
        this is the slowest mode; prefer 'features' for a general understanding. TARGETED (recommended when you
        already know roughly WHERE): pass near='[x,y,z]' (+ optional k, axis) to get only the k nearest edges to
        a point instead of the full dump — see near/k/axis below.
    analysis_type='faces': returns a JSON object listing EVERY solid face with a stable index `i`; planar faces
        also carry normal, area, and a representative on-plane point (meters, rounded to 6 decimals). Use the
        index `i` for create_sketch(on_face=True, face_index=i) — robust where a coordinate pick is ambiguous
        (e.g. a revolve end-cap / shaft end whose centre lies on the axis). TARGETED: pass near='[x,y,z]'
        (+ optional k, axis) for only the k nearest faces to a point — see near/k/axis below.
    analysis_type='features': the part's COMPACT RECIPE — this is the default "understand the part" read. Returns
        the ordered feature tree (name/type; suppressed shown only when true), each feature's driving dimensions
        (deduped, SI meters/radians, rounded to 6 decimals), a per-sketch SUMMARY (segment counts + an inline
        {cx,cy,r} for single-full-circle profiles), pattern semantics (instances / spacing_deg / distinct_instances
        / wraps), and equations / globals. Each sketch reports its plane as {ref, offset} where ref is the
        canonical English default plane ('Front Plane'/'Top Plane'/'Right Plane') and offset is the signed
        distance along its normal (offset 0 = that default plane itself; offset != 0 = a parallel face/plane
        at that height — sketch on the face there). Each extrude/cut reports extrude:{end (blind/through_all/
        ...), depth (blind only), reversed (present only when the direction is flipped)} so you know HOW it
        was built; for direction use the sketch's plane.offset (offset != 0 ⇒ a face, so a cut goes into the
        part). Each revolve reports revolve:{operation, angle (radians), revolve_type, reversed when true};
        thin extrudes/revolves additionally carry normalized thin_type/thickness fields. Features are listed
        in tree (history) ORDER — reproduce them in that exact order (order
        matters wherever features overlap). It does NOT dump every sketch segment's coordinates — that keeps the payload small
        and is enough to understand the part and build dimension/pattern variants. Use this first.
    analysis_type='sketch' (requires name=...): ONE sketch's FULL geometry — every segment's coordinates (rounded
        to 6 decimals, or `precision=12`) plus stable 1-based `eid` (`e1..eN` alongside 0-based `index`), its `plane`,
        `status` / `is_fully_defined`, and Phase 8 2D design intent (`relations[]` and `driving_dimensions[]` referencing
        `eid`, plus `intent_extraction_summary` accounting for external/unsupported anchors). Use this when you need
        exact sketch geometry or want to build `apply_sketch_intent`'s `intent_json`; get the sketch name from the
        'features' read first. name = the sketch feature name, e.g. 'Sketch2'.
    analysis_type='feature_map': per-feature geometry ATTRIBUTION — deterministically answers "which edges/faces
        did each feature act on?" (e.g. WHICH edge a fillet/chamfer was applied to — never guess an anchor). Walks
        the tree base→end with the rollback bar and diffs the topology between stops INSIDE the tool; returns one
        compact JSON {feature_count, map:[{feature, type, delta:{faces,edges,vertices}, consumed_edges:[{mid,len}],
        created_faces:[{point, normal?, planar, area}]}]} (6-decimal meters). consumed_edges = edges that existed
        BEFORE the feature and were consumed by it (both endpoints gone; merely trimmed neighbours excluded) — use
        a consumed edge's `mid` as the fillet/chamfer anchor `near` point (it references the PRE-feature geometry,
        exactly what the IR anchor needs). created_faces = genuinely new surfaces (trimmed existing planes excluded).
        Sketches/planes are listed without a delta; suppressed features are skipped. Optional from_feature/to_feature
        (tree names) limit the walk to a range. NON-DESTRUCTIVE: the rollback bar is restored to the end, nothing is
        saved — but it does rebuild the model feature-by-feature, so it is the slowest mode on big trees.
    analysis_type='loops': high-speed single-pass B-rep Face -> Loop (is_outer) -> Edge extraction in STA COM.
        Each solid face carries its geometry (planar/kind/area/normal/d/point or cylinder origin/axis/radius) plus
        loops:[{is_outer, edge_count, edges:[...]}] where each edge matches 'edges' format (kind/start/end/mid/center/radius).
        Supports offset/limit pagination, optional to_feature rollback scope, and a 60s soft time budget.
    analysis_type='decompose_25d': pure-Python 2.5D B-rep semi-automatic featurizer for dumb solids / SavedExtBody /
        SplitBody parts. Fetches 'loops' (auto-paging if needed; honors optional to_feature rollback scope), detects
        principal extrusion axis (z->front, y->top, x->right) and axis_coverage_ratio, slices cap elevations into
        mid_plane boss slabs + axial/transverse circular hole cuts, reports face_kind_counts, drafted_planar_face_count,
        unsupported_edge_breakdown, and diagnosis_hint, and returns a schema-validated Feature Graph IR draft.
    analysis_type='quiddity' (v0.14.0, requires name=<path to .STEP/.STP>): runs the Rust-native quiddity B-Rep
        recognizer directly on a STEP file (zero SolidWorks COM calls), returning turned_bodies -> revolve IR,
        fillet/chamfer modifier nodes with metric anchors, holes, and face_accounting.
    analysis_type='step_fuse' (v0.14.0, requires name=<path to .STEP/.STP>): Phase 2 fusion pipeline combining
        quiddity (turned_bodies revolve + fillet/chamfer anchors) with brep_25d (prismatic slabs/pockets/holes on
        the active imported part) into one unified Feature Graph IR draft.

    near / k / axis (edges and faces modes ONLY — a TARGETED read instead of the full dump): when you already
        know approximately where the geometry is (the common build-time case — you almost always do), pass
        near=[x,y,z] (array, JSON string or comma-separated meters) to return only the nearest entities to that point, each annotated
        with `dist` (meters) and still carrying its STABLE full-enumeration index `i` (so selection is unchanged).
        k: keep the k nearest (default 50 when near is supplied without a limit). axis='[x,y,z]' (optional JSON string): keep only entities
        whose direction is ~parallel to axis — for faces that's the planar-face NORMAL (e.g. axis='[0,0,1]' → only
        faces on +Z planes), for edges the chord direction. The response adds total_edge_count/total_face_count so
        you know how many were filtered out. Omitting near preserves the exact historical full-dump behavior.
    precision (default 6, range 6–12): decimal places for sketch/face/edge/feature_map geometry.
        Use precision=9 for strict reconstruction. Planar faces additionally return the plane
        constant d for n·x=d, computed from RAW normal + RAW on-plane point before final rounding.
    document: optional title or full path of an open document to analyze (defaults to active).
    Does NOT increment state_version."""
    if analysis_type in ("quiddity", "step_fuse"):
        if _CAD_PLANNER_PKG_DIR not in sys.path:
            sys.path.insert(0, _CAD_PLANNER_PKG_DIR)
        from step_reverse.quiddity_adapter import (
            analyze_step_with_quiddity as _analyze_quiddity,
            fuse_brep_and_quiddity as _fuse_step,
        )
        step_path = (name or "").strip()
        if not step_path:
            _fail("FAILED | MISSING_PARAMETER | analysis_type='quiddity'/'step_fuse' requires name=<path to .STEP/.STP>")
        q_res = _analyze_quiddity(step_path)
        if analysis_type == "quiddity":
            return json.dumps(q_res, ensure_ascii=False, separators=(",", ":"))
        brep_res = None
        if not (q_res.get("available") and (q_res.get("revolve_nodes") or q_res.get("prismatic_nodes"))):
            try:
                brep_json = analyze_model(
                    analysis_type="decompose_25d",
                    name=os.path.splitext(os.path.basename(step_path))[0],
                    precision=precision,
                    document=document,
                    offset=offset,
                    limit=limit,
                )
                brep_res = json.loads(brep_json)
            except Exception as ex:  # noqa: BLE001
                brep_res = {"status": "ERROR", "warnings": [f"decompose_25d skipped: {ex}"]}
        fused = _fuse_step(step_path, brep_25d_result=brep_res, quiddity_result=q_res)
        return json.dumps(fused, ensure_ascii=False, separators=(",", ":"))

    if analysis_type == "decompose_25d":
        from brep_25d import decompose_25d as _decompose_25d
        all_faces: list = []
        cur_offset = offset
        doc_title = ""
        for _ in range(20):
            lp: dict = {"analysis_type": "loops", "precision": precision}
            if document:
                lp["document"] = document
            if to_feature:
                lp["to_feature"] = to_feature
            if cur_offset > 0:
                lp["offset"] = cur_offset
            if limit > 0:
                lp["limit"] = limit
            resp = _call_raw("analyze_model", lp)
            if resp.get("status") != "COMPLETED":
                return map_response(resp)
            if not doc_title:
                doc_title = ((resp.get("cadState") or {}).get("activeDocument") or "").strip()
            items = _analysis_items(resp)
            page = json.loads(items[0]) if items else {}
            page_faces = page.get("faces") or []
            all_faces.extend(page_faces)
            if limit > 0 or not page.get("has_more") or not page_faces:
                break
            cur_offset = int(page.get("next_offset") or (cur_offset + len(page_faces)))
        part_name = (name or os.path.splitext(os.path.basename(doc_title))[0] or "decomposed_25d").strip()
        result = _decompose_25d({"faces": all_faces}, name=part_name, precision=precision)
        result["source_face_count"] = len(all_faces)
        if to_feature:
            result["rolled_back_to"] = to_feature
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    if analysis_type in ("edges", "faces") and near != "":
        try:
            point = near
            if isinstance(point, str):
                point = point.strip()
                point = json.loads(point) if point.startswith("[") else [float(v) for v in point.split(",")]
            if not isinstance(point, list) or len(point) != 3 or not all(
                type(v) in (int, float) and math.isfinite(v) for v in point
            ):
                raise ValueError
            near = json.dumps(point)
        except (ValueError, TypeError, OverflowError):
            _fail("FAILED | INVALID_PARAMETER | near requires three finite coordinates in meters.")
        if k == 0 and limit == 0:
            k = 50

    params = {
        "analysis_type": analysis_type, "name": name,
        "from_feature": from_feature, "to_feature": to_feature,
        "near": near, "k": k, "axis": axis, "precision": precision,
    }
    if document:
        params["document"] = document
    if offset > 0:
        params["offset"] = offset
    if limit > 0:
        params["limit"] = limit
    if lightweight:
        params["lightweight"] = True
    if density and density > 0:
        params["density"] = density
    if inertia_convention != "solidworks_engineering":
        params["inertia_convention"] = inertia_convention
    if bbox_mode != "auto":
        params["bbox_mode"] = bbox_mode
    if rollback_budget_s and rollback_budget_s > 0.0:
        params["rollback_budget_s"] = rollback_budget_s
    if analysis_type == "feature_map":
        fm_resp = _call_raw("analyze_model", params)
        fm_extra: dict[str, Any] = {}
        items = _analysis_items(fm_resp) if fm_resp.get("status") == "COMPLETED" else []
        if items:
            try:
                fm_obj = json.loads(items[0])
                if isinstance(fm_obj, dict) and fm_obj.get("budget_exceeded"):
                    fm_extra["partial"] = True
                    fm_extra["next_offset"] = fm_obj.get("next_offset")
            except Exception:  # noqa: BLE001
                pass
        return _format_analyze_model_response(fm_resp, "feature_map", extra=fm_extra or None)
    return _call("analyze_model", params)


# ---------------------------------------------------------------------------
# Tool: analyze_drawing  (2026-07-27 — the SHIPPING drawing reader: DXF/DWG)
# ---------------------------------------------------------------------------
# The reader is a permanent module of the CAD-neutral planner layer (ADR-064): a drawing is design
# intent expressed in 2D, so it belongs beside the IR schema and the recipe, not in a research dir.
_CAD_PLANNER_PKG_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner"))

# Imported EAGERLY, at startup, in the MAIN thread -- deliberately, and NOT lazily inside the tool
# like pycompiler is. ezdxf pulls in numpy, and loading numpy's C extensions from an MCP worker
# thread DEADLOCKS on Windows: the tool hung forever with no error and no traceback (diagnosed by
# faulthandler thread dump, 2026-07-27 -- stuck in importlib create_module for numpy._core.
# multiarray). A failure here must still never kill the server, so it degrades to a clean per-call
# error instead.
try:
    if _CAD_PLANNER_PKG_DIR not in sys.path:
        sys.path.insert(0, _CAD_PLANNER_PKG_DIR)
    import drawing as _draw
    _DXF_READER_IMPORT_ERROR = None
except Exception as _exc:                     # noqa: BLE001 - startup must survive anything
    _draw = None
    _DXF_READER_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc} (pip install ezdxf)"


def _summarise_direct(art, summary, graph):
    """The DIRECT_BUILDABLE result: everything needed to JUDGE the build, and nothing else.

    The contour deliberately stays out. A real laser outline is scores of segments; showing it and
    then having the model echo it back into submit_feature_graph would cost the tokens twice over
    and invite a transcription error in between — which is the whole reason the lowering exists."""
    b, th = summary["blank"], summary["thickness"]
    cuts = ", ".join("%gx%g @ (%g,%g)"
                     % (c["bbox"][2] - c["bbox"][0], c["bbox"][3] - c["bbox"][1],
                        round((c["bbox"][0] + c["bbox"][2]) / 2, 2),
                        round((c["bbox"][1] + c["bbox"][3]) / 2, 2))
                     for c in b["cutouts"]) or "none"
    lines = [
        "DIRECT_BUILDABLE | sheet-metal flat pattern | %s | sha256 %s"
        % (art["source"]["file"], art["source"]["sha256"][:12]),
        "  blank      %g x %g mm | outer loop %d segments | cutouts: %s"
        % (b["size"][0], b["size"][1], b["outer_segments"], cuts),
        "  thickness  %g mm  (%s)   bend radius %g mm   K %g"
        % (th["value_mm"], th["source"], summary["bends"][0]["radius_mm"], summary["k_factor"]),
        "  bends      %d, each corroborated by its line's edge class:" % len(summary["bends"]),
    ]
    for r in summary["bends"]:
        x1, y1, x2, y2 = r["line"]
        lines.append("               %-4s %g deg R%g  line %s  midpoint (%g, %g)%s"
                     % (r["dir"], r["angle_deg"], r["radius_mm"], r["class"],
                        round((x1 + x2) / 2, 4), round((y1 + y2) / 2, 4),
                        "  [WARNING: in a closed loop]" if r["in_loop"] else ""))
    for r in summary["skipped_bends"]:
        lines.append("  SKIPPED    %s note at %s — %s (candidates %s). It will NOT be built."
                     % (r["dir"], r["at"], r["reason"], r["candidates"]))
    lines += [
        "  expected   blank area %g mm^2 -> V = %r m^3  (bending does not change it at K=0.5)"
        % (b["area_mm2"], summary["expected"]["volume_m3"]),
        "  graph      %d IR nodes: sketch + sheet_metal, then sketch + sketched_bend per direction"
        % len(graph["nodes"]),
        "  NEXT       mode='build' builds it | mode='ir' shows the graph first.",
        "             AFTER building, verify: analyze_model('mass_properties')",
        "             against the expected volume above, and read one bend face back — a mirrored",
        "             fold is invisible to volume, area and topology alike (recipe R14).",
    ]
    if summary["skipped_bends"]:
        lines.append("             A skipped bend is invisible to ALL of those (the blank volume is "
                     "unchanged): add it by hand or declare it as a gap (R15).")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# ADVISORIES — the third home (payload trim phase 5, 2026-09-07)
# ---------------------------------------------------------------------------
# Three channels carry what the model needs, and each costs differently: a tool docstring is paid
# EVERY session whatever the job, a recipe section once per job that fetches it, and a payload note
# only when the thing it warns about actually happens. So guidance that applies to ONE flag belongs
# on that flag: `reverse` used to spend a paragraph on "if you see printed_mismatch, do X" in every
# read, whether or not any dimension carried it.
#
# Computed HERE, in the adapter, deliberately NOT in the reader: the saved artifact stays pure DATA
# (the research pool is not polluted, ANALYSIS_VERSION does not move, the draw-dialect contract and
# gate 4 are untouched). Only the ANSWER gains a short advisory block.
#
# A closed set, one line each, emitted ONCE per condition with the places it fired.
def _advisories(art) -> str:
    """A short plain-text block naming the conditions this read actually raised. '' when none."""
    out = []
    views = art.get("views") or []

    scaled = [v["vid"] for v in views if v.get("scale_factor") is not None]
    if scaled:
        out.append("view scale_factor @ %s — this view is drawn at a DIFFERENT ratio from the "
                   "sheet; say which factor produced a number before you quote it."
                   % ", ".join(scaled))

    not_read = (art.get("sheet") or {}).get("not_read") or {}
    if not_read:
        out.append("not_read @ sheet (%s) — the reader saw these and did not emit them; a named "
                   "block you cannot account for is evidence that never reached you."
                   % ", ".join(sorted(not_read)))

    ang, lin = [], []
    for k, d in enumerate(art.get("dimensions") or []):
        if d.get("printed_mismatch"):
            (ang if d.get("kind") == "angular" else lin).append("dim[%d]" % k)
    if ang:
        out.append("printed_mismatch/ANGULAR @ %s — the value is a JUDGEMENT, not a reading; "
                   "corroborate it against the geometry or an ellipse ratio before building."
                   % ", ".join(ang))
    if lin:
        out.append("printed_mismatch @ %s — the scale, the arc match or the per-view factor is "
                   "wrong. Reading the flag is free; ignoring it is not." % ", ".join(lin))

    tier_b = ["%s/%s" % (v["vid"], lp.get("id"))
              for v in views for lp in (v.get("loops") or []) if lp.get("tier") == "B"]
    if tier_b:
        out.append("tier:B @ %s — this boundary was WALKED, not chained; check its area against a "
                   "stated length or width before you build on it." % ", ".join(tier_b))

    unpaired = [b for b in (art.get("bend_notes") or []) if b.get("unpaired")]
    if unpaired:
        out.append("unpaired bend x%d — the reader refused to guess, so those bends are NOT built. "
                   "Resolve them from the drawing or declare a gap; never split the difference."
                   % len(unpaired))
    in_loop = [b for b in (art.get("bend_notes") or [])
               if (b.get("bend_line") or {}).get("in_loop")]
    if in_loop:
        out.append("bend_line in_loop x%d — the match landed on OUTLINE geometry, and a bend line "
                   "belongs to no closed contour. Say so." % len(in_loop))

    vg = art.get("view_graph")
    if isinstance(vg, dict) and vg.get("solved") is False:
        out.append("view_graph.solved:false (%s) — the axes did not join; that joining is yours."
                   % vg.get("reason", "reason in the field"))

    if not out:
        return ""
    return "\nADVISORIES (%d) — only what actually fired in THIS read:\n  %s" % (
        len(out), "\n  ".join(out))


def _wire_json(obj) -> str:
    """The drawing payload, serialized as tightly as JSON allows.

    `json.dumps` defaults to ', ' and ': ' — two bytes of whitespace per comma and colon, which on
    an artifact made mostly of short numeric arrays is 18,854 B across the 10 samples (11 points of
    payload, measured). Nothing is lost: JSON whitespace is not data.
    """
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


@mcp.tool(structured_output=False)
def analyze_drawing(file_path: str, save_analysis: bool = True,
                    mode: Literal["auto", "ir", "build"] = "auto") -> str:
    """Read a 2D technical drawing — **.DXF or .DWG** — and either BUILD the part from it or hand
    you the evidence to build it yourself. This is the drawing→part front end: a real drawing
    arrives as DXF/DWG (a .SLDDRW is model-linked and nobody ships one), so start here for ANY
    "build the part from this drawing" job. A .DWG is converted automatically.

    **mode='auto' (default) returns ONE OF TWO SHAPES — the reader decides, not you:**

    (A) `DIRECT_BUILDABLE` — a short plain-text summary. Every decision this drawing needs is
        forced by the drawing itself (today: sheet-metal flat patterns), so the whole part has
        already been lowered to Feature Graph IR deterministically. You get the blank size, the
        thickness and its source, every bend with its edge-class corroboration, and the EXPECTED
        VOLUME — enough to judge the build — but NOT the contour, on purpose: a real outline is
        scores of segments and echoing it back would cost the tokens twice. Read it, then call
        `mode='build'`. Anything the reader could not attribute is listed as SKIPPED and will not
        be built; completing or declaring it is then yours (recipe R15).

    (B) `NOT_DIRECT | <reason>` followed by the WHOLE analysis — the drawing needs real reading
        (the normal path for machined parts); the reason names exactly which decision the drawing
        left open. You get sheet/frame, every view complete (boxes, size, geometry, loops with
        their `seq`, open chains), alignment, view_graph, every dimension, bend note and note, in
        one answer. Read it per get_recipe('reverse') and build with submit_feature_graph.

    mode='ir'    — the lowered Feature Graph IR, without building. For inspection or saving.
    mode='build' — lower and BUILD, through the same deterministic pycompiler as
                   submit_feature_graph. **CHANGES GEOMETRY and bumps state_version.** Opens a new
                   part. Re-derives from the same file, so it needs no cached graph — but verify
                   the sha256 in the summary is the file you looked at.

    ⮕ Before interpreting a single number below, call `get_recipe(section='reverse')` — the TOOL,
      not the `recipe://usage/reverse` resource, which most hosts give the model no way to read
      (ADR-077). It holds the reading discipline (projection standard, face binding, contour gaps,
      sheet-metal bend arithmetic) and the self-verification rules. When you then need the IR
      vocabulary, `get_recipe('feature_graph_schema', profile='part')` is the right shape for this
      job — it drops the assembly vocabulary and keeps every part and sheet-metal feature type.

    The artifact — WHAT EVERY FIELD MEANS. (The DECISIONS you make with them are the recipe's;
    read get_recipe('reverse') for those. Nothing is documented in both places.)
      sheet — dxf_version, units, **scale_factor** and the sheet box. `scale_factor` is ALREADY
        applied to every size/coordinate/dimension below, so all numbers are TRUE model mm and
        multiplying again builds a half- or double-size part. An ANGLE is never scaled (DIMLFAC is
        a length factor).
        `not_read` counts what the reader saw and did NOT emit, by entity class and — for an
        INSERT — by block name, e.g. {"HATCH": 5, "INSERT": {"WALZRICHTUNG": 1}}. Nothing vanishes
        silently: a named block you cannot account for is evidence that exists on the sheet and
        did not reach you.
      frame — {paper_box, title_block_top, primitives, circles[], note_count}: the border/title
        block cluster, which is never emitted as a view. A candidate is accepted ONLY when it
        CONTAINS every other cluster, so `paper_box: null` means this sheet has no frame and every
        cluster was a view candidate. A cluster in the title-block corner that no dimension points
        at arrives as `role: "frame_item"` (a projection symbol, a weld symbol) — furniture.
      frame_notes[] / notes[] — the sheet's text in reading order, `frame_notes` being the title
        block's. Text INSIDE inserted blocks (SW_NOTE, BIEGETEILE, a company stamp) is included,
        one entry per ROW, nested to any depth. The DWG route splits a row into per-glyph
        fragments that are re-joined left to right, so match on content, not on exact spacing.
      views[] — one per detected view: `vid`, `role`, `paper_box` (sheet coords, for reading the
        LAYOUT), `geom_box`, `size` [w,h] in true mm, `dropped_duplicates`? (exact duplicates the
        DWG route re-emitted), `scale_factor`? — PRESENT ONLY when this view is drawn at a ratio
        DIFFERENT from the sheet's (a detail or section labelled 'A-A 1 : 1' on a 1:10 sheet); its
        geometry and dimensions are already scaled with THAT factor.
        Then `geometry` {lines, arcs, circles, ellipses} in view-local
        true mm with the view's own bottom-left as origin. The EDGE CLASS is carried on every
        primitive as `c`: 'visible' (near-side edge) | 'hidden' (obscured — a real feature seen
        through material) | 'cut_line' (a section's cutting line, not part geometry) | 'center'
        (an axis).
        `lines` is the one array grouped BY that class instead of carrying it per record:
        {"visible": [[index, x1, y1, x2, y2], …], "hidden": […]}. THE FIRST NUMBER IS THE INDEX —
        the one a `seq` entry names — written in rather than implied by position, so ['l', 12, 1]
        is found by looking for the row starting with 12, in whichever group, and never by
        recomputing an offset. Indices run 0..n-1 across all the groups together.
        `ellipses` {cx, cy, rx, ry, rot (+ t1, t2, x1..y2 for an arc)} are PARAMETRIC — a circle
        on a plane tilted by θ projects with ry/rx = cos θ and rx its true radius, so a Ø10 hole
        on a 20° face arrives as rx 5 / ry 4.699, not as 48 line segments. A record carrying
        `n` + `fit` was recovered from an exploded fan of n segments (fit = max deviation, mm);
        one without is a real DXF ellipse.
        The sheet border/title block is NOT a view; a cluster INSIDE a view is that view's feature.
      views[].loops[] — the CLOSED contours, already chained: {id, class, role outer|inner, parent,
        area (mm^2, arc bulges exact), bbox, seq, tier?}. `seq` is [[code, index, dir], …]
        referencing that view's own geometry arrays — the contour IN ORDER, ready to transcribe as
        a sketch path profile. Traverse it as given; consecutive entries share an endpoint exactly.
        `tier` is PRESENT ONLY when it is "B", so the common case costs nothing. Absent = Tier A,
        strict chaining, which stops dead at any junction of three or more and therefore never
        guesses. "B" = planar face traversal, run ONLY on a view whose visible graph has no free
        end — with no dangling edge the figure is a closed planar subdivision and its faces are
        DEFINED by the angular order of the edges at each vertex, so walking it is a reading. It
        appears only where Tier A found nothing, and the direct-build path ignores it by design.
      views[].open_singles[] — [position, code, index] triples: the SINGLE-segment open chains,
        which are most of them. Nothing is abbreviated away — the id is 'O<position>', the class is
        that primitive's own `c`, the direction is 1 — and a chain whose id/class/direction are not
        all recoverable stays a full record in `open_chains` instead. Read the two together: a
        primitive named here is exactly as unattributed as one in `open_chains`.
      views[].open_chains[] — the MULTI-segment chains belonging to no contour: bend lines, centre
        lines, and (in an ortho view) silhouette fragments the chainer refused to guess through
        a T-junction.
      alignment[] — GRADED view pairs: shares='x' is a vertical projection pair, 'y' a horizontal
        one, and `grade` says how strong the evidence is. 'span' = the two share that axis's span
        edge-for-edge, the strongest. 'mid' = only the midpoints coincide — still a measurement,
        but silhouette ends may genuinely differ, and on a bend-note sheet a mid pair may relate
        the FLAT and the BENT state (two states of the part, not two projections). 'label' = a
        section caption ties the section view `b` to the view `a` carrying its cut line, with
        shares=null, so it survives a cross-scale section.
      view_graph — {solved, views:{vid: [h_axis, v_axis]}} when the pairs pin every view's two
        paper axes onto the part's three. TOPOLOGY ONLY, over ANONYMOUS axes ax0/ax1/ax2: which
        axis is depth and which view is "front" is the projection convention's SIGN, not a field.
        `solved: false` names why, and the joining is yours again.
      dimensions[] — `value` (TRUE), `kind` (linear|aligned|angular|diameter|radius|ordinate),
        `defpts` (the dimension's own reference points, sheet coords) and the owning `view`.
        `printed` is the string the CAD system actually DREW, taken from the dimension's own
        block, with `%%c`→Ø, `%%d`→°, `%%p`→± decoded (the symbol is evidence about what was
        dimensioned); `text` beside it is the raw undecoded override (e.g. '8x <>' = a count).
        The DWG→DXF route corrupts the stored measurement in two whole classes — an ANGULAR value
        comes back as 180+θ, a RADIUS loses its arc side — so the reader ARBITRATES: for radius and
        diameter the printed value wins outright, and for an angle it takes the candidate ≤ 180°.
        `printed_mismatch: true` marks what it could not settle.
        `kind_from: "printed"` marks a dimension whose TYPE the drawn symbol overruled — a plain
        linear dim drawn across a circle with a hand-typed Ø is re-emitted as `kind: "diameter"`.
        `measures` links a dimension to the primitive the reader matched it to.
      bend_notes[] — sheet metal: {dir UP|DOWN, angle_deg, radius, view} plus either `bend_line`
        (the line it annotates, that line's edge class, and `in_loop` — true would mean the match
        landed on outline geometry, which a bend line never is) or `unpaired` with the reason and
        the candidates. Direction comes from the NOTE; the class corroborates it.
      notes[] — other free text on the sheet (e.g. a bare '2 mm' thickness note, 'SECTION C-C'),
        text inside note blocks included.

    file_path: absolute path to the .DXF or .DWG.
    save_analysis (default True): also write `<name>.analysis-v<version>.json` beside the source —
        a research artifact for cross-part study, versioned by the analyzer. Same version
        overwrites. You never need to read it back: this answer already carries everything in it."""
    src = os.path.abspath(file_path)
    if not os.path.exists(src):
        _fail(f"FAILED | FILE_NOT_FOUND | {src}")
    ext = os.path.splitext(src)[1].lower()
    if ext not in (".dxf", ".dwg"):
        _fail("FAILED | UNSUPPORTED_TYPE | analyze_drawing reads .DXF or .DWG. "
              "A native .SLDDRW is a test-only path (analyze_slddrw_test).")
    # DWG is binary; the reader parses DXF only. SolidWorks opens the DWG as a drawing and exports
    # DXF — measured lossless for geometry, dimensions, DIMLFAC, linetypes and notes.
    dxf_path = src if ext == ".dxf" else os.path.splitext(src)[0] + ".dwg2dxf.dxf"

    def _load():
        """Convert (DWG) + read + save -> (art, cfg, None) | (None, None, error string)."""
        converted_from = None
        if ext == ".dwg":
            opened = _call_raw("open_document", {"file_path": src})
            if opened.get("status") != "COMPLETED":
                err = opened.get("error") or {}
                return None, None, f"FAILED | DWG_OPEN_FAILED | {err.get('code')}: {err.get('message')}"
            exported = _call_raw("export_document", {"format": "DXF", "file_path": dxf_path})
            _call_raw("close_document", {})      # the import is scratch — discard, never save
            if exported.get("status") != "COMPLETED":
                err = exported.get("error") or {}
                return None, None, f"FAILED | DWG_CONVERT_FAILED | {err.get('code')}: {err.get('message')}"
            converted_from = os.path.basename(src)
        if _draw is None:
            return None, None, f"FAILED | READER_UNAVAILABLE | {_DXF_READER_IMPORT_ERROR}"
        try:
            cfg = _draw.load_config()
            art = _draw.read(dxf_path, cfg)
        except Exception as exc:
            return None, None, f"FAILED | DXF_READ_FAILED | {type(exc).__name__}: {exc}"
        if converted_from:
            art["source"]["converted_from"] = converted_from
        if save_analysis:
            out = os.path.join(os.path.dirname(dxf_path),
                               "%s.analysis-v%s.json" % (os.path.splitext(os.path.basename(src))[0],
                                                         art["analysis_version"]))
            try:
                with open(out, "w", encoding="utf-8") as fh:
                    json.dump(_draw.wire_encode(art), fh, indent=1, ensure_ascii=False)
            except OSError:
                pass                              # the artifact is research-only, never the result
        return art, cfg, None

    art, cfg, err = _load()
    if err:
        _fail(err)
    full = _wire_json(_draw.wire_encode(art))

    # The GATE decides the result shape. The model must never be asked to choose between "give me
    # the analysis" and "just build it" BEFORE it has seen any geometry — that was the flaw in
    # making this an opt-in flag (ADR-064).
    try:
        verdict = _draw.assess(art, cfg)
    except Exception as exc:                      # noqa: BLE001 - a gate bug must not lose the read
        return f"NOT_DIRECT | GATE_ERROR | {type(exc).__name__}: {exc}\n{full}"

    if not verdict["direct"]:
        if mode in ("ir", "build"):
            _fail(f"FAILED | NOT_DIRECTLY_BUILDABLE | {verdict['reason']} | {verdict['detail']} — "
                  f"call analyze_drawing(mode='auto') and build with submit_feature_graph.")
        # ONE SHAPE, the whole analysis (payload phase 1, 2026-09-07). This used to be a SUMMARY
        # with the geometry pulled back per view, and the split was retired on its own measurement:
        # once the wire form landed, the complete artifact came out smaller on all 10 samples than
        # the summary plus the pulls it made necessary (f-3: 14.0 KB against 28.7).
        return (f"NOT_DIRECT | {verdict['reason']} | {verdict['detail']}\n"
                f"The whole analysis is below. Read it per get_recipe(section='reverse') and build "
                f"with submit_feature_graph.{_advisories(art)}\n{full}")

    try:
        graph = _draw.lower_flat_pattern(art, cfg, verdict)
    except Exception as exc:                      # noqa: BLE001
        return f"NOT_DIRECT | LOWERING_ERROR | {type(exc).__name__}: {exc}\n{full}"

    if mode == "ir":
        return _wire_json(graph)
    if mode == "auto":
        # The direct path reports its own skipped bends; the advisories add what the READ raised
        # (unread entities, a walked boundary, a mismatched dimension) — equally true when the
        # drawing turned out to be buildable without you.
        return _summarise_direct(art, verdict["summary"], graph) + _advisories(art)

    # mode == "build": the THIRD IR door — same _run_graph, same pycompiler (IR-ADR-005).
    s = verdict["summary"]
    text, ok, sv = _run_graph(graph, fresh_document=True)
    if not ok:
        return text
    tail = ["", "built from %s (sha256 %s) | state_version=%s"
            % (art["source"]["file"], art["source"]["sha256"][:12], sv),
            "VERIFY: analyze_model('mass_properties') should read V = %r m^3 "
            "(blank %g mm^2 x %g mm)." % (s["expected"]["volume_m3"], s["blank"]["area_mm2"],
                                          s["thickness"]["value_mm"]),
            "        then read one bend face back — volume, area and topology cannot see a "
            "mirrored fold (recipe R14)."]
    for r in s["skipped_bends"]:
        tail.append("NOT BUILT: %s bend at %s (%s). The blank volume is unchanged by it, so no "
                    "measurement will catch it — add it or declare it (R15)."
                    % (r["dir"], r["at"], r["reason"]))
    return text + "\n".join(tail)


# ---------------------------------------------------------------------------
# Tool: analyze_slddrw_test  (TEST/REFERENCE ONLY — was analyze_drawing until 2026-07-27)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def analyze_slddrw_test(include_geometry: bool = False, include_relations: bool = False) -> str:
    """TEST/REFERENCE TOOL — reads a NATIVE SolidWorks drawing (.SLDDRW) through COM.

    ⚠ NOT the shipping drawing→part path. A .SLDDRW is SLDPRT-linked (its views go blank if the part
      is gone) and nobody ships one — real inputs are DXF/DWG (and PDF). This tool survives for two
      jobs ONLY: (a) checking a drawing YOU produced (do its dimensions match the model?), and
      (b) generating COM ground truth to compare a DXF reader against. For a DXF/DWG job do NOT use
      this tool and do NOT apply its discipline — the fields below (measures, section, normal_axis,
      relations, extent, center_marks) are COM constructs that DO NOT EXIST in a DXF.

    ⮕ Reconstructing a part from a NATIVE SLDDRW (test/comparison work only)? The FROZEN
      reverse-reading discipline is deliberately NOT on the MCP surface (ADR-069) — it is the repo
      file `cad-planner/slddrw-testing-recipe-usage.md`. Read it from disk when this tool is the
      job; port a rule out of it into the active recipe only as a conscious decision (ADR-063).

    Read-only, does NOT change state. Requires an active NATIVE drawing document. All lengths are
    METERS (angles radians), 6 decimals. Returns {view_count, dimension_count, views:[…]}, and the
    FIRST view is the drawing SHEET.

    view — {name, type (swDrawingViewTypes_e int), scale, pos [x,y], dimensions[], section?}
    dimension — {name, value_si, diametric?, attached?, anchors?}. `diametric` true means Ø is DATA,
      not a guess. `anchors` are the dim's reference points in MODEL space; an anchor beyond the base
      body's depth signals a feature that extends past it (offset-plane boss/loft), not bad data.
    section (SECTION views only) — {parent_view, cut_normal (the cutting plane's MODEL-space normal,
      i.e. the viewing direction), axis? (that normal snapped to X/Y/Z when axis-aligned), frame
      {origin, xdir, ydir}, label?}. A 2D coord maps to 3D as p = origin + u*xdir + v*ydir.

    include_geometry (default False) — each view's projected 2D geometry as clean primitives:
      {lines[{x1,y1,x2,y2}], curves[{n,x1,y1,xm,ym,x2,y2,cx?,cy?,r?}] (partial arcs as start/mid/end
      + fitted centre), circles[{cx,cy,r}] (FULL circles, true centre+radius), frame{origin,xdir,ydir,
      normal_axis}, extent? }. Source IView.GetPolylines7; heavier payload, so use it when you need
      the SHAPE, not for a dimension check. Two rules that fail silently if broken:
      · `normal_axis` is the view's viewing direction as a SIGNED principal axis. A circle is the
        cross-section of a feature whose axis runs along it, so circles in views with DIFFERENT
        normal_axis are DIFFERENT features — never chain them into one by radius alone.
      · `extent` {axis:[min,max]} is the SERVER-computed model-space span, frame signs applied. Read
        it before any "no material beyond X" claim; never re-derive a span from raw 2D coordinates,
        because a frame's direction components can be negative.

    include_relations (default False; forces include_geometry) — additive deterministic enrichment;
      pass BOTH for a reconstruction. Ids are positional per read: vid 'v<i>', and within a view
      c<i>/a<i>/l<i> for circles/curves/lines. Every relation carries `source` (closed enum) and
      `residual` (max deviation), so "why is this concentric?" is answerable by reading the field.
      · relations — concentric {members,center,radii} (TRUST these centres, never re-derive),
        equal_diameter {members,r,centers} (same Ø at distinct centres = twin bores), tangent.
      · measures — per dimension, the primitive id(s) it measures. `unattached:true` means it
        resolved to NO primitive: a loud gap to close from geometry, never to drop.
      · center_marks / centerlines — which circles carry marks (on:[ids]), which segments run
        through which (through:[ids]). A view that cannot expose its centerlines says so
        ({centerlines_reported, unreadable:true}) instead of guessing."""
    return _call("analyze_slddrw_test", {"include_geometry": include_geometry,
                                         "include_relations": include_relations})


# ---------------------------------------------------------------------------
# Tool: get_selection
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def get_selection() -> str:
    """Report what the USER currently has selected in the SolidWorks GUI — the inverse of index-based selection.
    When the user clicks geometry in the SolidWorks window (e.g. while telling you what to do — "put a hole on
    THIS face"), call this to learn exactly which entity they mean. Each selected item is mapped to the SAME
    stable index analyze_model(faces/edges) reports, so you can act on it immediately:
      • a FACE  → {type:'face', i, planar, normal?, area, point?} → create_sketch(on_face=True, face_index=i)
      • an EDGE → {type:'edge', i, start, end, mid}              → add_edge_feature(edge_indices='[i]')
      • a VERTEX → {type:'vertex', point:[x,y,z]};  a reference PLANE → {type:'plane', name}
    Returns {selected_count, selection:[...]}. i = -1 if a selected face/edge couldn't be matched to a
    solid-body index. Read-only: does NOT change state_version and does NOT clear the selection — but call it
    BEFORE any tool that clears the selection (create_sketch, add_edge_feature, extrude cut, etc.), otherwise
    the user's pick is gone. If selected_count is 0, ask the user to click the face/edge they mean."""
    return _call("get_selection", {})


# ---------------------------------------------------------------------------
# Tool: edit_sketch
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def edit_sketch(sketch_name: str) -> str:
    """Reopen an existing sketch for editing. Counterpart to create_sketch.
    sketch_name: exact name of the sketch feature in the feature tree (e.g. 'Sketch1').
    Returns COMPLETED with ActiveSketch set to sketch_name.
    After editing, call extrude_feature (or any feature) to exit the sketch."""
    return _call("edit_sketch", {"sketch_name": sketch_name})


# ---------------------------------------------------------------------------
# Tool: add_reference_geometry
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def add_reference_geometry(
    type: Literal["plane", "axis", "point"],
    ref_plane_name: str = "",
    offset: float = 0.0,
    axis_name: str = "",
    angle_deg: float = 0.0,
    entity1_name: str = "",
    entity1_type: str = "PLANE",
    entity2_name: str = "",
    entity2_type: str = "PLANE",
    px: float = 0.0,
    py: float = 0.0,
    pz: float = 0.0,
    origin_json: str = "",
    xdir_json: str = "",
    ydir_json: str = "",
    mode: str = "",
    curve_name: str = "",
    percentage: float = -1.0,
    point_name: str = "",
    orient_xdir_json: str = "",
    orient_ydir_json: str = "",
    target_normal_json: str = "",
    target_point_json: str = "",
) -> str:
    """Create reference geometry (plane, axis, or point) in the active part.
    type='plane': offset plane from ref_plane_name by offset (meters), OR angled plane through
        axis_name at angle_deg (degrees) from ref_plane_name when axis_name is non-empty, OR an
        arbitrary fixed tilted plane via CreatePlaneFixed2 when origin_json + xdir_json + ydir_json
        (3-element JSON arrays in meters) are provided.
        NOTE (v0.18.1 / B2): SolidWorks CreatePlaneFixed2 guarantees the infinite plane passes through
        the 3 points, NOT that origin_json becomes the sketch origin (SW projects global origin onto
        the plane and may flip axes). On COMPLETED, result_geometry.frame reports the ACTUAL RefPlane
        coordinate frame {origin, xdir, ydir, normal} — project 3D points into that frame before sketching.
    type='axis': axis at intersection of two entities. Provide entity1_name, entity1_type, entity2_name, entity2_type (e.g. 'Top Plane'/'PLANE' and 'Right Plane'/'PLANE').
    type='point': reference point at vertex (px, py, pz). Coordinates must match an existing vertex exactly.
    Returns the created feature name (e.g. 'Plane1', 'Axis1', 'Point1') plus actual frame for planes."""
    params = {
        "type": type,
        "ref_plane_name": ref_plane_name,
        "offset": offset,
        "entity1_name": entity1_name,
        "entity1_type": entity1_type,
        "entity2_name": entity2_name,
        "entity2_type": entity2_type,
        "px": px, "py": py, "pz": pz,
    }
    if axis_name:
        params["axis_name"] = axis_name
        params["angle_deg"] = angle_deg
    if origin_json and xdir_json and ydir_json:
        params["origin_json"] = origin_json
        params["xdir_json"] = xdir_json
        params["ydir_json"] = ydir_json
    if mode:
        params["mode"] = mode
    if curve_name:
        params["curve_name"] = curve_name
    if percentage >= 0.0:
        params["percentage"] = percentage
    if point_name:
        params["point_name"] = point_name
    if orient_xdir_json and orient_ydir_json:
        params["orient_xdir_json"] = orient_xdir_json
        params["orient_ydir_json"] = orient_ydir_json
    if target_normal_json:
        params["target_normal_json"] = target_normal_json
    if target_point_json:
        params["target_point_json"] = target_point_json
    return _call("add_reference_geometry", params)


# ---------------------------------------------------------------------------
def _fail(message: str):
    """Raise ToolError for adapter-side FAILED outcomes so MCP sets isError=true consistently."""
    raise ToolError(message)


# ---------------------------------------------------------------------------
# Tool: create_pattern
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def create_pattern(
    pattern_type: Literal["linear", "circular", "mirror", "curve"],
    feature_name: str = "",
    spacing: Annotated[float, Field(
        gt=0, description="Linear/curve pattern spacing in METERS")] = 0.01,
    count: Annotated[int, Field(
        ge=2, description="Total instances incl. seed (>= 2)")] = 2,
    direction: Literal["X", "Y", "Z"] = "X",
    count2: Annotated[int, Field(
        ge=1, description="Second-direction instances (1 = off)")] = 1,
    spacing2: Annotated[float, Field(
        gt=0, description="Second-direction spacing in METERS")] = 0.01,
    flip: bool = False,
    axis_name: str = "",
    angle: Annotated[float, Field(
        gt=0, le=360, description="Circular pattern angle in DEGREES")] = 90.0,
    equal_spacing: bool = True,
    features_json: str = "[]",
    bodies_json: str = "[]",
    plane: str = "",
    plane_face_index: int = -1,
    geometry_pattern: bool = False,
    knit_surfaces: bool = False,
    skip_instances: str = "[]",
    curve_name: str = "",
    tangent_to_curve: bool = True,
    offset_curve: bool = False,
) -> str:
    """Create a linear, circular, mirror, or curve-driven feature pattern.
    UNSUPPORTED: component_pattern is NOT supported by this tool (only
        'linear', 'circular', 'mirror', and 'curve' are accepted).
    pattern_type='linear': repeats feature_name (or multiple seeds in features_json, all selected at mark=4)
        along direction ('X', 'Y', or 'Z') with spacing (meters) and count instances.
        flip=True patterns toward the NEGATIVE axis (default False = positive).
        Direction maps to default planes: X→Right Plane normal, Y→Top Plane normal, Z→Front Plane normal.
        KNOWN LIMIT: count2/spacing2 are kept for schema compatibility only — passing count2 > 1 fails
        fast with UNSUPPORTED_SECOND_DIRECTION because no direction-2 entity is wired; compose a 2D
        grid as a second linear pattern of the first pattern instead.
    pattern_type='circular': repeats feature_name OR multiple seeds in features_json around axis_name
        (reference axis, e.g. 'Axis1') with count instances. All seeds are selected at mark=4.
        geometry_pattern is wired to FeatureCircularPattern4's fifth argument: true uses geometry
        without re-solving each feature, important for context-dependent seeds such as up_to_body.
        Create the axis first with add_reference_geometry(type='axis', ...).
        equal_spacing=True (default): angle is the TOTAL spread (use 360 for a full ring); count instances are
            evenly divided across it and NEVER overlap (count distinct == count).
        equal_spacing=False: angle is the spacing BETWEEN adjacent instances. count*angle can exceed 360, in which
            case later instances WRAP and overlap earlier ones, so the number of DISTINCT instances < count.
        Round-trip: analyze_model reports a CirPattern's instances, equal_spacing, spacing_deg plus
        the EFFECTIVE distinct_instances and a `wraps` flag. Either replay the stored form verbatim,
        or — when it wraps — use the equivalent full ring (count=distinct_instances, angle=360,
        equal_spacing=True). Both give the same geometry.
    pattern_type='mirror': mirrors one or more FEATURES (features_json) or SOLID BODIES (bodies_json, e.g. '[0]')
        about a plane (plane or plane_face_index). Optional knit_surfaces=True sets InsertMirrorFeature2 KnitSurface;
        geometry_pattern=True mirrors geometry without solving each feature.
    pattern_type='curve': repeats feature_name / features_json OR bodies_json (BodyPattern=True, mark=256) along curve_name (sketch or curve
        feature name, e.g. 'Sketch2') using count instances, either equal_spacing=True or explicit
        spacing (meters), with tangent_to_curve (default True) and optional offset_curve / flip / skip_instances.
    On COMPLETED the result includes result_geometry {volume, faces, edges} after the pattern — verify from
        this instead of a separate analyze_model.
    Returns the created pattern feature name."""
    return _call(
        "create_pattern",
        {
            "pattern_type": pattern_type,
            "feature_name": feature_name,
            "spacing": spacing,
            "count": count,
            "direction": direction,
            "count2": count2,
            "spacing2": spacing2,
            "flip": flip,
            "axis_name": axis_name,
            "angle": angle,
            "equal_spacing": equal_spacing,
            "features_json": features_json,
            "bodies_json": bodies_json,
            "plane": plane,
            "plane_face_index": plane_face_index,
            "geometry_pattern": geometry_pattern,
            "knit_surfaces": knit_surfaces,
            "skip_instances": skip_instances,
            "curve_name": curve_name,
            "tangent_to_curve": tangent_to_curve,
            "offset_curve": offset_curve,
        },
    )


# ---------------------------------------------------------------------------
# Tool: set_part_material
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def set_part_material(
    material_name: str = "",
    library: str = "SolidWorks Materials",
    density_override: Annotated[float, Field(ge=0.0, description="Optional direct density override in kg/m^3 (0 = disabled; works even without an installed material library)")] = 0.0,
) -> str:
    """Assign a material and/or direct density override to the active part document.
    material_name: exact library name (e.g. '1060 Alloy', 'AISI 1020', 'ABS') — optional if density_override > 0.
    library: material library name (default 'SolidWorks Materials').
    density_override: optional density in kg/m^3 written to swMaterialPropertyDensity so mass & inertia
    match even when the host lacks a localized material database."""
    params: dict = {"material_name": material_name, "library": library}
    if density_override > 0:
        params["density_override"] = density_override
    return _call("set_part_material", params)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Tool: capture_view (v0.18.1 — A1 viewport screenshot & view orientation)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def capture_view(
    file_path: str,
    view: Literal["isometric", "front", "back", "left", "right", "top", "bottom", "trimetric", "dimetric", "current"] = "isometric",
    width: Annotated[int, Field(ge=64, le=4096, description="Image width in pixels")] = 1280,
    height: Annotated[int, Field(ge=64, le=4096, description="Image height in pixels")] = 800,
    zoom_to_fit: bool = True,
    zoom_factor: Annotated[float, Field(gt=0.01, le=20.0, description="Post-fit zoom factor (1.0 = no change)")] = 1.0,
    rotate_x: float = 0.0,
    rotate_y: float = 0.0,
    hide_all_types: bool = True,
    document: str = "",
    return_image: bool = False,
    views: str = "",
):
    """Capture a viewport screenshot (.png or .bmp) of the active (or named) SolidWorks document (v0.18.1 + v0.19.0 + v0.23.0).
    Sets standard view orientation ('isometric'|'front'|'back'|'left'|'right'|'top'|'bottom'|'trimetric'|'dimetric'|'current'),
    temporarily applies hide_all_types (default True) and restores the previous user preference after capture (v0.18.4),
    zooms to fit + zoom_factor, rotates about center (rotate_x/rotate_y in radians), and writes the PNG/BMP image to
    file_path. Does not bump state_version; if document is specified, activates that open document first.
    return_image (optional, default False, v0.19.0): when True, returns both the text receipt AND MCP ImageContent
    (image/png or image/bmp) so MCP clients without local file access can inspect the rendered model directly.
    views (optional, default '', v0.23.0): multi-view batch capture shortcut — pass 'quad' for
    ['isometric','front','top','right'] or a comma-separated list like 'isometric,front,right'. Saves each
    view to '<stem>_<view><ext>' and returns all receipts (plus all ImageContent items when return_image=True)."""
    _VALID_VIEWS = {"isometric", "front", "back", "left", "right", "top", "bottom", "trimetric", "dimetric", "current"}
    if views and views.strip():
        raw_v = views.strip().lower()
        view_list = ["isometric", "front", "top", "right"] if raw_v == "quad" else [
            v.strip() for v in raw_v.split(",") if v.strip()
        ]
        bad = [v for v in view_list if v not in _VALID_VIEWS]
        if bad or not view_list:
            _fail(f"FAILED | INVALID_PARAMETER | capture_view views contains invalid view(s): {bad or view_list}")
        stem, ext = os.path.splitext(file_path)
        ext = ext or ".png"
        receipts: list[str] = []
        images: list = []
        for vname in view_list:
            vpath = f"{stem}_{vname}{ext}"
            params: dict = {
                "file_path": vpath,
                "view": vname,
                "width": width,
                "height": height,
                "zoom_to_fit": zoom_to_fit,
                "zoom_factor": zoom_factor,
                "rotate_x": rotate_x,
                "rotate_y": rotate_y,
                "hide_all_types": hide_all_types,
            }
            if document and document.strip():
                params["document"] = document.strip()
            rcpt = _call("capture_view", params)
            receipts.append(f"[{vname}] {rcpt}")
            if return_image:
                abs_vpath = os.path.abspath(vpath)
                if os.path.isfile(abs_vpath):
                    with open(abs_vpath, "rb") as fh:
                        b64 = base64.b64encode(fh.read()).decode("ascii")
                    mime = "image/bmp" if abs_vpath.lower().endswith(".bmp") else "image/png"
                    images.append(mcp_types.ImageContent(type="image", data=b64, mime_type=mime))
        summary = f"COMPLETED | multi_view={len(view_list)} ({','.join(view_list)})\n" + "\n".join(receipts)
        if return_image and images:
            return [mcp_types.TextContent(type="text", text=summary)] + images
        return summary

    params: dict = {
        "file_path": file_path,
        "view": view,
        "width": width,
        "height": height,
        "zoom_to_fit": zoom_to_fit,
        "zoom_factor": zoom_factor,
        "rotate_x": rotate_x,
        "rotate_y": rotate_y,
        "hide_all_types": hide_all_types,
    }
    if document and document.strip():
        params["document"] = document.strip()
    receipt = _call("capture_view", params)
    if return_image:
        abs_path = os.path.abspath(file_path)
        if os.path.isfile(abs_path):
            with open(abs_path, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
            mime = "image/bmp" if abs_path.lower().endswith(".bmp") else "image/png"
            return [
                mcp_types.TextContent(type="text", text=receipt),
                mcp_types.ImageContent(type="image", data=b64, mime_type=mime),
            ]
    return receipt


# ---------------------------------------------------------------------------
# Tool: set_body_appearance (v0.18.1 — A2 per-body RGB/transparency & display control)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def set_body_appearance(
    body_index: int = -1,
    body_name: str = "",
    rgb_json: str = "",
    ambient: Annotated[float, Field(ge=0.0, le=1.0)] = 0.5,
    diffuse: Annotated[float, Field(ge=0.0, le=1.0)] = 0.8,
    specular: Annotated[float, Field(ge=0.0, le=1.0)] = 0.5,
    shininess: Annotated[float, Field(ge=0.0, le=1.0)] = 0.4,
    transparency: Annotated[float, Field(ge=0.0, le=1.0)] = 0.0,
    emission: Annotated[float, Field(ge=0.0, le=1.0)] = 0.0,
    visible: Optional[bool] = None,
    hide_all_types: Optional[bool] = None,
    hide_sketches_and_planes: Optional[bool] = None,
) -> str:
    """Set per-body visual appearance (RGB, optical properties, transparency), body visibility,
    and/or hide all reference types (sketches/planes/axes/origins) in the active SolidWorks part (v0.18.1 + v0.27.0).
    Target a body by body_index (0-based solid+sheet index from analyze_model('bodies'), preferred since
    body names change with downstream features) or body_name. rgb_json accepts '[r, g, b]' in 0..1 or 0..255.
    Pass hide_all_types=True to hide all sketches/planes/origins via swViewDisplayHideAllTypes, or
    hide_sketches_and_planes=True to permanently blank every visible 2D/3D sketch and reference plane/axis/origin
    inside the document before saving (so it opens cleanly even with hide_all_types=False).
    Refreshes viewport via GraphicsRedraw2 and returns readback material_property_values."""
    params: dict = {
        "body_index": body_index,
        "body_name": body_name,
        "rgb_json": rgb_json,
        "ambient": ambient,
        "diffuse": diffuse,
        "specular": specular,
        "shininess": shininess,
        "transparency": transparency,
        "emission": emission,
    }
    if visible is not None:
        params["visible"] = visible
    if hide_all_types is not None:
        params["hide_all_types"] = hide_all_types
    if hide_sketches_and_planes is not None:
        params["hide_sketches_and_planes"] = hide_sketches_and_planes
    return _call("set_body_appearance", params)


# ---------------------------------------------------------------------------
# Tool: set_component_appearance (v0.19.0 — assembly component RGB/transparency/visibility)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def set_component_appearance(
    component_name: str = "",
    rgb_json: str = "",
    ambient: Annotated[float, Field(ge=0.0, le=1.0)] = 0.5,
    diffuse: Annotated[float, Field(ge=0.0, le=1.0)] = 0.8,
    specular: Annotated[float, Field(ge=0.0, le=1.0)] = 0.5,
    shininess: Annotated[float, Field(ge=0.0, le=1.0)] = 0.4,
    transparency: Annotated[float, Field(ge=0.0, le=1.0)] = 0.0,
    emission: Annotated[float, Field(ge=0.0, le=1.0)] = 0.0,
    visible: Optional[bool] = None,
    hide_all_types: Optional[bool] = None,
) -> str:
    """Set per-component visual appearance (RGB, optical properties, transparency), component visibility,
    and/or hide all reference types in the active SolidWorks ASSEMBLY (v0.19.0).
    component_name: exact runtime component Name2 from analyze_assembly('components'), e.g. 'Part1-1'.
    rgb_json accepts '[r, g, b]' in 0..1 or 0..255. visible=True/False shows or hides the component.
    Refreshes viewport via GraphicsRedraw2 and returns readback material_property_values."""
    params: dict = {
        "component_name": component_name,
        "rgb_json": rgb_json,
        "ambient": ambient,
        "diffuse": diffuse,
        "specular": specular,
        "shininess": shininess,
        "transparency": transparency,
        "emission": emission,
    }
    if visible is not None:
        params["visible"] = visible
    if hide_all_types is not None:
        params["hide_all_types"] = hide_all_types
    return _call("set_component_appearance", params)


# ---------------------------------------------------------------------------
# Tool: sheet_metal_feature
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def sheet_metal_feature(
    feature_type: Literal["base_flange", "edge_flange", "edge_flange_sketch", "edge_flange_finish",
                          "hem", "flat_pattern", "sketched_bend",
                          "miter_flange", "closed_corner", "convert_to_sheet_metal"],
    thickness: Annotated[float, Field(
        gt=0, description="Sheet thickness in METERS")] = 0.001,
    bend_radius: Annotated[float, Field(
        gt=0, description="Bend radius in METERS")] = 0.001,
    k_factor: Annotated[float, Field(
        gt=0, lt=1, description="Neutral-axis K-factor (0..1)")] = 0.5,
    ex: float = 0.0,
    ey: float = 0.0,
    ez: float = 0.0,
    flange_length: Annotated[float, Field(
        gt=0, description="Edge flange or hem length in METERS; for edge_flange use >= 2*thickness+1mm (KNOWN-LIMITATIONS #11)")] = 0.02,
    angle: Annotated[float, Field(
        gt=0, le=360, description="Bend/hem angle in DEGREES (edge_flange/sketched_bend default 90; tear_drop/rolled hem up to 360)")] = 90.0,
    use_default_radius: bool = False,
    flip: bool = False,
    bend_position: Literal["", "centerline", "material_inside", "material_outside", "bend_outside", "bend_sharp", "bend_tangent"] = "",
    fixed_face_index: int = -1,
    fixed_x: float = 0.0,
    fixed_y: float = 0.0,
    fixed_z: float = 0.0,
    reverse_thickness: bool = False,
    symmetric_thickness: bool = False,
    width: Annotated[float, Field(ge=0.0, description="base_flange open-profile extrusion width in METERS (0 = closed-profile tab / SW default)")] = 0.0,
    mid_plane: bool = False,
    clear_profile: bool = True,
    edge_index: int = -1,
    edge_indices: str = "[]",
    hem_type: Literal["closed", "open", "tear_drop", "rolled"] = "closed",
    gap_distance: Optional[float] = None,
    miter_gap: Annotated[float, Field(ge=0.0, description="hem miter gap between adjacent edges in METERS")] = 0.0002,
    relief_type: Literal["", "rectangular", "tear", "obround", "none"] = "",
    relief_ratio: Annotated[float, Field(ge=0.0, description="Custom bend relief ratio (0 = default 0.5)")] = 0.0,
    relief_width: Annotated[float, Field(ge=0.0, description="Custom bend relief width in METERS (0 = SW default)")] = 0.0,
    relief_depth: Annotated[float, Field(ge=0.0, description="Custom bend relief depth in METERS (0 = SW default)")] = 0.0,
    sketch_names: str = "",
    use_default_relief: bool = True,
    length_type: Literal["", "outer_virtual_sharp", "inner_virtual_sharp", "tangent_bend"] = "",
    profile_sketch: str = "",
    trim_side_bends: bool = False,
    start_offset: float = 0.0,
    end_offset: float = 0.0,
    face_indices: str = "[]",
    corner_type: Literal["butt", "overlap", "underlap"] = "butt",
    overlap_ratio: float = 1.0,
    open_bend_region: bool = False,
    bend_edge_indices: str = "[]",
    keep_body: bool = False,
    find_bends: bool = False,
) -> str:
    """Create sheet metal features on the active part. Lengths METERS, angles DEGREES.

    'base_flange' — a sheet metal base from the ACTIVE sketch profile; exits sketch mode.
        thickness · bend_radius (default = thickness) · k_factor (0.5).
        For OPEN-profile sketches (e.g. an L-bend or U-channel contour), pass width (> 0 meters;
        optional mid_plane=True) to set the extrusion width directly instead of SolidWorks's 1 mm default.
        THICKENING SIDE IS A BUILD DECISION, and it is silent when wrong: `reverse_thickness`
        thickens to the OPPOSITE side of the sketch plane, `symmetric_thickness` splits ±t/2.
        Rebuilding an analyzed part, replay the original's own flags (analyze_model(features)
        reports them on the SMBaseFlange) — they also set the sheet orientation later bends fold
        against, so a wrong side fails downstream and less clearly.
    'edge_flange' — a DEFAULT-profile (full-edge-width) flange on an existing sheet metal edge.
        Select by edge_index (from analyze_model(edges), PREFERRED — a coordinate pick can miss a
        real edge) or a point ex/ey/ez on it. flange_length · angle (90).
    'edge_flange_sketch' + 'edge_flange_finish' — the CUSTOM-profile flange, in two calls. The
        sketch call takes the attach edge (edge_index preferred, else ex/ey/ez), generates the
        edge-linked profile sketch (the API accepts ONLY a sketch it generated), clears it
        (clear_profile) and leaves it ACTIVE, echoing the sketch's MEASURED frame — express your
        profile in THAT frame. Draw with add_sketch_entity, then call the finish with the SAME
        edge (+ angle, bend_radius or use_default_radius, bend_position). The profile defines the
        outline, so flange_length is ignored.
    'sketched_bend' — bends the sheet about the bend LINE(S) in the ACTIVE sketch (draw them on a
        sheet face with create_sketch + add_sketch_entity first; the sketch must still be active).
        The side that stays PUT is the fixed face: fixed_face_index (from analyze_model(faces),
        PREFERRED) or fixed_x/y/z, a 3D point ON that face. angle (90) · bend_radius, or
        use_default_radius=True to take the sheet's default and ignore it · flip reverses the fold
        direction · bend_position 'centerline' (default) | 'material_inside' | 'material_outside' |
        'bend_outside', matching the `position` analyze_model(features) reports on an SM3dBend, so a
        recipe value replays as-is. ONE sketch with SEVERAL bend lines makes one feature with one
        bend per line.
    'flat_pattern' — unfolds every bend. No extra parameters; needs an existing base_flange.

    A wrong fold is expensive: there is no sketch-entity move/delete tool, so repairing one costs
    deleting the feature and re-creating it. And a mirrored fold is invisible to volume, area AND
    topology alike — read one bend face back after building (recipe R14)."""
    params = {
        "feature_type": feature_type,
        "thickness": thickness,
        "bend_radius": bend_radius,
        "k_factor": k_factor,
        "ex": ex, "ey": ey, "ez": ez,
        "flange_length": flange_length,
        "angle": angle,
        "use_default_radius": use_default_radius,
        "flip": flip,
        "fixed_x": fixed_x, "fixed_y": fixed_y, "fixed_z": fixed_z,
        "reverse_thickness": reverse_thickness,
        "symmetric_thickness": symmetric_thickness,
        "clear_profile": clear_profile,
    }
    if bend_position:
        params["bend_position"] = bend_position
    if width > 0:
        params["width"] = width
    if mid_plane:
        params["mid_plane"] = True
    if fixed_face_index >= 0:
        params["fixed_face_index"] = fixed_face_index
    if edge_index >= 0:
        params["edge_index"] = edge_index
    if edge_indices and edge_indices.strip() not in ("", "[]"):
        params["edge_indices"] = edge_indices.strip()
    if feature_type == "hem":
        params["hem_type"] = hem_type
        params["miter_gap"] = miter_gap
    if gap_distance is not None:
        params["gap_distance"] = gap_distance
    if relief_type:
        params["relief_type"] = relief_type
    if relief_ratio > 0:
        params["relief_ratio"] = relief_ratio
    if relief_width > 0:
        params["relief_width"] = relief_width
    if relief_depth > 0:
        params["relief_depth"] = relief_depth
    if sketch_names and sketch_names.strip() not in ("", "[]"):
        params["sketch_names"] = sketch_names.strip()
    if not use_default_relief:
        params["use_default_relief"] = False
    if length_type:
        params["length_type"] = length_type
    if profile_sketch:
        params["profile_sketch"] = profile_sketch
    if trim_side_bends:
        params["trim_side_bends"] = True
    if start_offset != 0.0:
        params["start_offset"] = start_offset
    if end_offset != 0.0:
        params["end_offset"] = end_offset
    if face_indices and face_indices.strip() not in ("", "[]"):
        params["face_indices"] = face_indices.strip()
    if feature_type == "closed_corner":
        params["corner_type"] = corner_type
        params["overlap_ratio"] = overlap_ratio
        params["open_bend_region"] = open_bend_region
    if bend_edge_indices and bend_edge_indices.strip() not in ("", "[]"):
        params["bend_edge_indices"] = bend_edge_indices.strip()
    if keep_body:
        params["keep_body"] = True
    if find_bends:
        params["find_bends"] = True
    return _call("sheet_metal_feature", params)


# ---------------------------------------------------------------------------
# Tool: modify_dimension
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def modify_dimension(
    name: str,
    value: float,
) -> str:
    """Change a named display dimension's value — the UNIVERSAL parametric edit (variant keystone).
    name: the dimension full-name exactly as analyze_model(features) reports it, e.g.
          'D1@Boss-Extrude1@Part.Part' or 'D1@Sketch1'.
    value: the new value in SI units — METERS for a length/distance, RADIANS for an angle
          (e.g. 0.036 = 36mm; 0.5236 = 30°). NOT mm/degrees.
    Workflow: analyze_model(analysis_type='features') → read a feature's dimension name + value (SI) →
          modify_dimension(name, new_value) → analyze again to confirm. Bumps state_version (geometry
          changes, unlike analyze). On COMPLETED the result carries result_geometry
          {dimension, previous, requested, effective, rebuild_ok}: the value read back from SolidWorks
          AFTER rebuild. Fails closed with automatic rollback (no state_version bump) on rejected/clamped
          values, driven dimensions, or new rebuild errors (DIMENSION_VALUE_REJECTED /
          DIMENSION_REBUILD_FAILED / DIMENSION_DRIVEN / INVALID_DIMENSION_VALUE)."""
    return _call("modify_dimension", {"name": name, "value": value})


# ---------------------------------------------------------------------------
# Tool: edit_feature
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def edit_feature(
    feature_name: str,
    action: Literal["suppress", "unsuppress", "delete", "rename"],
    new_name: str = "",
    delete_absorbed: bool = False,
    delete_children: bool = False,
    dry_run: bool = False,
) -> str:
    """Structurally edit an existing feature by name (suppress / unsuppress / delete / rename).
    feature_name: exact feature-tree name, e.g. 'Boss-Extrude1', 'Cut-Extrude1', 'CirPattern1'
          (get the names from analyze_model(analysis_type='features')).
    action='suppress':   removes the feature (and anything dependent on it) from the build WITHOUT deleting it.
    action='unsuppress': brings a suppressed feature back into the build.
    action='delete':     permanently removes the feature (works for ANY feature type, incl. sketches and reference geometry).
          Returns post-delete result_geometry body summary (body_count / surface_body_count) plus impact_audit
          (body split, volume/area delta, new error features) so downstream breakage is immediately visible.
    action='rename':     renames the feature; requires new_name.
    new_name: required only for action='rename' (ignored otherwise).
    delete_absorbed: action='delete' only (default False — intentionally conservative vs
        delete_feature's default True so absorbed child sketches are preserved for reuse unless
        explicitly requested).
    delete_children: action='delete' only (default False) — also delete dependent downstream features.
    dry_run: action='delete'|'suppress' only (default False) — return dependency preflight report
        (direct/transitive children, risk_level, rebind_note) without mutating the document or state_version.
    Bumps state_version (unless dry_run=True). WARNING: suppress and delete CHANGE the model topology, so any
    coordinate / edge / face selection captured earlier may no longer resolve — re-run analyze_model
    (analysis_type='edges' or 'features') after a structural edit before selecting geometry again."""
    params: dict = {"feature_name": feature_name, "action": action, "new_name": new_name}
    if action == "delete":
        params["delete_absorbed"] = delete_absorbed
        params["delete_children"] = delete_children
    if dry_run and action in ("delete", "suppress"):
        params["dry_run"] = True
    return _call("edit_feature", params)


@mcp.tool(structured_output=False)
def delete_feature(
    feature_name: str,
    delete_absorbed: bool = True,
    delete_children: bool = False,
    dry_run: bool = False,
) -> str:
    """Delete a single named feature from the active document without discarding the whole model.
    feature_name: exact feature-tree name from analyze_model(features).
    delete_absorbed: also delete absorbed child sketches for complete cleanup (default True;
        contrasts intentionally with edit_feature(action='delete') which defaults to False).
    delete_children: also delete dependent downstream features (default False).
    dry_run: default False — when True, returns dependency preflight report (direct/transitive children,
        is_imported_basebody, risk_level, rebind_note) without mutating the document or state_version.
    On actual delete, runs post-delete impact audit (body_count delta, volume/area delta, new error
    features) and sets verified=false + DAMAGE_WARNING if downstream breakage is detected."""
    params: dict = {
        "feature_name": feature_name,
        "delete_absorbed": delete_absorbed,
        "delete_children": delete_children,
    }
    if dry_run:
        params["dry_run"] = True
    return _call("delete_feature", params)


# ---------------------------------------------------------------------------
# Tool: activate_document
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def activate_document(title: str) -> str:
    """Switch the ACTIVE SolidWorks document to an already-open one by its title (e.g. 'gear' or
    'gear.SLDPRT'). Use this to read/compare another open part — e.g. activate the original, analyze_model
    it, then activate your copy — without OS window switching. Does NOT change geometry or state_version.
    The document must already be OPEN. Returns the now-active document title."""
    return _call("activate_document", {"title": title})


# ---------------------------------------------------------------------------
# RESOURCE surface: the IR-generation recipe + the two cad-planner contract JSONs
#
# These were the `get_recipe(section=...)` tool until 2026-07-30 (ADR-069). They are now MCP
# *resources*: the content is large, near-static, identical for every caller and re-read
# constantly — exactly what `resources/read` + the 2026-07-28 `ttlMs`/`cacheScope` hints are for.
# MEASURED reason to move (not estimated): `get_recipe` cost 2,369 chars of `tools/list` on EVERY
# turn (2.97% of the 47-tool surface; 1,928 of it the docstring), paid whether or not any recipe
# was read. A resource read costs ~50 chars MORE than the equivalent tool result (the
# `uri`+`mimeType` wrapper), so the win is entirely the per-turn surface — which is why the tool
# had to GO, not sit beside the resources.
#
# Shape decided with the user (2026-07-30):
#   - EVERY section is its own STATIC resource. Probe finding: templated URIs are readable but
#     appear in NO listing (`resources/list` shows static entries only), so a template-only
#     surface would be undiscoverable. Static-per-section makes ONE `resources/list` the manifest.
#   - `recipe://usage/{section}` stays as a TEMPLATE ALIAS so a slug guessed from the index
#     still resolves. Concrete resources win over templates in the SDK's resolution order, so
#     the static entries above are never shadowed by it.
#   - Version lives in the BODY only (`Version: 0.21.0`), never in the URI: bumps must not
#     break the URI pointers embedded in the tool docstrings below.
#   - The FROZEN `slddrw-testing-recipe-usage.md` pair (ADR-063) is deliberately NOT served —
#     it stays a repo file; port from it consciously if a rule there is wanted again.
# The recipe's PRIVATE full edition (`recipe.md`) is NEVER served — it carries lesson history and
# provenance, is gitignored, and only the PUBLIC `-usage` twin appears on this surface.
# ---------------------------------------------------------------------------
_CAD_PLANNER_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner"))

# The served section slugs, EXPLICIT (this replaces get_recipe's `Literal[...]`). The surface is
# under the user's control by decision: a new `## slug — title` in recipe-usage.md does NOT
# publish itself as a resource until it is added here, deliberately.
_RECIPE_SECTIONS = (
    "contract", "canonicalization", "forward", "mapping", "mapping_part",
    "mapping_sheet_metal", "mapping_assembly", "verification", "reverse", "coverage",
    "acceptance_sop",
)


def _recipe_sections():
    """Parse cad-planner/recipe-usage.md into its version header + {slug: (title, body)} by the
    '## slug — title' section headers. Read fresh on every call — the file ships with the server
    and is small; no caching keeps edits live without a reconnect."""
    path = os.path.join(_CAD_PLANNER_DIR, "recipe-usage.md")
    with open(path, "r", encoding="utf-8-sig") as fh:
        text = fh.read()
    sections = {}
    current = None
    for line in text.splitlines():
        if line.startswith("## ") and " — " in line:
            slug, _, title = line[3:].partition(" — ")
            current = slug.strip()
            sections[current] = [title.strip(), []]
        elif current is not None:
            sections[current][1].append(line)
    header = text.split("\n## ", 1)[0]  # the version/preamble block above the first section
    return header, {k: (t, "\n".join(body).strip()) for k, (t, body) in sections.items()}


def _recipe_section_text(section: str) -> str:
    """One section, rendered with its own `## slug — title` header restored.

    Read FRESH from disk on every call (via _recipe_sections), so editing recipe-usage.md goes
    live with no reconnect — only the registration metadata below is snapshotted at import."""
    _header, sections = _recipe_sections()
    if section not in sections:
        # MUST be ResourceError: the SDK re-raises ResourceError/MCPError verbatim but replaces any
        # other exception's message with a generic "Error creating resource from template <uri>"
        # (templates.py). Verified live — a plain ValueError left the caller with no idea what the
        # valid slugs were, and a model that guesses (e.g. 'drawing', which was in the retired
        # get_recipe enum but is not a section) needs the list to self-correct in one step.
        raise ResourceError(
            f"'{section}' is not a served recipe section. Served: "
            f"{', '.join(_RECIPE_SECTIONS)}. Read recipe://usage/index for the full surface.")
    title, body = sections[section]
    return f"## {section} — {title}\n\n{body}"


def _contract_json(filename: str) -> str:
    with open(os.path.join(_CAD_PLANNER_DIR, "contracts", filename),
              "r", encoding="utf-8-sig") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# The IR schema, as the MODEL needs it (payload trim, 2026-09-07)
# ---------------------------------------------------------------------------
# `feature-graph.schema.json` serves two audiences at once and only one of them is the model.
# Gate 3 (`pycompiler/tests/test_ir_schema_contract.py`) machine-diffs every ARRAY under
# `covered_subset` against ir_schema.py's frozensets, and the prose beside those arrays documents
# that contract for whoever maintains it. So the FILE cannot be trimmed — the trim happens HERE,
# at serve time, on the copy the model receives.
#
# Dropped for every profile (measured; none of it is model-facing):
#   _meta.status                                2,135 B — the version narrative (IR-ADR references,
#                                                         "do NOT freeze before the MAT v1 set
#                                                         arrives"): a developer's changelog.
#   covered_subset._note/._grammar_note/.assumptions
#                                               1,529 B — half of it gate 3's own machine-diff
#                                                         instructions ("every ARRAY in this block
#                                                         is diffed against ir_schema.py").
# The covered_subset ARRAYS are left untouched: ~1,400 B carrying the entire capability list, the
# highest-value bytes in the file.
_SCHEMA_DEV_ONLY_SUBSET_KEYS = ("_note", "_grammar_note", "assumptions")

# What a PROFILE drops on top of that. Two values, because only two of them mean anything:
# `part` keeps every feature type ON PURPOSE — a drawing job does not know it is sheet metal until
# R21 decides, so the sheet-metal vocabulary must stay reachable. (A 'sheet_metal' profile would
# therefore be byte-identical to 'part', and an 'assembly' profile identical to 'all'; offering
# either would advertise a filter that does not exist.)
_SCHEMA_PROFILE_DROPS = {
    "all": (),
    "part": ("assembly_types_v06",),
}


def _feature_graph_schema_text(profile: str = "all") -> str:
    """`feature-graph.schema.json` with the developer-only blocks removed, re-serialized compactly.

    Falls back to the raw file if it will not parse: a malformed schema must still reach the caller
    (an unreadable capability registry is a loud failure, not a silent empty one).
    """
    raw = _contract_json("feature-graph.schema.json")
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw
    meta = doc.get("_meta")
    if isinstance(meta, dict):
        meta.pop("status", None)
    subset = doc.get("covered_subset")
    if isinstance(subset, dict):
        for key in _SCHEMA_DEV_ONLY_SUBSET_KEYS:
            subset.pop(key, None)
    for key in _SCHEMA_PROFILE_DROPS.get(profile, ()):
        doc.pop(key, None)
    return json.dumps(doc, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# Tool: get_recipe  (RESTORED 2026-09-03, ADR-077 — reverses ADR-069's retirement)
# ---------------------------------------------------------------------------
# ADR-069 moved the recipe from a TOOL to 13 MCP resources on a measured saving of 2,146 chars of
# `tools/list` per turn. The measurement was right; the assumption underneath it was not. MCP has
# three primitives and only ONE of them is in the MODEL's action space:
#
#     tool      tools/call       <- the model can call this
#     resource  resources/read   <- the CLIENT calls this; the model needs a host-provided bridge
#     prompt    prompts/get      <- the user invokes this
#
# ADR-069 probed the host and found it DID bridge resources for the model, so the migration looked
# safe. That bridge is gone: neither this host nor the one running the isolated tests exposes any
# `ReadMcpResource`-style tool, so the recipe left the model's action space entirely. Two isolated
# reconstructions of f-3 both reported they could not read `recipe://usage/reverse` and proceeded
# on their own judgement — which is exactly the "a resource no host reads is WORSE than a tool"
# risk ADR-069 named and accepted. A server cannot push a resource at a model; the only handle we
# can put in a model's hand is a TOOL. So the tool comes back.
#
# The RESOURCES STAY. They are spec-correct, the user can attach them by hand, and a host that
# does bridge them still benefits. Both channels read the same `recipe-usage.md` on every call, so
# there is exactly one copy of the rules and no sync burden.
@mcp.tool(structured_output=False)
def get_recipe(
    section: Literal["index", "contract", "canonicalization", "forward", "mapping",
                     "mapping_part", "mapping_sheet_metal", "mapping_assembly", "verification",
                     "reverse", "coverage", "acceptance_sop", "feature_graph_schema",
                     "analysis_artifact_schema"] = "index",
    profile: Literal["all", "part"] = "all",
) -> str:
    """The IR-generation recipe — REQUIRED READING before writing any Feature Graph IR
    (an artifact's `ir.graph`), reconstructing a part from a drawing, or producing a drawing
    meant for reconstruction. Serves the rules section-by-section so token cost stays
    proportional to the task.

    Call order for the ARTIFACT→IR flow: 'contract' + 'canonicalization' + 'mapping' first,
    then the vocabulary section matching the document ('mapping_part' / 'mapping_sheet_metal' /
    'mapping_assembly'), then 'verification' before labeling anything. 'forward' holds the
    INTENT→IR authoring discipline (grammar cheat-sheet, anchor design without an original,
    computed-expectation self-verification) — read it FIRST when writing a graph for
    submit_feature_graph from design intent. 'reverse' holds the DXF/DWG drawing→part
    reconstruction discipline (scale/DIMLFAC, edge classes, view clustering, projection
    standard, contour tiers, sheet-metal bend arithmetic) — read it FIRST when rebuilding a part
    from a 2D drawing, before you interpret a single number of `analyze_drawing`'s answer.

    section='index' (default): the version header + a one-line table of contents.
    section='feature_graph_schema': the Feature Graph IR schema / capability registry JSON —
        the node types and params the compiler accepts (what is NOT in it cannot be built).
        `profile='part'` drops the ASSEMBLY vocabulary from the answer (~2.4 KB) and is what a
        part or drawing→part job wants; every feature type stays, sheet metal included, because a
        drawing is not known to be sheet metal until you decide it (R21). `profile='all'`
        (default) is the whole registry.
    section='analysis_artifact_schema': the persistent analysis-artifact contract JSON
        (identity/hash, recipe, parameters, ir block + the formal 'verified' definition).
    section='acceptance_sop': the full SOLIDWORKS reverse-engineering, editability,
        final_reload, and mandatory CrossCAD-IR Layer 1 acceptance SOP (single source of truth).
    The same rules are also published as `recipe://usage/*` MCP resources; use whichever your
    host actually lets you reach. Read-only; does NOT touch SolidWorks or state_version."""
    if section == "feature_graph_schema":
        return _feature_graph_schema_text(profile)
    if section == "analysis_artifact_schema":
        return _contract_json("analysis-artifact.schema.json")
    header, sections = _recipe_sections()
    if section == "index":
        toc = "\n".join(f"- {slug} — {title}" for slug, (title, _b) in sections.items())
        return (f"{header.strip()}\n\nSections (pass as `section`):\n{toc}\n"
                "- feature_graph_schema — the IR schema / capability registry (JSON)\n"
                "- analysis_artifact_schema — the analysis-artifact contract (JSON)")
    return _recipe_section_text(section)


@mcp.resource("recipe://usage/index", name="recipe_index", mime_type="text/markdown",
              description="START HERE for IR work: the recipe version header + every section URI. "
                          "Rules for turning an analysis artifact or a 2D drawing into a Feature "
                          "Graph IR.")
def _recipe_index() -> str:
    """The table of contents, generated from the file so it can never drift from what is served."""
    header, sections = _recipe_sections()
    lines = []
    for slug in _RECIPE_SECTIONS:
        title = (sections.get(slug) or ("(missing from recipe-usage.md)",))[0]
        lines.append(f"- recipe://usage/{slug} — {title}")
    return (
        f"{header.strip()}\n\n"
        f"Sections (read by URI):\n" + "\n".join(lines) + "\n\n"
        "Contracts:\n"
        "- schema://feature-graph — the IR schema / capability registry (JSON). What is NOT in\n"
        "  it cannot be built; it doubles as the capability list.\n"
        "- schema://analysis-artifact — the persistent analysis-artifact contract (JSON):\n"
        "  identity/hash, recipe, parameter table, ir block + the formal 'verified' definition.\n\n"
        "Reading order — ARTIFACT→IR: contract + canonicalization + mapping, then the vocabulary\n"
        "section matching the document (mapping_part / mapping_sheet_metal / mapping_assembly),\n"
        "then verification BEFORE labeling anything. INTENT→IR (no original part): forward.\n"
        "DXF/DWG DRAWING→PART: reverse.\n\n"
        "External-source / Cross-CAD IR (crosscad-ir/1.0, e.g. imported from Creo):\n"
        "- Standard entry: `submit_feature_graph(graph=...|graph_file=..., fresh_document=True,\n"
        "  discard_on_failure=True, defer_mate_rebuild=True, checkpoint_path=...)` — no source\n"
        "  `.SLDPRT` required; `crosscad-ir/1.0` root (`schema_version`, `units: \"meters\"`, `nodes`)\n"
        "  and `circle.radius` are auto-normalized.\n"
        "- Strict verified-only replay: `rebuild_from_ir(artifact_path, allow_unverified=False)`.\n"
        "- Independent acceptance: `validate_part_reconstruction(baseline_path=...)` (Mode B\n"
        "  external `baseline.json`, 4-tier `crosscad_verdict` + principal inertia/axes).\n"
        "- D7 note: `move_copy_body` takes standard `(rot_x_deg, rot_y_deg, rot_z_deg)` (C# handles\n"
        "  SolidWorks `InsertMoveCopyBody2`'s internal `(RotZ, RotY, RotX)` parameter quirk).\n\n"
        "Full SOLIDWORKS reverse-engineering & CrossCAD-IR acceptance SOP:\n"
        "- Read `recipe://usage/acceptance_sop` (or `get_recipe(section=\"acceptance_sop\")`; in `search` mode\n"
        "  use `mechdog_call_tool(tool_name=\"get_recipe\", arguments_json='{\"section\":\"acceptance_sop\"}')`),\n"
        "  or invoke MCP prompt `reverse_engineer_sop`."
    )


def _register_recipe_sections() -> None:
    """Register one STATIC resource per served section.

    Static (not template-only) because a templated URI appears in NO listing — `resources/list`
    carries concrete resources only — so this is what makes the rule set DISCOVERABLE: one
    `resources/list` call returns every section with its title as the description.

    Titles are snapshotted at import for the descriptions (the listing metadata is fixed at
    registration time); the BODIES stay fresh per read. A missing/unreadable recipe-usage.md
    degrades to a generic description instead of killing the MCP server at startup — the same
    stance as the lazily-imported compiler.
    """
    try:
        _header, sections = _recipe_sections()
    except OSError:
        sections = {}
    for slug in _RECIPE_SECTIONS:
        title = (sections.get(slug) or ("",))[0]
        reader = (lambda s: lambda: _recipe_section_text(s))(slug)
        reader.__name__ = f"_recipe_{slug}"
        mcp.resource(
            f"recipe://usage/{slug}",
            name=f"recipe_{slug}",
            mime_type="text/markdown",
            description=(f"IR recipe — {title}" if title
                         else f"IR recipe section '{slug}' (see recipe://usage/index)"),
        )(reader)


_register_recipe_sections()


@mcp.resource("recipe://usage/{section}", name="recipe_section", mime_type="text/markdown",
              description="Alias: any recipe-usage.md section by slug. The per-section URIs above "
                          "are the discoverable form; this only catches a slug read off the index.")
def _recipe_section_alias(section: str) -> str:
    return _recipe_section_text(section)


def _parse_prompt_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off", ""):
        return False
    raise MCPError(
        code=mcp_types.INVALID_PARAMS,
        message=f"boolean prompt parameter must be true/false, got {val!r}",
    )


@mcp.prompt(
    name="reverse_engineer_sop",
    title="SOLIDWORKS 逆向重建与 CrossCAD-IR 交付规范",
    description=(
        "SOLIDWORKS .SLDPRT/.SLDASM 原生参数化逆向、重建、可编辑性/final_reload 验收与 "
        "CrossCAD-IR Layer 1 强绑导出完整工作流（默认档/严格档）。"
    ),
)
def _reverse_engineer_sop_prompt(
    source_path: str = "",
    tier: str = "default",
    replay_clean: str | bool = False,
    allow_com_fallback: str | bool = False,
) -> str:
    norm_tier = str(tier or "default").strip().lower()
    if norm_tier not in ("default", "strict"):
        raise MCPError(
            code=mcp_types.INVALID_PARAMS,
            message=f"tier must be 'default' or 'strict', got {tier!r}",
        )
    norm_replay = _parse_prompt_bool(replay_clean)
    norm_com = _parse_prompt_bool(allow_com_fallback)
    target_line = (
        f"- `source_path`: `{source_path.strip()}`\n"
        if source_path and source_path.strip()
        else "- `source_path`: （由本次对话指定目标 `.SLDPRT` / `.SLDASM` 路径）\n"
    )
    header = (
        "### 本次逆向任务已锁定开关（严禁看到结果后修改）\n"
        f"{target_line}"
        f"- `tier`: `{norm_tier}`\n"
        f"- `replay_clean`: `{str(norm_replay).lower()}`\n"
        f"- `allow_com_fallback`: `{str(norm_com).lower()}`\n\n"
    )
    return header + _recipe_section_text("acceptance_sop")


_SUBSKILLS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner", "subskills")
)


def _subskill_index_data() -> dict:
    index_path = os.path.join(_SUBSKILLS_DIR, "index.json")
    if not os.path.isfile(index_path):
        raise ResourceError(f"Subskill index not found at {index_path}")
    with open(index_path, "r", encoding="utf-8") as fh:
        return json.load(fh)


@mcp.resource("recipe://subskill/index", name="subskill_index", mime_type="application/json",
              description="Index of structured part-machining domain subskills (e.g. threaded-holes, "
                          "fillet-chamfer-cnc) aligned with Feature Graph IR. Read before requesting "
                          "recipe://subskill/{name}.")
def _subskill_index_resource() -> str:
    return json.dumps(_subskill_index_data(), ensure_ascii=False, indent=2)


@mcp.resource("recipe://subskill/{name}", name="subskill_recipe", mime_type="text/markdown",
              description="Read a domain subskill recipe.md fresh from disk by id (see "
                          "recipe://subskill/index for valid ids).")
def _subskill_recipe_resource(name: str) -> str:
    data = _subskill_index_data()
    by_id = {item["id"]: item for item in data.get("subskills", []) if isinstance(item, dict) and "id" in item}
    if name not in by_id:
        valid = ", ".join(sorted(by_id))
        raise ResourceError(f"Unknown subskill '{name}'. Valid ids: {valid}. Read recipe://subskill/index.")
    recipe_rel = by_id[name]["recipe_path"]
    recipe_abs = os.path.normpath(os.path.join(_SUBSKILLS_DIR, recipe_rel))
    if not os.path.isfile(recipe_abs):
        raise ResourceError(f"Subskill recipe file missing: {recipe_abs}")
    with open(recipe_abs, "r", encoding="utf-8") as fh:
        return fh.read()


@mcp.resource("schema://feature-graph", name="feature_graph_schema",
              mime_type="application/json",
              description="The CAD-neutral Feature Graph IR schema AND capability registry — the "
                          "node types and params the deterministic compiler accepts. What is not "
                          "in it cannot be built. Read before authoring any ir.graph.")
def _feature_graph_schema() -> str:
    # Same trimmed copy the tool serves at profile='all' — one shape, whichever channel reaches
    # the model. A resource URI takes no arguments, so the resource is always the full registry.
    return _feature_graph_schema_text("all")


_ARTIFACT_DIR_NAME = ".mechdog"
_LEGACY_ARTIFACT_DIR_NAME = ".solidpilot"


def _artifact_dir_for(folder: str) -> str:
    """Return the canonical `.mechdog` analysis artifact directory inside `folder`."""
    return os.path.join(folder, _ARTIFACT_DIR_NAME)


def _find_existing_artifact(cad_path: str) -> str:
    """Return `<dir>/.mechdog/<file>.analysis.json` when present, falling back to legacy
    `<dir>/.solidpilot/<file>.analysis.json` for read compatibility, else the `.mechdog` path."""
    abs_path = os.path.abspath(cad_path)
    folder = os.path.dirname(abs_path)
    fname = os.path.basename(abs_path) + ".analysis.json"
    primary = os.path.join(folder, _ARTIFACT_DIR_NAME, fname)
    if os.path.isfile(primary):
        return primary
    legacy = os.path.join(folder, _LEGACY_ARTIFACT_DIR_NAME, fname)
    if os.path.isfile(legacy):
        return legacy
    return primary


@mcp.resource("schema://analysis-artifact", name="analysis_artifact_schema",
              mime_type="application/json",
              description="The persistent per-file analysis-artifact contract "
                          "(.mechdog/*.analysis.json; legacy .solidpilot/ read fallback): identity/hash, recipe, lifted parameter "
                          "table, ir block + the formal 'verified' definition.")
def _analysis_artifact_schema() -> str:
    return _contract_json("analysis-artifact.schema.json")


# ---------------------------------------------------------------------------
# Tools: validate_ir / attach_ir — adapter-only, deterministic, no SolidWorks writes
# ---------------------------------------------------------------------------
def _ir_validation_errors(graph_obj, doc_registry=None) -> list:
    try:
        from pycompiler.ir_schema import validate as validate_graph
    except ImportError:
        compiler_root = os.path.normpath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "..", "compiler", "solidworks"))
        if compiler_root not in sys.path:
            sys.path.insert(0, compiler_root)
        from pycompiler.ir_schema import validate as validate_graph
    return validate_graph(graph_obj, doc_registry=doc_registry)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_file_sha256_compat(fpath: str, expected: str) -> bool:
    """Verify SHA-256 against raw bytes or LF-normalized bytes (matches CrossCAD-IR evidence on CRLF)."""
    exp = str(expected or "").strip()
    if exp.lower().startswith("sha256:"):
        exp = exp.split(":", 1)[1]
    if not exp:
        return True
    with open(fpath, "rb") as fh:
        raw = fh.read()
    if _sha256_bytes(raw).lower() == exp.lower():
        return True
    if fpath.lower().endswith((".json", ".md", ".txt", ".yml", ".yaml", ".toml")):
        if _sha256_bytes(raw.replace(b"\r\n", b"\n")).lower() == exp.lower():
            return True
    return False


def _collect_doc_key_closure(root_key: str, doc_registry: dict) -> tuple[list[str], str]:
    """DFS topological closure and cycle check over component.source.doc_key references."""
    visited: set[str] = set()
    visiting: set[str] = set()
    order: list[str] = []

    def _visit(key: str) -> str:
        if key in visiting:
            return f"DOC_KEY_CYCLE | cyclic dependency detected at doc_key '{key}'"
        if key in visited:
            return ""
        if key not in doc_registry:
            return f"DOC_KEY_UNRESOLVED | referenced doc_key '{key}' is missing from document registry"
        visiting.add(key)
        g = doc_registry[key]
        for node in (g.get("nodes") or []):
            if isinstance(node, dict) and node.get("type") == "component":
                src = node.get("source")
                if isinstance(src, dict) and isinstance(src.get("doc_key"), str) and src["doc_key"].strip():
                    err = _visit(src["doc_key"].strip())
                    if err:
                        return err
        visiting.remove(key)
        visited.add(key)
        order.append(key)
        return ""

    err = _visit(root_key)
    return order, err


def _unpack_creo_analysis_envelope(artifact: dict, source_path: str = "") -> tuple[dict, dict, dict, str]:
    """Read-only unpacker for single-file `creo-analysis/1` envelopes.

    Validates payload integrity SHA-256 (when present), extracts all `documents[key].ir.graph`
    entries into an independent read-only `doc_registry`, and verifies the `source.doc_key`
    topological closure from `payload.root` without ever modifying the source file.
    """
    payload = artifact.get("payload")
    if not isinstance(payload, dict):
        return {}, {}, {}, "NO_IR_GRAPH | creo-analysis/1 envelope is missing 'payload' object"
    integrity = artifact.get("integrity")
    if isinstance(integrity, dict) and integrity.get("payload_sha256"):
        expected = str(integrity["payload_sha256"]).strip()
        canon_bytes = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        actual = _sha256_bytes(canon_bytes)
        if actual.lower() != expected.lower():
            return {}, {}, {}, (
                f"ENVELOPE_INTEGRITY_FAILED | payload_sha256 mismatch "
                f"(expected={expected}, actual={actual})"
            )
    root_key = payload.get("root")
    documents = payload.get("documents")
    if not isinstance(root_key, str) or not root_key.strip() or not isinstance(documents, dict) or not documents:
        return {}, {}, {}, "NO_IR_GRAPH | creo-analysis/1 payload missing 'root' or non-empty 'documents'"
    root_key = root_key.strip()
    doc_registry: dict[str, dict] = {}
    for dk, doc in documents.items():
        if not isinstance(doc, dict):
            continue
        ir_block = doc.get("ir")
        g = ir_block.get("graph") if isinstance(ir_block, dict) else None
        if isinstance(g, dict) and isinstance(g.get("nodes"), list):
            doc_registry[str(dk)] = g
    if root_key not in doc_registry:
        return {}, {}, {}, f"NO_IR_GRAPH | creo-analysis/1 root document '{root_key}' carries no executable ir.graph"
    closure, closure_err = _collect_doc_key_closure(root_key, doc_registry)
    if closure_err:
        return {}, {}, {}, closure_err
    meta = {
        "envelope": "creo-analysis/1",
        "root": root_key,
        "docs": len(doc_registry),
        "closure": closure,
        "source_path": source_path,
    }
    return doc_registry[root_key], doc_registry, meta, ""


def _unpack_crosscad_package_manifest(manifest: dict, manifest_path: str) -> tuple[dict, dict, dict, str]:
    """Read-only unpacker for `crosscad-package/1` `manifest.json` files.

    Verifies relative path containment (no traversal), checks declared SHA-256 digests
    (raw or LF-normalized), and loads referenced part/assembly IR graphs into `doc_registry`.
    """
    pkg_root = os.path.abspath(os.path.dirname(os.path.abspath(manifest_path)))

    def _safe_join(rel_path: str) -> tuple[str, str]:
        if not isinstance(rel_path, str) or not rel_path.strip():
            return "", "PACKAGE_INVALID | empty relative path in manifest.json"
        if os.path.isabs(rel_path):
            return "", f"PACKAGE_INVALID | absolute path not allowed in manifest.json: {rel_path}"
        full = os.path.abspath(os.path.normpath(os.path.join(pkg_root, rel_path)))
        try:
            common = os.path.commonpath([pkg_root, full])
        except ValueError:
            return "", f"PACKAGE_INVALID | path escapes package root: {rel_path}"
        if os.path.normcase(common) != os.path.normcase(pkg_root):
            return "", f"PACKAGE_INVALID | path traversal rejected: {rel_path}"
        return full, ""

    doc_registry: dict[str, dict] = {}
    for section in ("parts", "assemblies"):
        entries = manifest.get(section)
        if not isinstance(entries, list):
            continue
        for rec in entries:
            if not isinstance(rec, dict):
                continue
            rel = rec.get("path") or rec.get("ir_path")
            if not rel:
                continue
            full, path_err = _safe_join(str(rel))
            if path_err:
                return {}, {}, {}, path_err
            if not os.path.isfile(full):
                return {}, {}, {}, f"PACKAGE_FILE_NOT_FOUND | manifest entry missing: {full}"
            exp_sha = rec.get("sha256") or rec.get("ir_sha256")
            if exp_sha and not _verify_file_sha256_compat(full, str(exp_sha)):
                return {}, {}, {}, f"PACKAGE_INTEGRITY_FAILED | sha256 mismatch for '{rel}'"
            if full.lower().endswith(".json"):
                try:
                    with open(full, "r", encoding="utf-8-sig") as fh:
                        obj = json.load(fh)
                except Exception as ex:
                    return {}, {}, {}, f"PACKAGE_INVALID_JSON | failed to read '{rel}': {ex}"
                if isinstance(obj, dict) and isinstance(obj.get("nodes"), list):
                    resolved_obj = _resolve_relative_component_paths(obj, pkg_root)
                    key = rec.get("id") or rec.get("part_key") or rec.get("asm_key")
                    if key:
                        doc_registry[str(key)] = resolved_obj

    root_rel = manifest.get("root") or manifest.get("entry") or manifest.get("ir_file")
    if not root_rel:
        asms = manifest.get("assemblies") if isinstance(manifest.get("assemblies"), list) else []
        parts = manifest.get("parts") if isinstance(manifest.get("parts"), list) else []
        if len(asms) == 1 and isinstance(asms[0], dict):
            root_rel = asms[0].get("path") or asms[0].get("ir_path")
        elif len(parts) == 1 and isinstance(parts[0], dict):
            root_rel = parts[0].get("path") or parts[0].get("ir_path")
    if not root_rel:
        return {}, {}, {}, "NO_IR_GRAPH | crosscad-package/1 manifest.json specifies no root/ir_file"

    root_full, root_err = _safe_join(str(root_rel))
    if root_err:
        return {}, {}, {}, root_err
    if not os.path.isfile(root_full):
        return {}, {}, {}, f"PACKAGE_FILE_NOT_FOUND | root IR file not found: {root_full}"
    try:
        with open(root_full, "r", encoding="utf-8-sig") as fh:
            root_graph = json.load(fh)
    except Exception as ex:
        return {}, {}, {}, f"PACKAGE_INVALID_JSON | failed to read root IR '{root_rel}': {ex}"
    if not isinstance(root_graph, dict) or not isinstance(root_graph.get("nodes"), list):
        return {}, {}, {}, f"NO_IR_GRAPH | crosscad-package/1 root '{root_rel}' is not a valid Feature Graph"
    root_graph = _resolve_relative_component_paths(root_graph, pkg_root)

    meta = {
        "package": "crosscad-package/1",
        "root": str(root_rel),
        "docs": len(doc_registry),
        "manifest_path": manifest_path,
    }
    return root_graph, doc_registry, meta, ""


def _validate_doc_closure(root_graph: dict, doc_registry: dict | None, meta: dict | None = None) -> list[str]:
    """Validate root graph and (for envelopes/packages) every document in closure."""
    errors: list[str] = []
    if isinstance(doc_registry, dict) and doc_registry:
        root_key = (meta or {}).get("root")
        closure = (meta or {}).get("closure")
        if isinstance(closure, list) and closure:
            for dk in closure:
                sub_g = doc_registry.get(dk)
                if sub_g is None:
                    continue
                prefix = "" if dk == root_key else f"[doc:{dk}] "
                for e in _ir_validation_errors(sub_g, doc_registry=doc_registry):
                    errors.append(prefix + e)
            return errors
        errors.extend(_ir_validation_errors(root_graph, doc_registry=doc_registry))
        for dk, sub_g in doc_registry.items():
            if sub_g is root_graph:
                continue
            for e in _ir_validation_errors(sub_g, doc_registry=doc_registry):
                errors.append(f"[doc:{dk}] {e}")
        return errors
    return _ir_validation_errors(root_graph, doc_registry=doc_registry)


def _resolve_relative_component_paths(graph_obj: dict, base_dir: str, *, pkg_root: str = "", explicit_base: bool = False) -> dict:
    """Resolve relative component source.path (and crosscad-package/1 part_key via manifest.json)
    against base_dir (non-mutating copy)."""
    if not base_dir or not isinstance(graph_obj, dict):
        return graph_obj
    try:
        compiler_dir = os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "compiler", "solidworks")
        )
        if compiler_dir not in sys.path:
            sys.path.insert(0, compiler_dir)
        from pycompiler.compiler import resolve_package_component_paths
        return resolve_package_component_paths(
            graph_obj, base_dir=base_dir, pkg_root=pkg_root, explicit_base=explicit_base
        )
    except Exception:
        return graph_obj


def _load_graph_input(graph: str = "", graph_file: str = "", base_dir: str = "") -> tuple[dict, str]:
    """Load a Feature Graph IR from inline JSON string or UTF-8 file, resolving relative component paths.
    Returns (graph_obj, error_message_or_empty)."""
    has_str = bool(graph and graph.strip())
    has_file = bool(graph_file and graph_file.strip())
    if has_str and has_file:
        return {}, "INVALID_PARAMETER | pass either graph OR graph_file, not both"
    if not has_str and not has_file:
        return {}, "MISSING_PARAMETER | either graph or graph_file is required"
    explicit_base = bool(base_dir and base_dir.strip())
    resolved_base = base_dir.strip() if explicit_base else ""
    detected_pkg_root = ""
    if has_file:
        gpath = os.path.abspath(graph_file.strip())
        if not os.path.isfile(gpath):
            return {}, f"FILE_NOT_FOUND | graph_file not found: {gpath}"
        try:
            with open(gpath, "r", encoding="utf-8-sig") as fh:
                graph_obj = json.load(fh)
        except Exception as ex:
            return {}, f"INVALID_JSON | failed to parse graph_file '{gpath}': {ex}"
        gdir = os.path.dirname(gpath)
        parent_dir = os.path.dirname(gdir)
        # v0.20.1 / Commit 7: Auto-detect crosscad-package/1 root for both assemblies/ and parts/.
        if (
            os.path.basename(gdir).lower() in ("assemblies", "parts")
            and os.path.isfile(os.path.join(parent_dir, "manifest.json"))
        ):
            detected_pkg_root = parent_dir
        if not resolved_base:
            resolved_base = detected_pkg_root or gdir
    else:
        try:
            graph_obj = json.loads(graph)
        except Exception as ex:
            return {}, f"INVALID_JSON | {ex}"
    if not isinstance(graph_obj, dict):
        return {}, "INVALID_GRAPH | graph root must be a JSON object"
    if resolved_base or detected_pkg_root:
        graph_obj = _resolve_relative_component_paths(
            graph_obj, resolved_base or detected_pkg_root,
            pkg_root=detected_pkg_root, explicit_base=explicit_base,
        )
        if not graph_obj.get("_package_dir"):
            graph_obj = dict(graph_obj)
            graph_obj["_package_dir"] = resolved_base or detected_pkg_root
    return graph_obj, ""


@mcp.tool(structured_output=False)
def validate_ir(graph: str = "", graph_file: str = "", base_dir: str = "") -> str:
    """Validate a Feature Graph IR without opening SolidWorks or changing any CAD/file state.
    graph: complete graph as a JSON STRING (mutually exclusive with graph_file).
    graph_file (optional, v0.12.2): path to a UTF-8 JSON file containing the graph (recommended for 20+ node graphs).
    base_dir (optional, v0.12.2): base directory for resolving relative component source.path entries (defaults to graph_file directory).
    Uses the same pycompiler validator as submit_feature_graph/rebuild_from_ir. Returns VALID with node count
    and part/assembly kind, or INVALID with every structural/grammar error. It does NOT prove geometric feasibility.
    For cross-CAD handoff (Creo/CATIA), also run `crosscad-ir validate` and never alter `schema_version` casing."""
    graph_obj, load_err = _load_graph_input(graph, graph_file, base_dir)
    if load_err:
        return f"INVALID | {load_err}"
    doc_registry = None
    meta = None
    if isinstance(graph_obj, dict) and graph_obj.get("schema_version") == "creo-analysis/1":
        graph_obj, doc_registry, meta, env_err = _unpack_creo_analysis_envelope(
            graph_obj, source_path=os.path.abspath(graph_file.strip()) if graph_file and graph_file.strip() else ""
        )
        if env_err:
            return f"INVALID | {env_err}"
    elif isinstance(graph_obj, dict) and graph_obj.get("package_schema") == "crosscad-package/1":
        if not (graph_file and graph_file.strip()):
            return "INVALID | PACKAGE_REQUIRES_FILE | pass crosscad-package/1 manifest.json via graph_file"
        graph_obj, doc_registry, meta, pkg_err = _unpack_crosscad_package_manifest(
            graph_obj, os.path.abspath(graph_file.strip())
        )
        if pkg_err:
            return f"INVALID | {pkg_err}"
    try:
        errors = _validate_doc_closure(graph_obj, doc_registry, meta)
    except Exception as ex:
        _fail(f"FAILED | COMPILER_UNAVAILABLE | {type(ex).__name__}: {ex}")
    if errors:
        return "INVALID | error_count=%d\n%s" % (
            len(errors), "\n".join("- " + e for e in errors))
    nodes = graph_obj.get("nodes") or []
    is_assembly = any(
        isinstance(n, dict) and n.get("type") in ("component", "component_pattern", "mate", "belt_chain")
        for n in nodes
    )
    extra = ""
    if meta:
        if "envelope" in meta:
            extra = f" | envelope={meta['envelope']} | root={meta['root']} | docs={meta['docs']}"
        elif "package" in meta:
            extra = f" | package={meta['package']} | root={meta['root']} | docs={meta['docs']}"
    out = (f"VALID | schema_version={graph_obj.get('schema_version')} | nodes={len(nodes)} | "
           f"kind={'assembly' if is_assembly else 'part'} | structural_only=true{extra}")
    try:
        compiler_parent = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "compiler", "solidworks"))
        if compiler_parent not in sys.path:
            sys.path.insert(0, compiler_parent)
        from pycompiler.ir_schema import check_sketch_geometry_warnings as _check_geom_warn
        gwarns = _check_geom_warn(graph_obj)
        if gwarns:
            out += f" | geometry_warnings={len(gwarns)}\n" + "\n".join(
                f"- [{w['code']}] {w['node_id']}: {w['message']}" for w in gwarns
            )
    except Exception:  # noqa: BLE001
        pass
    return out


@mcp.tool(structured_output=False)
def attach_ir(artifact_path: str, graph: str = "", graph_file: str = "", base_dir: str = "") -> str:
    """Validate and atomically attach a graph to an analysis artifact, with NO CAD execution.
    artifact_path: an existing *.analysis.json produced by save_analysis. The source CAD path and
        sha256 in identity must still match the current file; stale/missing identity is rejected.
    graph: complete graph JSON STRING (mutually exclusive with graph_file).
    graph_file (optional, v0.12.2): path to a UTF-8 JSON file containing the graph.
    base_dir (optional, v0.12.2): base directory for resolving relative component source.path entries.
    Invalid graphs are never written. Part/assembly kind must match document_type. The existing artifact is
    preserved as <artifact>.bak; the new ir block is ALWAYS verification.status='unverified' until rebuild_from_ir + compare_* actually run.
    Returns artifact path, node count and source hash. Does NOT modify the source CAD file."""
    path = os.path.abspath(artifact_path)
    if not os.path.isfile(path):
        _fail(f"FAILED | ARTIFACT_NOT_FOUND | {path}")
    graph_obj, load_err = _load_graph_input(graph, graph_file, base_dir)
    if load_err:
        _fail(f"FAILED | {load_err}")
    if isinstance(graph_obj, dict) and "nodes" not in graph_obj and isinstance(graph_obj.get("ir"), dict):
        _fail(
            "FAILED | VALIDATION_FAILED | received a top-level save_analysis artifact instead of a Feature Graph IR; "
            "pass artifact['ir']['graph'] to submit_feature_graph or call rebuild_from_ir(artifact_path=...)."
        )
    doc_registry = None
    if isinstance(graph_obj, dict) and graph_obj.get("schema_version") == "creo-analysis/1":
        graph_obj, doc_registry, _meta, env_err = _unpack_creo_analysis_envelope(
            graph_obj, source_path=os.path.abspath(graph_file.strip()) if graph_file and graph_file.strip() else ""
        )
        if env_err:
            _fail(f"FAILED | {env_err}")
    elif isinstance(graph_obj, dict) and graph_obj.get("package_schema") == "crosscad-package/1":
        if not (graph_file and graph_file.strip()):
            _fail("FAILED | PACKAGE_REQUIRES_FILE | pass crosscad-package/1 manifest.json via graph_file")
        graph_obj, doc_registry, _meta, pkg_err = _unpack_crosscad_package_manifest(
            graph_obj, os.path.abspath(graph_file.strip())
        )
        if pkg_err:
            _fail(f"FAILED | {pkg_err}")
    try:
        errors = _ir_validation_errors(graph_obj)
    except Exception as ex:
        _fail(f"FAILED | COMPILER_UNAVAILABLE | {type(ex).__name__}: {ex}")
    if errors:
        _fail("FAILED | VALIDATION_FAILED | " + "; ".join(errors))

    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            artifact = json.load(fh)
    except (OSError, ValueError) as ex:
        _fail(f"FAILED | ARTIFACT_UNREADABLE | {ex}")
    identity = artifact.get("identity") or {}
    source = identity.get("source_path")
    recorded = identity.get("source_hash")
    if not source or not recorded or not os.path.isfile(source):
        _fail("FAILED | SOURCE_UNAVAILABLE | identity.source_path/source_hash must reference an existing CAD file")
    digest = hashlib.sha256()
    with open(source, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    current = "sha256:" + digest.hexdigest()
    if current != recorded:
        _fail(f"FAILED | SOURCE_STALE | recorded={recorded} current={current} | re-run save_analysis")

    nodes = graph_obj.get("nodes") or []
    is_assembly = any(isinstance(n, dict) and n.get("type") in ("component", "mate") for n in nodes)
    document_type = artifact.get("document_type")
    if (document_type == "assembly") != is_assembly:
        _fail(f"FAILED | DOCUMENT_TYPE_MISMATCH | artifact={document_type} graph={'assembly' if is_assembly else 'part'}")

    artifact["ir"] = {
        "ir_schema_version": graph_obj.get("schema_version"),
        "graph": graph_obj,
        "generator": {"kind": "ai", "recipe_version": thin_ir_mapper.RECIPE_VERSION},
        "verification": {
            "status": "unverified",
            "method": "rebuild_from_ir + compare_parts/compare_assemblies",
        },
    }
    backup = path + ".bak"
    try:
        with open(path, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
        atomic_write_text(path, json.dumps(artifact, ensure_ascii=False, indent=2))
    except OSError as ex:
        _fail(f"FAILED | ARTIFACT_WRITE_FAILED | {ex} | original preserved at {backup}")
    return (f"COMPLETED | artifact={path} | nodes={len(nodes)} | verification=unverified | "
            f"source_hash={recorded[:19]} | backup={backup}")


# ---------------------------------------------------------------------------
# Tool: save_analysis  (Phase A analysis pipeline — ADAPTER-ONLY, no C#; ADR-040)
# ---------------------------------------------------------------------------
ANALYSIS_SCHEMA_VERSION = "0.1.0-draft"  # cad-planner/contracts/analysis-artifact.schema.json


def _call_raw(tool_name: str, params: dict) -> dict:
    """Like _call() but returns the RAW ExecutionResponse dict (no string mapping, no raise).

    Used by adapter-side orchestration (save_analysis) that needs the structured payloads the
    analyze tools carry in `result_geometry`. Same one-shot resync-retry on INVALID_STATE_VERSION."""
    global _state_version
    response = call_tool(tool_name, _next_operation_id(), _state_version, params)
    if _is_state_mismatch(response):
        _state_version = get_state()
        response = call_tool(tool_name, _next_operation_id(), _state_version, params)
    _update_state_version(response)
    return response


def _analysis_items(response: dict) -> list:
    """Return the `cadState.features` list an analyze_model call carries its payload in.

    Payload shapes (C#-owned): 'features' mode = ONE item holding the whole recipe as a JSON
    string; 'mass_properties'/'geometry' modes = 'key=value' strings. Raises RuntimeError on a
    FAILED response (mirrors map_response's error discipline)."""
    if response.get("status") != "COMPLETED":
        err = response.get("error") or {}
        raise RuntimeError(f"{err.get('code')}: {err.get('message')}")
    return (response.get("cadState") or {}).get("features") or []


def _kv_dict(items: list) -> dict:
    """Parse ['volume=4,22503E-06', 'faces=12', ...] into a dict with real numbers.

    Numeric values may use a COMMA decimal separator (localized SolidWorks formatting);
    normalize to float, and to int for plain integer counts."""
    out = {}
    for item in items:
        if not isinstance(item, str) or "=" not in item:
            continue
        key, _, raw = item.partition("=")
        raw = raw.strip()
        try:
            num = float(raw.replace(",", "."))
            is_plain_int = raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit())
            out[key.strip()] = int(num) if is_plain_int else num
        except ValueError:
            out[key.strip()] = raw
    return out


def _read_thin_ir_sketch(name: str) -> dict:
    """Read one exact source sketch through the existing execution API for automatic IR."""
    items = _analysis_items(_call_raw(
        "analyze_model", {"analysis_type": "sketch", "name": name, "precision": 12}))
    if len(items) != 1:
        raise RuntimeError(f"analyze_model(sketch) returned {len(items)} payloads for {name!r}")
    payload = json.loads(items[0])
    if not isinstance(payload, dict):
        raise RuntimeError(f"analyze_model(sketch) returned a non-object payload for {name!r}")
    return payload


def _collect_parameters(node, out: list, feature_name: str = "") -> None:
    """Walk the features recipe and lift dimension entries into the flat named-parameter table.

    A dimension entry is a dict whose 'name' is a FULL dimension name (contains '@', e.g.
    'D1@Boss-Extrude1@Part1.Part' — the modify_dimension target) with a numeric value under
    'value_si' or 'value'. Tolerant by design: the exact recipe keys are C#-owned; anything that
    doesn't match the shape is simply not lifted."""
    if isinstance(node, dict):
        owner = node.get("name") if node.get("type") else None
        if node.get("type") == "Scale" and isinstance(node.get("scale"), dict):
            sc = node["scale"]
            fname = node.get("name") or feature_name or "Scale"
            about = str(sc.get("type") or "centroid")
            is_uniform = sc.get("uniform") is not False

            def _is_pos_ratio(v) -> bool:
                return (
                    isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and math.isfinite(float(v))
                    and float(v) > 0.0
                )

            if is_uniform:
                fac = sc.get("factor")
                if _is_pos_ratio(fac):
                    out.append({
                        "name": f"Scale@{fname}",
                        "value_si": float(fac),
                        "feature": fname,
                        "kind": "scale",
                        "uniform": True,
                        "about": about,
                    })
            else:
                for key, lbl in (("scale_x", "ScaleX"), ("scale_y", "ScaleY"), ("scale_z", "ScaleZ")):
                    val = sc.get(key)
                    if _is_pos_ratio(val):
                        out.append({
                            "name": f"{lbl}@{fname}",
                            "value_si": float(val),
                            "feature": fname,
                            "kind": "scale",
                            "uniform": False,
                            "about": about,
                        })
        value = node.get("value_si", node.get("value"))
        name = node.get("name")
        if isinstance(name, str) and "@" in name and isinstance(value, (int, float)):
            out.append({"name": name, "value_si": value, "feature": feature_name})
            return
        for child in node.values():
            _collect_parameters(child, out, owner or feature_name)
    elif isinstance(node, list):
        for child in node:
            _collect_parameters(child, out, feature_name)


@mcp.tool(structured_output=False)
def delete_sketch_entity(
    entity_index: int = -1,
    clear_all: bool = False,
) -> str:
    """Delete a single sketch segment by 0-based index (or clear all segments) in the ACTIVE sketch
    without deleting the sketch feature itself.
    entity_index: 0-based index in the active sketch's segment list (ignored if clear_all=True).
    clear_all: True deletes every segment in the active sketch."""
    params: dict = {}
    if clear_all:
        params["clear_all"] = True
    else:
        if entity_index < 0:
            _fail("FAILED | INVALID_PARAMETER | entity_index must be >= 0 when clear_all=False")
        params["entity_index"] = entity_index
    return _call("delete_sketch_entity", params)


@mcp.tool(structured_output=False)
def save_analysis(file_path: str, auto_exit_sketch: bool = True, recursive: bool = False) -> str:
    """Analyze a part FILE and persist its analysis ARTIFACT — the entry tool of the analysis
    pipeline. Opens the part (activates it if already open), runs the standard reads (features
    recipe + mass_properties + geometry), computes the file's sha256, and writes
    `<folder>/.mechdog/<filename>.analysis.json` (with read-only fallback to legacy `.solidpilot/`) per
    cad-planner/contracts/analysis-artifact.schema.json.

    The artifact is a CACHE of the file's state at analysis time: consumers must compare
    identity.source_hash against the current file and re-analyze on a mismatch. For parts with
    normalized thin features or ordinary single-direction revolves, a deterministic fail-closed
    mapper reads the exact consumed sketches and emits a complete UNVERIFIED ir.graph only when
    every geometric feature is covered; ordinary blind/through-all/mid-plane extrudes may serve
    as prerequisites. Unsupported features/references/directions produce graph=null plus
    verification.detail, never a partial graph. Other parts keep ir=null for the AI/IR pass
    (`recipe://usage/index`). For full reverse-engineering acceptance tasks, read
    `recipe://usage/acceptance_sop` (or `get_recipe(section="acceptance_sop")`; in `search` mode
    via `mechdog_call_tool(tool_name="get_recipe", arguments_json='{"section":"acceptance_sop"}')`) first.
    The part is left OPEN and ACTIVE for follow-up work.

    file_path: absolute path of the .SLDPRT part OR .SLDASM assembly to analyze (drawing
        artifacts arrive with later pipeline steps). An assembly artifact's recipe holds the
        component tree (tree order, full transforms) + mates (creation order, enum types,
        entity anchors) + assembly mass properties.
    Returns a token-frugal summary (artifact path + counts) — the artifact JSON stays on disk;
    read it from there when the full content is needed."""
    src = os.path.abspath(file_path)
    if not os.path.isfile(src):
        _fail(f"FAILED | FILE_NOT_FOUND | {src}")
    is_assembly = src.lower().endswith(".sldasm")
    if not src.lower().endswith(".sldprt") and not is_assembly:
        _fail("FAILED | UNSUPPORTED_TYPE | save_analysis analyzes .SLDPRT parts and .SLDASM "
              "assemblies (drawing artifacts come with later pipeline steps)")
    with open(src, "rb") as fh:
        sha = hashlib.sha256(fh.read()).hexdigest()

    # Open (or activate, if it is already open under its title).
    opened = _call_raw("open_document", {"file_path": src})
    if opened.get("status") == "FAILED":
        activated = _call_raw("activate_document", {"title": os.path.basename(src)})
        if activated.get("status") == "FAILED":
            err = opened.get("error") or {}
            _fail(f"FAILED | OPEN_FAILED | {err.get('code')}: {err.get('message')}")

    if is_assembly:
        return _save_assembly_analysis(src, sha, recursive=recursive)

    import time
    notes = []
    stage = "verify_state"
    t_stage = time.monotonic()
    try:
        verify_resp = _call_raw("verify_state", {})
        if auto_exit_sketch and ((verify_resp.get("cadState") or {}).get("activeSketch")):
            active_sk = (verify_resp.get("cadState") or {}).get("activeSketch")
            stage = f"exit_sketch({active_sk})"
            t_stage = time.monotonic()
            _call_raw("exit_sketch", {})
            notes.append(f"auto_exited_sketch={active_sk}")
            verify_resp = _call_raw("verify_state", {})

        # v0.5.9 + v0.8.1 + v0.24.0: Adaptive feature pagination — start at limit=128
        # (cuts 1,000+ feature A-class model analysis from ~26 min to ~2 min while C#'s 55s soft
        # budget protects every page) and automatically halve (128 -> 64 -> 32 -> 16 -> 8 -> 4)
        # if a heavy ICE/pattern page hits a timeout.
        page_limit = 128
        page_offset = 0
        merged_features: list = []
        merged_equations: list = []
        features_resp = None
        got_any_payload = False
        features_raw_fallback = None
        any_rollback_skipped = False
        halved_steps: list[str] = []
        while True:
            stage = f"analyze_model(features, offset={page_offset}, limit={page_limit})"
            t_stage = time.monotonic()
            try:
                page_resp = _call_raw("analyze_model", {
                    "analysis_type": "features",
                    "name": "",
                    "precision": 12,
                    "offset": page_offset,
                    "limit": page_limit,
                })
            except Exception as page_ex:
                if page_limit > 4 and "timeout" in str(page_ex).lower():
                    page_limit = max(4, page_limit // 2)
                    notes.append(f"features_page_adaptive_halved_to={page_limit}@offset={page_offset}")
                    continue
                raise
            features_resp = page_resp
            page_items = _analysis_items(page_resp)
            if not page_items:
                break
            got_any_payload = True
            try:
                page_obj = json.loads(page_items[0])
            except (ValueError, TypeError):
                features_raw_fallback = page_items
                break
            if not isinstance(page_obj, dict):
                features_raw_fallback = page_items
                break
            chunk = page_obj.get("features") or []
            page_rb_skipped = bool(page_obj.get("rollback_skipped") or page_obj.get("budget_exceeded"))
            if not page_rb_skipped:
                for _cf in chunk:
                    if not isinstance(_cf, dict):
                        continue
                    _m_err = (_cf.get("mirror") or {}).get("plane_access_error") if isinstance(_cf.get("mirror"), dict) else None
                    if isinstance(_m_err, dict) and _m_err.get("code") == "rollback_budget_skipped":
                        page_rb_skipped = True
                        break
                    _e_blk = _cf.get("extrude") if isinstance(_cf.get("extrude"), dict) else None
                    _r_err = _e_blk.get("region_anchor_error") if _e_blk else None
                    if isinstance(_r_err, dict) and "rollback-budget" in str(_r_err.get("reason") or ""):
                        page_rb_skipped = True
                        break
            if page_rb_skipped:
                if page_limit > 4:
                    page_limit = max(4, page_limit // 2)
                    halved_steps.append(f"{page_limit}@{page_offset}")
                    continue
                any_rollback_skipped = True
            merged_features.extend(chunk)
            if page_offset == 0 and isinstance(page_obj.get("equations"), list):
                merged_equations = page_obj.get("equations") or []
            has_more = bool(page_obj.get("has_more"))
            if not has_more or not chunk:
                break
            page_offset += len(chunk)

        if halved_steps and not any_rollback_skipped:
            notes.append(
                f"features_page_auto_tuned=resolved_after_retry(steps={len(halved_steps)}, final_page_limit={page_limit})"
            )
        elif halved_steps and any_rollback_skipped:
            notes.append(
                f"features_page_auto_tuned=partial_after_retry(steps={len(halved_steps)}, final_page_limit={page_limit})"
            )

        if not got_any_payload:
            _fail("FAILED | NO_PAYLOAD | analyze_model(features) returned an empty payload")
        if features_raw_fallback is not None and not merged_features:
            features = {"raw": features_raw_fallback}
            notes.append("features payload was not parseable JSON — stored raw (reader refinement pending)")
        else:
            features = {
                "feature_count": len(merged_features),
                "features": merged_features,
                "equations": merged_equations,
            }
            if any_rollback_skipped:
                features["rollback_skipped"] = True
                _missing_anchors = thin_ir_mapper._collect_missing_anchor_features(merged_features)
                if _missing_anchors:
                    features["missing_anchor_features"] = _missing_anchors
                notes.append("features_rollback_skipped=true (some AccessSelections fields degraded at minimum page_limit=4)")
            if features_raw_fallback is not None:
                features["partial"] = True
                features["failed_offsets"] = [page_offset]
                features["raw_failed_page"] = features_raw_fallback
                notes.append(f"features_page_parse_error_at_offset={page_offset} (preserved {len(merged_features)} earlier features)")
            if page_offset > 0:
                notes.append(f"features_paged=true(total={len(merged_features)}, page_limit={page_limit})")

        stage = "analyze_model(geometry)"
        t_stage = time.monotonic()
        geometry_resp = _call_raw("analyze_model", {"analysis_type": "geometry", "name": ""})
        geometry = _kv_dict(_analysis_items(geometry_resp))
        stage = "analyze_model(mass_properties)"
        t_stage = time.monotonic()
        mass_resp = _call_raw("analyze_model", {"analysis_type": "mass_properties", "name": ""})
        # v0.9.16 (P5): Pure-sketch / surface-only parts (0 solid bodies) fail GetMassProperties2;
        # emit a valid artifact with mass_properties=null and NO_SOLID_BODY note instead of aborting.
        if mass_resp.get("status") == "COMPLETED":
            mass_kv = _kv_dict(_analysis_items(mass_resp))
        else:
            mass_kv = {}
            err_msg = (mass_resp.get("error") or {}).get("message") or "mass_properties unavailable"
            notes.append(f"NO_SOLID_BODY: {err_msg}")
    except ToolError:
        raise
    except Exception as ex:
        elapsed_s = time.monotonic() - t_stage
        _fail(f"FAILED | ANALYZE_FAILED | stage={stage} elapsed={elapsed_s:.1f}s | {ex}")

    bbox_keys = ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z", "dx", "dy", "dz")
    bbox_dict = None
    if all(isinstance(geometry.get(f"bbox_{k}"), (int, float)) for k in bbox_keys):
        bbox_dict = {k: geometry[f"bbox_{k}"] for k in bbox_keys}
        geometry["bounding_box"] = bbox_dict
    if isinstance(geometry, dict) and geometry.get("face_type_census_skipped"):
        geometry["face_type_census_pending"] = True
        notes.append("face_type_census_pending=true (use paged analyze_model(faces) to aggregate)")

    mass = {
        "volume_m3": mass_kv.get("volume"),
        "surface_area_m2": mass_kv.get("surface_area"),
        "cg": {"x": mass_kv.get("cx"), "y": mass_kv.get("cy"), "z": mass_kv.get("cz")},
    }
    if not mass_kv and geometry.get("output_kind") == "open_sheet":
        mass["output_kind"] = "open_sheet"
        mass["volume_m3"] = 0.0
        mass["surface_area_m2"] = geometry.get("surface_area")
        acg = geometry.get("area_centroid")
        if isinstance(acg, list) and len(acg) == 3:
            mass["area_centroid_m"] = [float(c) for c in acg]
            mass["cg"] = {"x": float(acg[0]), "y": float(acg[1]), "z": float(acg[2])}
        osm: dict = {"solid_count": 0}
        for ok_key in ("boundary_loops", "connected_components", "free_edge_count", "normal_dir", "normal_stations"):
            if ok_key in geometry:
                osm[ok_key] = geometry[ok_key]
        geometry["open_sheet_metrics"] = osm
    if mass_kv.get("mass") is not None:
        mass["mass_kg"] = mass_kv.get("mass")
    if mass_kv.get("density") is not None:
        mass["density_kg_m3"] = mass_kv.get("density")
    if mass_kv.get("mass_prop_accuracy_level") is not None:
        mass["mass_prop_accuracy_level"] = int(mass_kv["mass_prop_accuracy_level"])
    if all(mass_kv.get(k) is not None for k in ("Ixx", "Iyy", "Izz")):
        mass["inertia_com_kg_m2"] = {
            k: mass_kv.get(k) for k in ("Ixx", "Iyy", "Izz", "Ixy", "Ixz", "Iyz")
            if mass_kv.get(k) is not None
        }

    parameters: list = []
    _collect_parameters(features, parameters)
    auto_ir = thin_ir_mapper.build_auto_ir(
        features,
        _read_thin_ir_sketch,
        _ir_validation_errors,
        body_count=geometry.get("bodies") if isinstance(geometry, dict) else None,
    )
    if auto_ir is not None:
        verification = auto_ir.get("verification") or {}
        if verification.get("status") == "unverified":
            notes.append("automatic multi-feature IR generated deterministically; rebuild/compare still required")
        else:
            detail = verification.get("detail") or {}
            notes.append("automatic multi-feature IR failed closed: %s — %s" % (
                detail.get("reason"), "; ".join(detail.get("missing") or [])))
    else:
        notes.append("AUTO_IR_NOT_ELIGIBLE: no mappable parametric feature block (imported/non-parametric parts keep ir=null)")

    # V1 relationships: drawing files next to the part whose stem is the part's stem, optionally
    # followed by a suffix word (e.g. 'part-1 drawing.SLDDRW' for 'part-1.SLDPRT').
    folder = os.path.dirname(src)
    stem = os.path.splitext(os.path.basename(src))[0].lower()
    drawings = sorted(
        os.path.join(folder, f) for f in os.listdir(folder)
        if f.lower().endswith(".slddrw")
        and (os.path.splitext(f)[0].lower() == stem
             or os.path.splitext(f)[0].lower().startswith(stem + " "))
    )

    # v0.35.5 (P4): Prefer authoritative GetMaterialPropertyName2 from mass_properties, falling back to MaterialFolder.
    def _clean_material_name(raw_val: object) -> str | None:
        raw_m = str(raw_val or "").strip()
        if not raw_m:
            return None
        low_m = raw_m.lower()
        if any(tok in low_m for tok in ("<not specified>", "<未指定>", "not specified", "未指定")):
            return None
        return raw_m

    mat_name = _clean_material_name(mass_kv.get("material_name"))
    mat_source = "GetMaterialPropertyName2+mass_properties" if mat_name is not None else "mass_properties_density"
    if mat_name is None and isinstance(features, dict) and isinstance(features.get("features"), list):
        for fitem in features["features"]:
            if isinstance(fitem, dict) and fitem.get("type") == "MaterialFolder":
                cand = _clean_material_name(fitem.get("name"))
                if cand is not None:
                    mat_name = cand
                    mat_source = "MaterialFolder+mass_properties"
                break
    mat_db = str(mass_kv.get("material_database") or "").strip() or None
    recipe_material = None
    if mat_name is not None or mass.get("density_kg_m3") is not None:
        recipe_material = {
            "name": mat_name,
            "assigned": bool(mat_name),
            "density_kg_m3": mass.get("density_kg_m3"),
            "source": mat_source,
        }
        if mat_db:
            recipe_material["database"] = mat_db

    features_extracted = isinstance(features, dict) and isinstance(features.get("features"), list)
    recipe_obj = {
        "features": features,
        "mass_properties": mass,
        "geometry": geometry,
        "bbox": bbox_dict,
        "material": recipe_material,
        "equations": merged_equations,
    }
    vs_state = (verify_resp.get("cadState") or {}) if isinstance(verify_resp, dict) else {}

    def _op_meta(resp: dict) -> dict:
        if not isinstance(resp, dict):
            return {"operation_id": None, "state_version": None, "server_instance": None}
        return {
            "operation_id": resp.get("operationId"),
            "state_version": resp.get("stateVersion"),
            "server_instance": resp.get("server_instance"),
        }

    snap_digest = hashlib.sha256(
        json.dumps(recipe_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    evidence_obj = {
        "schema_version": "1.0.0-mechdog",
        "analyzer_version": MECHDOG_VERSION,
        "server_instance": (
            (verify_resp or {}).get("server_instance")
            or (geometry_resp or {}).get("server_instance")
            or (features_resp or {}).get("server_instance")
        ),
        "solidworks_version": vs_state.get("solidworks_version"),
        "document": {
            "title": vs_state.get("activeDocument"),
            "path": vs_state.get("activeDocumentPath"),
            "configuration": vs_state.get("activeConfiguration"),
            "is_dirty": vs_state.get("is_dirty"),
            "update_stamp": vs_state.get("update_stamp"),
        },
        "source": {
            "path": src,
            "sha256": sha,
            "bytes": os.path.getsize(src),
            "mtime_utc": datetime.fromtimestamp(os.path.getmtime(src), timezone.utc).isoformat(),
        },
        "operations": {
            "verify_state": _op_meta(verify_resp),
            "features": _op_meta(features_resp),
            "mass_properties": _op_meta(mass_resp),
            "geometry": _op_meta(geometry_resp),
        },
        "field_status": {
            "features": "EXTRACTED" if features_extracted else "FAILED",
            "mass_properties": "EXTRACTED" if mass.get("volume_m3") is not None and mass.get("surface_area_m2") is not None else "UNKNOWN",
            "geometry": "EXTRACTED" if geometry.get("bodies") is not None else "UNKNOWN",
            "bounding_box": "EXTRACTED" if bbox_dict is not None else "NOT_EXTRACTED",
            "material": "EXTRACTED" if recipe_material is not None else "NOT_EXTRACTED",
            "equations": "EXTRACTED" if features_extracted else "NOT_EXTRACTED",
        },
        "snapshot_sha256": snap_digest,
    }

    artifact = {
        "identity": {
            "source_path": src,
            "source_filename": os.path.basename(src),
            "source_hash": "sha256:" + sha,
            "source_mtime": datetime.fromtimestamp(os.path.getmtime(src), timezone.utc).isoformat(),
            "schema_version": ANALYSIS_SCHEMA_VERSION,
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "generator": {"kind": "deterministic"},
        },
        "document_type": "part",
        "recipe": recipe_obj,
        "evidence": evidence_obj,
        "parameters": parameters,
        "ir": auto_ir,
        "relationships": {"drawings": drawings, "category": None, "cluster_signals": {}},
        "notes": notes + ([] if bbox_dict is not None else ["bbox extraction unavailable"]),
    }

    out_dir = _artifact_dir_for(folder)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, os.path.basename(src) + ".analysis.json")
    try:
        if os.path.isfile(out_path):
            try:
                import shutil
                shutil.copy2(out_path, out_path + ".bak_prev")
            except OSError:
                pass
        atomic_write_text(out_path, json.dumps(artifact, ensure_ascii=False, indent=2))
    except OSError as ex:
        _fail(f"FAILED | ARTIFACT_WRITE_FAILED | {ex}")

    geo = geometry if isinstance(geometry, dict) else {}
    feature_count = len(features.get("features", [])) if isinstance(features, dict) else "?"
    ir_summary = ""
    if auto_ir is not None:
        ir_graph = auto_ir.get("graph") or {}
        ir_ver = auto_ir.get("verification") or {}
        ir_summary = (" | ir=%s | ir_nodes=%d" % (
            ir_ver.get("status"), len(ir_graph.get("nodes") or [])))
        ign = ir_graph.get("ignored_sketches")
        if isinstance(ign, list) and ign:
            ir_summary += f" | ignored_sketches={json.dumps(ign, ensure_ascii=False)}"
        ir_det = ir_ver.get("detail") or {}
        if ir_ver.get("status") == "failed" and isinstance(ir_det, dict):
            imp_list = ir_det.get("imported_features") or []
            if imp_list:
                ir_summary += f" | imported_bodies={len(imp_list)}"
                notes.append(f"imported_bodies={[x.get('name') for x in imp_list if isinstance(x, dict)]}")
            skel = ir_det.get("partial_skeleton") or {}
            if isinstance(skel, dict) and skel.get("geometric_features_total"):
                ir_summary += f" | partial_skeleton={skel.get('mapped_count', 0)}/{skel.get('geometric_features_total', 0)}"
            miss_anc = ir_det.get("missing_anchor_features") or []
            if miss_anc:
                ir_summary += f" | missing_anchors={len(miss_anc)}"
    partial_summary = " | PARTIAL_FEATURES=true" if (isinstance(features, dict) and features.get("partial")) else ""
    return (f"COMPLETED | artifact={out_path} | features={feature_count} | "
            f"parameters={len(parameters)} | geometry={{bodies:{geo.get('bodies')},"
            f"faces:{geo.get('faces')},edges:{geo.get('edges')},vertices:{geo.get('vertices')}}} | "
            f"drawings_linked={len(drawings)} | hash=sha256:{sha[:12]}" + partial_summary + ir_summary)


def _inv_row_major_transform(tf: list, pt: list[float], is_dir: bool = False) -> list[float]:
    """Transform an assembly-space point or direction into component-local coordinates."""
    if not (isinstance(tf, list) and len(tf) >= 12):
        return [float(pt[0]), float(pt[1]), float(pt[2])]
    sc = float(tf[12]) if len(tf) >= 13 and abs(float(tf[12])) > 1e-12 else 1.0
    if is_dir:
        vx, vy, vz = float(pt[0]), float(pt[1]), float(pt[2])
    else:
        vx = (float(pt[0]) - float(tf[9])) / sc
        vy = (float(pt[1]) - float(tf[10])) / sc
        vz = (float(pt[2]) - float(tf[11])) / sc
    # R^T * v for row-major R = [tf[0..2]; tf[3..5]; tf[6..8]]
    lx = float(tf[0]) * vx + float(tf[3]) * vy + float(tf[6]) * vz
    ly = float(tf[1]) * vx + float(tf[4]) * vy + float(tf[7]) * vz
    lz = float(tf[2]) * vx + float(tf[5]) * vy + float(tf[8]) * vz
    if is_dir:
        mag = math.sqrt(lx * lx + ly * ly + lz * lz)
        if mag > 1e-12:
            lx, ly, lz = lx / mag, ly / mag, lz / mag
    return [round(lx, 9), round(ly, 9), round(lz, 9)]


def _build_assembly_ir_from_recipe(
    components: dict,
    mates: dict,
    part_files: list[dict],
) -> dict | None:
    """Build an unverified Layer-0 assembly IR graph directly from save_analysis recipe data (P6)."""
    comp_list = (components or {}).get("components") if isinstance(components, dict) else None
    if not isinstance(comp_list, list) or not comp_list:
        return None
    try:
        import crosscad_package as _ccp  # noqa: PLC0415
    except ImportError:
        from adapters.claude import crosscad_package as _ccp  # noqa: PLC0415
    nodes: list[dict] = []
    comp_id_by_name: dict[str, str] = {}
    comp_tf_by_name: dict[str, list] = {}
    hash_by_path: dict[str, str] = {}
    for pf in part_files or []:
        if isinstance(pf, dict) and pf.get("path") and pf.get("hash"):
            hash_by_path[os.path.normcase(os.path.abspath(pf["path"]))] = str(pf["hash"])

    for idx, comp in enumerate(comp_list, start=1):
        if not isinstance(comp, dict) or not comp.get("name"):
            continue
        cname = str(comp["name"])
        cid = f"c{idx}"
        cpath = str(comp.get("path") or "")
        stem = os.path.splitext(os.path.basename(cpath))[0] if cpath else cname.rsplit("-", 1)[0]
        pkey = _ccp.sanitize_part_key(stem, fallback=f"part_{idx}")
        src_obj: dict = {"part_key": pkey}
        if cpath:
            src_obj["path"] = f"parts/{pkey}.ir.json"
            hval = hash_by_path.get(os.path.normcase(os.path.abspath(cpath)))
            if hval:
                src_obj["hash"] = hval
        cnode: dict = {
            "id": cid,
            "type": "component",
            "source": src_obj,
            "fixed": bool(comp.get("fixed", False)),
        }
        tf = comp.get("transform")
        if isinstance(tf, list) and len(tf) >= 12:
            tf13 = [float(v) for v in tf[:12]] + [float(tf[12]) if len(tf) >= 13 else 1.0]
            cnode["transform"] = tf13
            comp_tf_by_name[cname] = tf13
        comp_id_by_name[cname] = cid
        nodes.append(cnode)

    if not nodes:
        return None

    omitted_mates: list[dict] = []
    belt_pairs: list[tuple[str, list[dict]]] = []
    mate_list = (mates or {}).get("mates") if isinstance(mates, dict) else None

    def _build_side_from_ent(ent: dict) -> tuple[bool, dict | None]:
        rc_name = ent.get("component")
        prms = ent.get("params")
        raw_ap = ent.get("axis_point")
        has_raw_ap = (
            isinstance(raw_ap, list)
            and len(raw_ap) >= 3
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in raw_ap[:3])
        )
        if rc_name is None:
            ekind0 = str(ent.get("kind") or "datum_plane").lower()
            anc: dict = {"kind": ekind0}
            if isinstance(prms, list) and len(prms) >= 3:
                anc["near"] = [float(prms[0]), float(prms[1]), float(prms[2])]
            has_unit_dir = False
            if isinstance(prms, list) and len(prms) >= 6:
                dvec = [float(prms[3]), float(prms[4]), float(prms[5])]
                dlen = math.sqrt(sum(c * c for c in dvec))
                if dlen > 1e-12:
                    anc["dir"] = [round(c / dlen, 9) for c in dvec]
                    has_unit_dir = True
            if has_raw_ap and ekind0 in ("cylinder", "cone"):
                anc["axis_point"] = [round(float(raw_ap[0]), 9), round(float(raw_ap[1]), 9), round(float(raw_ap[2]), 9)]
            if ent.get("is_datum_plane") is True:
                anc["kind"] = "datum_plane"
                if has_unit_dir:
                    anc["origin_anchor_verified"] = True
            return True, {"component": None, "anchor": anc}
        rc_str = str(rc_name)
        cid = comp_id_by_name.get(rc_str)
        if not cid:
            return False, None
        tf = comp_tf_by_name.get(rc_str)
        ekind = str(ent.get("kind") or "plane").lower()
        anc = {"kind": ekind}
        has_unit_dir = False
        if isinstance(prms, list) and len(prms) >= 6:
            dvec = _inv_row_major_transform(tf, prms[3:6], is_dir=True) if tf else [float(prms[3]), float(prms[4]), float(prms[5])]
            dlen = math.sqrt(sum(c * c for c in dvec))
            if dlen > 1e-12:
                anc["dir"] = [round(c / dlen, 9) for c in dvec]
                has_unit_dir = True
        if has_raw_ap and ekind in ("cylinder", "cone"):
            local_ap = (
                _inv_row_major_transform(tf, [float(raw_ap[0]), float(raw_ap[1]), float(raw_ap[2])], is_dir=False)
                if tf
                else [float(raw_ap[0]), float(raw_ap[1]), float(raw_ap[2])]
            )
            anc["axis_point"] = [round(float(c), 9) for c in local_ap]
        has_pos_radius = False
        if ekind in ("cylinder", "circle", "cone") and isinstance(prms, list) and len(prms) >= 7 and float(prms[6]) > 0.0:
            anc["radius"] = float(prms[6])
            has_pos_radius = True
        if isinstance(prms, list) and len(prms) >= 3:
            local_near = _inv_row_major_transform(tf, prms[:3], is_dir=False) if tf else [float(prms[0]), float(prms[1]), float(prms[2])]
            anc["near"] = local_near
            if math.sqrt(sum(c * c for c in local_near)) < 1e-9:
                if ent.get("is_datum_plane") is True:
                    anc["kind"] = "datum_plane"
                    if has_unit_dir:
                        anc["origin_anchor_verified"] = True
                elif ekind in ("cylinder", "circle", "cone") and has_unit_dir and has_pos_radius and (
                    ent.get("origin_geom_verified") is True or ekind == "circle"
                ):
                    anc["origin_anchor_verified"] = True
                elif ekind == "plane" and has_unit_dir and (
                    ent.get("face_origin_verified") is True
                    or ent.get("params_source") in ("face_closest_point", "face_closest_point_off_origin")
                ):
                    anc["origin_anchor_verified"] = True
        return True, {"component": cid, "anchor": anc}

    for midx, mate in enumerate(mate_list or [], start=1):
        if not isinstance(mate, dict):
            continue
        mname = str(mate.get("name") or f"mate_{midx}")
        mtype = str(mate.get("type") or "").strip().lower()
        if str(mate.get("derived_from") or "").strip().lower() == "belt":
            bsides: list[dict] = []
            belt_ok = True
            for ent in mate.get("entities") or []:
                if not isinstance(ent, dict):
                    continue
                ok_s, side_obj = _build_side_from_ent(ent)
                if not ok_s or side_obj is None or side_obj.get("component") is None:
                    belt_ok = False
                    break
                bsides.append(side_obj)
            if belt_ok and len(bsides) >= 2:
                belt_pairs.append((mname, bsides[:2]))
            else:
                omitted_mates.append({"name": mname, "type": mtype, "reason": "derived_from_belt"})
            continue
        if not mtype or mtype in ("unknown", "limit_distance", "limit_angle", "cam", "path", "rack_pinion", "slot", "lock_to_sketch"):
            omitted_mates.append({"name": mname, "type": mtype, "reason": "unsupported_mate_type"})
            continue
        sides: list[dict] = []
        bad_side = False
        for ent in mate.get("entities") or []:
            if not isinstance(ent, dict):
                continue
            ok_s, side_obj = _build_side_from_ent(ent)
            if not ok_s or side_obj is None:
                bad_side = True
                break
            sides.append(side_obj)
        if bad_side or len(sides) < 2:
            omitted_mates.append({"name": mname, "type": mtype, "reason": "unresolvable_mate_sides"})
            continue
        mnode: dict = {
            "id": f"m{midx}",
            "type": "mate",
            "mate_type": mtype,
            "sides": sides,
        }
        # SW-M1: analyze_assembly(mates).alignment on coincident/concentric is a readback sign
        # convention and can flip pre-placed assemblies to another solver branch when fed verbatim
        # into AddMate5; default to 'closest' for coincident/concentric auto-IR.
        if mtype in ("coincident", "concentric"):
            mnode["alignment"] = "closest"
        elif mate.get("alignment"):
            mnode["alignment"] = str(mate["alignment"])
        if mate.get("value") is not None:
            mnode["value"] = float(mate["value"])
        nodes.append(mnode)

    # Assemble consecutive derived_from="belt" mate pairs into Layer-0 belt_chain nodes (P6 / M1).
    chains: list[list[dict]] = []
    for _mname, pair in belt_pairs:
        p0, p1 = pair[0], pair[1]
        if chains and chains[-1][-1].get("component") == p0.get("component"):
            chains[-1].append(p1)
        else:
            chains.append([p0, p1])
    for bc_idx, pulleys in enumerate(chains, start=1):
        if len(pulleys) >= 2:
            nodes.append({
                "id": f"bc{bc_idx}",
                "type": "belt_chain",
                "pulleys": pulleys,
                "engage_belt": True,
            })

    graph = {
        "schema_version": "0.8.0-mechdog-draft",
        "document_type": "assembly",
        "units": "meters",
        "auto_generated": True,
        "nodes": nodes,
    }
    return {
        "status": "unverified",
        "graph": graph,
        "omitted_mates": omitted_mates,
    }


def _save_assembly_analysis(src: str, sha: str, *, recursive: bool = False, _visited: set | None = None) -> str:
    """The .SLDASM branch of save_analysis (Phase B + v0.5.3): components (tree order, full transforms)
    + mates (creation order, enum types, entity anchors) + assembly mass properties (graceful null if
    GetMassProperties2 fails on lightweight/large assemblies). With recursive=True, also recursively
    analyzes unique child .SLDASM subassemblies and records relationships.subassembly_artifacts."""
    visited = set() if _visited is None else _visited
    visited.add(os.path.normcase(os.path.abspath(src)))
    notes = []
    try:
        comp_params = {"analysis_type": "components"}
        if recursive:
            comp_params["include_children"] = True
        comp_items = _analysis_items(_call_raw("analyze_assembly", comp_params))
        # v0.5.13: Auto-paginate analyze_assembly(mates) in chunks (limit=25) so 150+ mate
        # assemblies never hit single-request timeout.
        mate_limit = 25
        mate_offset = 0
        merged_mates: list = []
        mates_obj: dict = {}
        while True:
            mate_items = _analysis_items(_call_raw("analyze_assembly", {
                "analysis_type": "mates",
                "offset": mate_offset,
                "limit": mate_limit,
            }))
            if not mate_items:
                break
            try:
                page_mates = json.loads(mate_items[0])
            except (ValueError, TypeError) as ex:
                _fail(f"FAILED | PAYLOAD_UNPARSEABLE | {ex}")
            if not isinstance(page_mates, dict):
                break
            chunk = page_mates.get("mates") or []
            merged_mates.extend(chunk)
            if mate_offset == 0:
                mates_obj = dict(page_mates)
            if not page_mates.get("has_more") or not chunk:
                break
            mate_offset += len(chunk)
        mates = dict(mates_obj)
        total_mc = max(int(mates_obj.get("total_mate_count") or 0), len(merged_mates))
        mates["mate_count"] = len(merged_mates)
        mates["total_mate_count"] = total_mc
        mates["returned_count"] = len(merged_mates)
        mates["mates"] = merged_mates
        mates.pop("has_more", None)
        mates.pop("offset", None)
        mates.pop("limit", None)
        if len(merged_mates) < total_mc:
            mates["truncated"] = True
            notes.append(f"WARNING=MATE_LIST_TRUNCATED ({len(merged_mates)}/{total_mc})")
        if mate_offset > 0:
            notes.append(f"mates_paged=true(total={len(merged_mates)}, page_limit={mate_limit})")
    except ToolError:
        raise
    except RuntimeError as ex:
        _fail(f"FAILED | ANALYZE_FAILED | {ex}")
    mass_kv = None
    try:
        mass_kv = _kv_dict(_analysis_items(_call_raw("analyze_model", {"analysis_type": "mass_properties", "name": ""})))
    except RuntimeError as ex:
        notes.append(f"mass_properties unavailable: {ex}")
    asm_geometry = None
    asm_bbox = None
    try:
        geo_resp = _call_raw(
            "analyze_assembly",
            {"analysis_type": "geometry", "bbox_mode": "tight", "precision": 9},
        )
        if geo_resp.get("status") == "COMPLETED":
            geo_items = _analysis_items(geo_resp)
            if geo_items:
                parsed_geo = json.loads(geo_items[0])
                if isinstance(parsed_geo, dict):
                    asm_geometry = parsed_geo
                    bbox_keys = ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z", "dx", "dy", "dz")
                    if all(isinstance(asm_geometry.get(f"bbox_{k}"), (int, float)) for k in bbox_keys):
                        asm_bbox = {k: asm_geometry[f"bbox_{k}"] for k in bbox_keys}
                        asm_geometry["bounding_box"] = asm_bbox
        else:
            err_geo = geo_resp.get("error") or {}
            notes.append(f"assembly geometry unavailable: {err_geo.get('code')}: {err_geo.get('message')}")
    except Exception as ex:  # noqa: BLE001
        notes.append(f"assembly geometry unavailable: {ex}")
    try:
        components = json.loads(comp_items[0]) if comp_items else {}
    except (ValueError, TypeError) as ex:
        _fail(f"FAILED | PAYLOAD_UNPARSEABLE | {ex}")

    part_files = []
    subassembly_artifacts = []
    seen_paths = set()
    for c in components.get("components", []):
        p = c.get("path")
        if not p or p in seen_paths:
            continue
        seen_paths.add(p)
        entry = {"path": p}
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                entry["hash"] = "sha256:" + hashlib.sha256(fh.read()).hexdigest()
        else:
            entry["missing"] = True
        part_files.append(entry)

        if recursive and p.lower().endswith(".sldasm") and os.path.isfile(p):
            norm_child = os.path.normcase(os.path.abspath(p))
            if norm_child not in visited:
                try:
                    sub_open = _call_raw("open_document", {"file_path": p})
                    if sub_open.get("status") == "FAILED":
                        _call_raw("activate_document", {"title": os.path.basename(p)})
                    with open(p, "rb") as fh:
                        sub_sha = hashlib.sha256(fh.read()).hexdigest()
                    sub_summary = _save_assembly_analysis(p, sub_sha, recursive=True, _visited=visited)
                    sub_art_path = _find_existing_artifact(p)
                    subassembly_artifacts.append({"source_path": p, "artifact_path": sub_art_path, "summary": sub_summary})
                except Exception as sub_ex:  # noqa: BLE001
                    notes.append(f"subassembly save_analysis failed for '{p}': {sub_ex}")
                finally:
                    try:
                        _call_raw("activate_document", {"title": os.path.basename(src)})
                    except Exception:  # noqa: BLE001
                        pass

    mass_obj = None
    if isinstance(mass_kv, dict):
        mass_obj = {
            "volume_m3": mass_kv.get("volume"),
            "surface_area_m2": mass_kv.get("surface_area"),
            "cg": {"x": mass_kv.get("cx"), "y": mass_kv.get("cy"), "z": mass_kv.get("cz")},
        }
        if mass_kv.get("mass") is not None:
            mass_obj["mass_kg"] = mass_kv.get("mass")
        if mass_kv.get("density") is not None:
            mass_obj["density_kg_m3"] = mass_kv.get("density")
        if mass_kv.get("mass_prop_accuracy_level") is not None:
            mass_obj["mass_prop_accuracy_level"] = int(mass_kv["mass_prop_accuracy_level"])
        if all(mass_kv.get(k) is not None for k in ("Ixx", "Iyy", "Izz")):
            mass_obj["inertia_com_kg_m2"] = {
                k: mass_kv.get(k) for k in ("Ixx", "Iyy", "Izz", "Ixy", "Ixz", "Iyz")
                if mass_kv.get(k) is not None
            }

    relationships = {"part_files": part_files, "category": None, "cluster_signals": {}}
    if subassembly_artifacts:
        relationships["subassembly_artifacts"] = subassembly_artifacts

    # v0.12.1 / v0.27.2: Assembly.cs emits row-major 3x3 R + t + scale; tag consistently as row_major
    # so downstream insert_components / IR callers never transpose valid rotations into inverses.
    if isinstance(components, dict):
        components["transform_rotation_order"] = "row_major"
        for _comp in components.get("components") or []:
            if isinstance(_comp, dict) and "transform" in _comp:
                _comp["rotation_order"] = "row_major"

    asm_ir_block = _build_assembly_ir_from_recipe(components, mates, part_files)

    artifact = {
        "identity": {
            "source_path": src,
            "source_filename": os.path.basename(src),
            "source_hash": "sha256:" + sha,
            "source_mtime": datetime.fromtimestamp(os.path.getmtime(src), timezone.utc).isoformat(),
            "schema_version": ANALYSIS_SCHEMA_VERSION,
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "generator": {"kind": "deterministic"},
        },
        "document_type": "assembly",
        "recipe": {
            "components": components,
            "mates": mates,
            "mass_properties": mass_obj,
            "geometry": asm_geometry,
            "bbox": asm_bbox,
        },
        "parameters": [],
        "ir": asm_ir_block,
        "relationships": relationships,
        "notes": notes,
    }

    out_dir = _artifact_dir_for(os.path.dirname(src))
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, os.path.basename(src) + ".analysis.json")
    try:
        atomic_write_text(out_path, json.dumps(artifact, ensure_ascii=False, indent=2))
    except OSError as ex:
        _fail(f"FAILED | ARTIFACT_WRITE_FAILED | {ex}")

    return (f"COMPLETED | artifact={out_path} | components={components.get('component_count')} | "
            f"mates={mates.get('mate_count')} | part_files={len(part_files)} | hash=sha256:{sha[:12]}")


# ---------------------------------------------------------------------------
# Tool: rebuild_from_ir  (adapter-only — the analysis pipeline's IR door, IR-ADR-005)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def rebuild_from_ir(
    artifact_path: str,
    fresh_document: bool = True,
    close_previous: bool = False,
    checkpoint_path: str = "",
    resume: bool = False,
    discard_on_failure: bool = False,
    allow_unverified: bool = True,
    sync_material_density: bool = False,
    allow_partial: bool = False,
) -> str:
    """Rebuild a part from its analysis artifact's Feature Graph IR (`artifact_path` MUST be a
    `.analysis.json` JSON file — never a binary `.SLDPRT`) — the verification half of
    the round-trip ("the LLM proposes, the round-trip decides", IR-ADR-006). Reads
    `<...>.analysis.json`, takes `ir.graph`, and executes it through the SAME deterministic
    pycompiler as the forward door submit_feature_graph (two doors, ONE compiler — never forked).

    fresh_document (default True): open a NEW blank part first — the normal round-trip flow
        (rebuild fresh, then compare_parts against the original). Pass False only if you have
        already prepared the target document yourself.

    allow_partial (default False): keeps rebuild strictly fail-closed when `ir.graph` is null;
        when True, executes `ir.verification.detail.partial_graph` (if present and schema-valid)
        and appends explicit `WARNING=PARTIAL_GRAPH_EXECUTED` with gap count and reason.

    The rebuild reproduces the part AS-ANALYZED. If the source file changed since the artifact
    was written (hash mismatch) the result carries source_stale=true — re-run save_analysis and
    regenerate the IR rather than trusting a stale graph.

    Returns the compiler's per-node summary (COMPLETED n/n, or the feature-level error and how
    far it got — partial geometry may remain; CAD ops are not transactional). Afterwards, verify
    with compare_parts and only then label the artifact's ir.verification. If you are GENERATING
    the ir.graph yourself, read the MCP resource `recipe://usage/index` first — it indexes the
    mapping/canonicalization rules the compiler expects. For full reverse-engineering acceptance
    tasks, read `recipe://usage/acceptance_sop` (or `get_recipe(section="acceptance_sop")`; in
    `search` mode via `mechdog_call_tool(tool_name="get_recipe", arguments_json='{"section":"acceptance_sop"}')`)."""
    global _state_version
    path = os.path.abspath(artifact_path)
    if not os.path.isfile(path):
        _fail(f"FAILED | ARTIFACT_NOT_FOUND | {path}")
    try:
        # utf-8-sig: tolerate a BOM — artifacts hand-edited or written by other Windows tools
        # (e.g. PowerShell 5.1 Out-File) may carry one; save_analysis itself writes without.
        with open(path, "r", encoding="utf-8-sig") as fh:
            artifact = json.load(fh)
    except (ValueError, OSError) as ex:
        _fail(f"FAILED | ARTIFACT_UNREADABLE | {ex}")

    if isinstance(artifact, dict) and artifact.get("schema_version") == "creo-analysis/1":
        graph, doc_registry, meta, env_err = _unpack_creo_analysis_envelope(artifact, source_path=path)
        if env_err:
            _fail(f"FAILED | {env_err}")
        val_errs = _validate_doc_closure(graph, doc_registry, meta)
        if val_errs:
            _fail("FAILED | VALIDATION_FAILED | " + "; ".join(val_errs) + " | no execution performed")
        text, ok, _sv = _run_graph(
            graph, fresh_document,
            close_previous=close_previous,
            checkpoint_path=checkpoint_path,
            resume=resume,
            discard_on_failure=discard_on_failure,
            doc_registry=doc_registry,
        )
        if not ok or text.startswith("FAILED"):
            _fail(text)
        return (
            text + f" | artifact={os.path.basename(path)} | envelope=creo-analysis/1"
            f" | root={meta['root']} | docs={meta['docs']}"
        )

    if isinstance(artifact, dict) and artifact.get("package_schema") == "crosscad-package/1":
        graph, doc_registry, meta, pkg_err = _unpack_crosscad_package_manifest(artifact, path)
        if pkg_err:
            _fail(f"FAILED | {pkg_err}")
        val_errs = _validate_doc_closure(graph, doc_registry, meta)
        if val_errs:
            _fail("FAILED | VALIDATION_FAILED | " + "; ".join(val_errs) + " | no execution performed")
        text, ok, _sv = _run_graph(
            graph, fresh_document,
            close_previous=close_previous,
            checkpoint_path=checkpoint_path,
            resume=resume,
            discard_on_failure=discard_on_failure,
            doc_registry=doc_registry,
        )
        if not ok or text.startswith("FAILED"):
            _fail(text)
        return (
            text + f" | artifact={os.path.basename(path)} | package=crosscad-package/1"
            f" | root={meta['root']} | docs={meta['docs']}"
        )

    ir = artifact.get("ir") or {}
    graph = ir.get("graph")
    ir_ver_status = (ir.get("verification") or {}).get("status") or ir.get("status") or "unverified"
    executed_partial = False
    partial_gap_count = 0
    partial_reason = ""
    if not isinstance(graph, dict) or not graph.get("nodes"):
        ver = ir.get("verification") or {}
        det = ver.get("detail") or {}
        status = ver.get("status")
        reason = det.get("reason")
        pgraph = det.get("partial_graph")
        if allow_partial and isinstance(pgraph, dict) and pgraph.get("nodes"):
            graph = pgraph
            executed_partial = True
            partial_gap_count = len((det.get("partial_skeleton") or {}).get("gaps") or det.get("missing") or [])
            partial_reason = str(reason or "PARTIAL_GRAPH")
            val_errs = _ir_validation_errors(graph)
            if val_errs:
                _fail("FAILED | VALIDATION_FAILED | " + "; ".join(val_errs) + " | partial_graph validation failed; no execution performed")
        else:
            partial_hint = ""
            if isinstance(pgraph, dict) and pgraph.get("nodes"):
                partial_hint = f" | partial_graph_nodes={len(pgraph['nodes'])} (pass allow_partial=True to execute mapped prefix)"
            _fail(f"FAILED | NO_IR_GRAPH | the artifact carries no executable ir.graph"
                  f"{f' (verification: {status} | {reason})' if status else ''}{partial_hint} — inspect "
                  f"ir.verification.detail; graphs outside the deterministic thin slice still require "
                  f"the AI/IR pass per cad-planner/recipe.md")
    if not allow_unverified and ir_ver_status != "verified":
        _fail(f"FAILED | UNVERIFIED_IR_BLOCKED | ir_verification_status={ir_ver_status} (pass allow_unverified=True to override)")

    # Stale-source signal (cache discipline, ADR-040): informative, not blocking — the graph
    # legitimately rebuilds the part AS-ANALYZED.
    source_stale = ""
    src = (artifact.get("identity") or {}).get("source_path")
    recorded = (artifact.get("identity") or {}).get("source_hash")
    if src and recorded and os.path.isfile(src):
        with open(src, "rb") as fh:
            current = "sha256:" + hashlib.sha256(fh.read()).hexdigest()
        if current != recorded:
            source_stale = " | source_stale=true (file changed since analysis — regenerate the artifact)"

    if sync_material_density and isinstance(graph, dict):
        cur_mat = graph.get("material")
        has_dens = isinstance(cur_mat, dict) and isinstance(cur_mat.get("density_kg_m3"), (int, float)) and float(cur_mat["density_kg_m3"]) > 0
        if not has_dens:
            cand_dens = None
            for src_obj in (
                artifact.get("material"),
                artifact.get("mass_properties"),
                artifact.get("mass"),
            ):
                if isinstance(src_obj, dict):
                    val = src_obj.get("density_kg_m3") or src_obj.get("density")
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0:
                        cand_dens = float(val)
                        break
            if cand_dens is not None:
                graph = dict(graph)
                new_mat = dict(cur_mat) if isinstance(cur_mat, dict) else {}
                new_mat["density_kg_m3"] = cand_dens
                graph["material"] = new_mat

    text, ok, _sv = _run_graph(
        graph, fresh_document,
        close_previous=close_previous,
        checkpoint_path=checkpoint_path,
        resume=resume,
        discard_on_failure=discard_on_failure,
    )
    if not ok or text.startswith("FAILED"):
        _fail(text)
    unver_warn = " | WARNING=UNVERIFIED_IR" if ir_ver_status != "verified" else ""
    partial_warn = ""
    if executed_partial:
        partial_warn = f" | WARNING=PARTIAL_GRAPH_EXECUTED | partial_gaps={partial_gap_count} | partial_reason={partial_reason}"
    elif ir_ver_status == "partial" or ((ir.get("verification") or {}).get("detail") or {}).get("partial_nodes"):
        partial_warn = " | WARNING=PARTIAL_GRAPH_EXECUTED"
    return text + f" | artifact={os.path.basename(path)} | ir_verification_status={ir_ver_status}{unver_warn}{partial_warn}{source_stale}"


# ---------------------------------------------------------------------------
# Shared compare-reference guards. A comparison must never turn into self-comparison.
# ---------------------------------------------------------------------------
def _compare_title_key(value: str) -> str:
    return os.path.splitext(os.path.basename(value.strip()))[0].casefold()


def _norm_long_path(p: str) -> str:
    """Resolve Windows 8.3 short paths (e.g. ADMINI~1 -> Administrator), including non-existent leaf names."""
    if not p:
        return ""
    raw = os.path.abspath(str(p))
    try:
        if os.path.exists(raw):
            rp = os.path.realpath(raw)
        else:
            cur = raw
            tail: list[str] = []
            rp = raw
            while True:
                parent = os.path.dirname(cur)
                if not parent or parent == cur:
                    break
                tail.append(os.path.basename(cur))
                cur = parent
                if os.path.exists(cur):
                    rp = os.path.join(os.path.realpath(cur), *reversed(tail))
                    break
    except Exception:  # noqa: BLE001
        rp = raw
    if rp.startswith("\\\\?\\"):
        rp = rp[4:]
    return rp


def _compare_reference(value: str, label: str) -> dict:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"DOC_{label}_EMPTY | pass an absolute CAD path or an open-document title")
    raw = value.strip()
    is_path = os.path.isabs(raw) or "/" in raw or "\\" in raw
    if not is_path:
        return {"kind": "title", "input": raw, "title": raw,
                "title_key": _compare_title_key(raw)}
    path = _norm_long_path(raw)
    if not os.path.isfile(path):
        # Never reinterpret a missing path as a title: that is how a compare lands on the
        # currently-active source document and manufactures a perfect but false PASS.
        raise RuntimeError(f"DOC_{label}_NOT_FOUND | {path}")
    return {"kind": "path", "input": raw, "path": path,
            "title_key": _compare_title_key(path)}


def _canon_path(p: str) -> str:
    """Normalize a filesystem path including Windows 8.3 short names (e.g. ADMINI~1 -> Administrator)."""
    if not p:
        return ""
    try:
        rp = os.path.realpath(p)
    except Exception:
        rp = os.path.abspath(p)
    if rp.startswith("\\\\?\\"):
        rp = rp[4:]
    return os.path.normcase(os.path.normpath(rp))


def _compare_references(doc_a: str, doc_b: str, *, allow_same_stem_paths: bool = False):
    a = _compare_reference(doc_a, "A")
    b = _compare_reference(doc_b, "B")
    same_stem_distinct_paths = False
    if a["kind"] == b["kind"] == "path":
        pa = _canon_path(a["path"])
        pb = _canon_path(b["path"])
        if pa == pb:
            raise RuntimeError(f"SAME_DOCUMENT | both inputs resolve to {pa}")
        if a["title_key"] == b["title_key"]:
            if allow_same_stem_paths:
                same_stem_distinct_paths = True
            else:
                raise RuntimeError(
                    "AMBIGUOUS_DOCUMENT_REFERENCE | both inputs have the same SolidWorks title stem "
                    f"'{a['title_key']}'. Rename the rebuilt document or pass its actual unique title; "
                    "SolidWorks cannot safely disambiguate same-title documents in one session.")
    elif a["kind"] == b["kind"] == "title" and a["title_key"] == b["title_key"]:
        raise RuntimeError(f"SAME_DOCUMENT | both inputs resolve to title '{a['input']}'")
    elif a["title_key"] == b["title_key"]:
        raise RuntimeError(
            "AMBIGUOUS_DOCUMENT_REFERENCE | both inputs have the same SolidWorks title stem "
            f"'{a['title_key']}'. Rename the rebuilt document or pass its actual unique title; "
            "SolidWorks cannot safely disambiguate same-title documents in one session.")
    a["same_stem_sequential"] = same_stem_distinct_paths
    b["same_stem_sequential"] = same_stem_distinct_paths
    return a, b


def _read_compare_identity(ref: dict, label: str, *, skip_open_if_active: bool = True) -> dict:
    # v0.18.3 (P1-1): Skip redundant open_document when the exact path is already the active document
    # (prevents SW2024/2026 modal/COM stall when compare_assemblies is called right after save_document).
    already_active = False
    state_response = None
    if skip_open_if_active and ref["kind"] == "path":
        pre_state = _call_raw("verify_state", {})
        if pre_state.get("status") == "COMPLETED":
            ps = pre_state.get("cadState") or {}
            pre_path = ps.get("activeDocumentPath") or ""
            pre_title = ps.get("activeDocument") or ""
            if (
                pre_path
                and pre_title
                and _compare_title_key(pre_title) == ref["title_key"]
                and _canon_path(pre_path) == _canon_path(ref["path"])
            ):
                already_active = True
                state_response = pre_state

    if not already_active:
        if ref["kind"] == "path":
            response = _call_raw("open_document", {"file_path": _norm_long_path(ref["path"])})
        else:
            response = _call_raw("activate_document", {"title": ref["title"]})
        if response.get("status") != "COMPLETED":
            err = response.get("error") or {}
            raise RuntimeError(
                f"DOC_{label}_UNAVAILABLE | {ref['input']} | {err.get('code')}: {err.get('message')}")

        # Read back the ACTIVE document after open/activate. Do not infer success from the
        # request alone. activeDocumentPath is additive on the fork's execution layer; older
        # executables still get title verification, never an automatic basename fallback.
        state_response = _call_raw("verify_state", {})
    if state_response.get("status") != "COMPLETED":
        err = state_response.get("error") or {}
        raise RuntimeError(
            f"DOC_{label}_IDENTITY_UNAVAILABLE | {err.get('code')}: {err.get('message')}")
    state = state_response.get("cadState") or {}
    title = state.get("activeDocument")
    actual_path = state.get("activeDocumentPath") or ""
    if not title:
        raise RuntimeError(f"DOC_{label}_IDENTITY_UNAVAILABLE | activeDocument is empty")
    if _compare_title_key(title) != ref["title_key"]:
        raise RuntimeError(
            f"DOC_{label}_IDENTITY_MISMATCH | requested={ref['input']} | active={title}")
    if ref["kind"] == "path" and actual_path:
        expected = _canon_path(ref["path"])
        actual = _canon_path(actual_path)
        if actual != expected:
            raise RuntimeError(
                f"DOC_{label}_IDENTITY_MISMATCH | requested={expected} | active={actual}")

    resolved_path = os.path.abspath(actual_path) if actual_path else ref.get("path")
    sha = None
    if resolved_path and os.path.isfile(resolved_path):
        digest = hashlib.sha256()
        with open(resolved_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        sha = digest.hexdigest()
    return {"title": title, "path": resolved_path or "UNSAVED",
            "title_key": _compare_title_key(title), "sha256": sha}


def _assert_distinct_compare_documents(a: dict, b: dict, *, allow_same_stem_paths: bool = False) -> None:
    same_path = (a["path"] != "UNSAVED" and b["path"] != "UNSAVED"
                 and _canon_path(a["path"]) == _canon_path(b["path"]))
    if same_path:
        raise RuntimeError(
            f"SAME_DOCUMENT | A resolved to {a['title']} <{a['path']}>; "
            f"B resolved to {b['title']} <{b['path']}>")
    if allow_same_stem_paths:
        if a["path"] == "UNSAVED" or b["path"] == "UNSAVED":
            raise RuntimeError(
                f"SAME_DOCUMENT | same-stem sequential compare requires both inputs on disk; "
                f"A={a['title']} <{a['path']}>, B={b['title']} <{b['path']}>")
        return
    if a["title_key"] == b["title_key"]:
        raise RuntimeError(
            f"SAME_DOCUMENT | A resolved to {a['title']} <{a['path']}>; "
            f"B resolved to {b['title']} <{b['path']}>")


def _compare_document_evidence(a: dict, b: dict) -> str:
    return (f"A={a['title']}<{a['path']}> sha256={(a['sha256'] or 'n/a')[:12]} | "
            f"B={b['title']}<{b['path']}> sha256={(b['sha256'] or 'n/a')[:12]}")


# ---------------------------------------------------------------------------
# Tool: compare_parts  (adapter-only — the objective round-trip verifier, ADR-040/A0)
# ---------------------------------------------------------------------------
@mcp.tool(structured_output=False)
def compare_parts(
    doc_a: str,
    doc_b: str,
    detail: str = "",
    verification_policy: Literal["strict", "geometry_equivalent", "strict_extended", "feature_level_strict"] = "strict",
    geometry_equiv_tol_pct: float = 0.5,
    check_feature_level: bool = False,
    congruence_check: Literal["none", "coincidence_transform"] = "none",
    ignore_zero_area_faces: bool = False,
    density_normalized: bool = False,
) -> str:
    """Objectively diff two part documents — the round-trip verifier behind the artifact's
    `verified` label (and a general-purpose "are these the same part?" check).

    doc_a / doc_b: EITHER an absolute .SLDPRT path (opened/activated from disk) OR the TITLE of
        an already-open document (e.g. 'Part4' for an unsaved rebuild). doc_a is the REFERENCE
        (deltas are relative to it — normally the original; doc_b = the rebuild). Both references
        are resolved and read back. Same-title stems are rejected as AMBIGUOUS, a path open failure
        NEVER falls back to basename activation, and resolved A==B returns SAME_DOCUMENT, never PASS.
        The result reports each resolved title, full path when saved, and file-hash prefix.

    For each doc it runs analyze_model(geometry + mass_properties) and reports topology
    (bodies/faces/edges/vertices), volume, surface area and CG side by side with deltas, plus
    the DECIDED verified-criteria verdict (analysis-artifact.schema.json): topology EXACT AND
    |ΔV| <= 1% AND |ΔA| <= 1%. The verdict is a REPORT — writing ir.verification into the
    artifact stays the caller's job. Read-only geometry-wise (activation may switch the active
    document; doc_b is left active). bbox comparison: pending (analyze doesn't expose it yet).

    detail='faces' (optional): ALSO run analyze_model(faces) on both and list the surfaces that
        are EXTRA (in doc_b only) or MISSING (in doc_a only), matched by supporting plane (normal
        + offset) for planar faces and by (axis, radius) for cylinders. This is the ONE diagnosis a
        point-query can't do — it turns "which face did my rebuild add/drop?" into one call instead
        of manually pairing two full face lists. Faces are reported with their key attributes + the
        stable index `i` in their own document.

    verification_policy (optional, default 'strict'):
        - 'strict': PASS requires topology EXACT AND |dV| <= 1% AND |dA| <= 1%.
        - 'geometry_equivalent' (requires detail='faces'): when topology differs only by face
          segmentation and |dV| <= 1% AND |dA| <= 1% AND (unmatched_area_ratio <= geometry_equiv_tol_pct
          OR agg_area_diff <= geometry_equiv_tol_pct), upgrades verdict to PASS_GEOMETRY_EQUIVALENT.
          NOTE: PASS_GEOMETRY_EQUIVALENT is an area-equivalence classification, NOT topology EXACT,
          and does NOT satisfy strict `verified` criteria.
        - 'strict_extended' (v0.9.13 six-criteria gate): requires ALL 6 criteria to PASS:
          (1) topology EXACT, (2) |dV| <= 1%, (3) |dA| <= 1%, (4) principal inertia max_diag <= 1%,
          (5) inertia products max_prod <= 1e-4 kg*m^2, (6) per-body sorted volume set relative diff <= 1%.
          Returns verified_criteria=PASS_STRICT_EXTENDED or FAIL with per-criterion breakdown.
    geometry_equiv_tol_pct (optional, default 0.5): percentage threshold for unmatched_area_ratio /
        agg_area_diff when evaluating geometry_equivalent=true(face_segmentation_only).
    congruence_check (optional, default 'none', v0.21.0):
        - 'none': skip Parasolid kernel body congruence check.
        - 'coincidence_transform': invokes IBody2.GetCoincidenceTransform2 across solid bodies of doc_a and doc_b
          (requires both documents simultaneously open). Reports `congruence: coincidence_transform=CONGRUENT(...)`
          or `NOT_CONGRUENT(...)`. When congruent in identity pose with matching bodies/faces/edges and |dV|<=1%
          and |dA|<=1% (differing only in periodic seam vertices, e.g. 1-11-10-10 vs 1-11-10-0), appends
          `seam_vertex_only_congruent=true` and upgrades FAIL to PASS_CONGRUENT.
    ignore_zero_area_faces (optional, default False): forces detail='faces' and, when topology counts
        differ ONLY because of degenerate zero-area sliver faces (all unmatched faces satisfy |area| < 1e-10 m^2,
        unmatched_area_ratio=0.00%, zero_area_sliver_only=true) while |dV|<=1%, |dA|<=1% (and remaining
        non-topology six-criteria gates pass under strict_extended/feature_level_strict), upgrades FAIL to
        PASS_GEOMETRY_EQUIV_ZERO_AREA (accepted as status='verified' with detail.verified_by='PASS_GEOMETRY_EQUIV_ZERO_AREA'
        per analysis-artifact.schema.json). Default False stays strict FAIL and appends a retry hint.
    density_normalized (optional, default False): queries analyze_model(mass_properties) on both documents
        with density=1.0 and appends density_normalized=true so strict_extended compares pure geometry
        without density-mismatch false alarms (e.g. 7800 vs 1000 kg/m^3). Even when False, strict_extended /
        feature_level_strict automatically gate inertia_diag and inertia_prod on density-normalized inertia
        (I/ρ, i.e. norm_max_diag / norm_max_prod) whenever both documents report positive differing densities,
        and explicitly emit density_mismatch=true(A=...,B=...,ratio=...,inertia_gated_on=I/rho)."""
    def _read(ref: dict, label: str, want_faces: bool, want_bodies: bool):
        identity = _read_compare_identity(ref, label)
        geo = _kv_dict(_analysis_items(_call_raw("analyze_model", {"analysis_type": "geometry", "name": ""})))
        mp_params = {"analysis_type": "mass_properties", "name": ""}
        if density_normalized:
            mp_params["density"] = 1.0
        mass_resp = _call_raw("analyze_model", mp_params)
        if mass_resp.get("status") == "COMPLETED":
            mass = _kv_dict(_analysis_items(mass_resp))
        elif geo.get("bodies") == 0:
            # v0.9.16: Surface-only part (0 solid bodies) — allow topology + bbox comparison without aborting.
            mass = {}
        else:
            mass = _kv_dict(_analysis_items(mass_resp))  # raises original ANALYSIS_FAILED
        faces = None
        if want_faces:
            items = _analysis_items(_call_raw("analyze_model", {"analysis_type": "faces", "name": ""}))
            faces = json.loads(items[0]).get("faces", []) if items else []
        bodies_list = None
        if want_bodies and isinstance(geo.get("bodies"), (int, float)) and int(geo["bodies"]) > 1:
            try:
                bitems = _analysis_items(_call_raw("analyze_model", {"analysis_type": "bodies", "name": ""}))
                bodies_list = json.loads(bitems[0]).get("bodies", []) if bitems else []
            except Exception:  # noqa: BLE001
                bodies_list = []
        return geo, mass, faces, bodies_list, identity

    want_faces = (detail == "faces") or bool(ignore_zero_area_faces)
    want_bodies = verification_policy in ("strict_extended", "feature_level_strict")
    want_feature_level = check_feature_level or verification_policy == "feature_level_strict"
    try:
        ref_a, ref_b = _compare_references(doc_a, doc_b, allow_same_stem_paths=True)
        sequential_same_stem = bool(ref_a.get("same_stem_sequential"))
        geo_a, mass_a, faces_a, bodies_a, identity_a = _read(ref_a, "A", want_faces, want_bodies)
        if sequential_same_stem:
            # SolidWorks cannot hold two different directories' same-stem .SLDPRT open at once;
            # close A right after sampling so B opens cleanly from its own distinct disk path.
            close_resp = _call_raw("close_document", {"document": identity_a["title"], "save": False})
            if close_resp.get("status") != "COMPLETED":
                err = close_resp.get("error") or {}
                raise RuntimeError(
                    f"DOC_A_CLOSE_FAILED | could not close '{identity_a['title']}' before opening same-stem B | "
                    f"{err.get('code')}: {err.get('message')}")
        geo_b, mass_b, faces_b, bodies_b, identity_b = _read(ref_b, "B", want_faces, want_bodies)
        _assert_distinct_compare_documents(identity_a, identity_b, allow_same_stem_paths=sequential_same_stem)
    except RuntimeError as ex:
        _fail(f"FAILED | {ex}")

    topo_keys = ("bodies", "faces", "edges", "vertices")
    topo_a = [geo_a.get(k) for k in topo_keys]
    topo_b = [geo_b.get(k) for k in topo_keys]
    topology_exact = topo_a == topo_b and None not in topo_a

    def _delta_pct(a, b):
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or a == 0:
            return None
        return (b - a) / a * 100.0

    def _census_area(geo_d):
        raw_c = geo_d.get("face_type_census")
        if isinstance(raw_c, str):
            try:
                raw_c = json.loads(raw_c)
            except Exception:
                return None
        if not isinstance(raw_c, dict) or not raw_c:
            return None
        tot = 0.0
        for v in raw_c.values():
            if isinstance(v, dict) and isinstance(v.get("area"), (int, float)):
                tot += float(v["area"])
        return tot if tot > 0.0 else None

    area_a = mass_a.get("surface_area") if isinstance(mass_a.get("surface_area"), (int, float)) else _census_area(geo_a)
    area_b = mass_b.get("surface_area") if isinstance(mass_b.get("surface_area"), (int, float)) else _census_area(geo_b)
    dv = _delta_pct(mass_a.get("volume"), mass_b.get("volume"))
    da = _delta_pct(area_a, area_b)
    cg_dist = None
    if all(isinstance(mass_x.get(k), (int, float)) for mass_x in (mass_a, mass_b) for k in ("cx", "cy", "cz")):
        cg_dist = ((mass_a["cx"] - mass_b["cx"]) ** 2 + (mass_a["cy"] - mass_b["cy"]) ** 2
                   + (mass_a["cz"] - mass_b["cz"]) ** 2) ** 0.5

    surface_only = (geo_a.get("bodies") == 0 and geo_b.get("bodies") == 0 and not mass_a and not mass_b)
    if surface_only:
        sb_a = geo_a.get("surface_bodies", 0)
        sb_b = geo_b.get("surface_bodies", 0)
        bbox_ok = True
        for bk in ("bbox_dx", "bbox_dy", "bbox_dz"):
            va, vb = geo_a.get(bk), geo_b.get(bk)
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and va > 1e-9:
                if abs(vb - va) / va > 0.01:
                    bbox_ok = False
        area_ok = (da is None) or (abs(da) <= 1.0)
        verified = topology_exact and sb_a == sb_b and bbox_ok and area_ok
        verdict_label = "PASS_SURFACE_ONLY" if verified else "FAIL"
    else:
        verified = (topology_exact and dv is not None and da is not None
                    and abs(dv) <= 1.0 and abs(da) <= 1.0)
        verdict_label = "PASS" if verified else "FAIL"

    fmt = lambda v, spec=".6g": ("?" if v is None else format(v, spec))  # noqa: E731
    line = (f"COMPLETED | verified_criteria={verdict_label} | "
            f"topology A={'-'.join(str(t) for t in topo_a)} B={'-'.join(str(t) for t in topo_b)} "
            f"{'EXACT' if topology_exact else 'DIFFER'} | "
            f"volume A={fmt(mass_a.get('volume'))} B={fmt(mass_b.get('volume'))} dV={fmt(dv, '.4f')}% | "
            f"area A={fmt(area_a)} B={fmt(area_b)} dA={fmt(da, '.4f')}% | "
            f"cg_distance={fmt(cg_dist)} m | reference=A ({doc_a})\n"
            f"documents: {_compare_document_evidence(identity_a, identity_b)}")

    # v0.4.2 / v0.5.6: Report inertia tensor comparison (informational — not part of verified_criteria).
    # When both sides report positive density and differ, also report density-normalized inertia
    # so identical geometry with unmatched material density is not mistaken for a geometric error.
    max_diag = None
    max_prod = None
    norm_max = None
    norm_max_prod = None
    dens_mismatch = False
    density_ratio = None
    dens_a_val = None
    dens_b_val = None
    if all(isinstance(m.get(k), (int, float)) for m in (mass_a, mass_b) for k in ("Ixx", "Iyy", "Izz")):
        diag_pcts = [
            abs(_delta_pct(mass_a[k], mass_b[k]))
            for k in ("Ixx", "Iyy", "Izz")
            if _delta_pct(mass_a[k], mass_b[k]) is not None
        ]
        max_diag = max(diag_pcts) if diag_pcts else None
        prod_by_axis = {
            k: abs(float(mass_b[k]) - float(mass_a[k]))
            for k in ("Ixy", "Ixz", "Iyz")
            if isinstance(mass_a.get(k), (int, float)) and isinstance(mass_b.get(k), (int, float))
        }
        prod_diffs = list(prod_by_axis.values())
        max_prod = max(prod_diffs) if prod_diffs else None
        prod_detail = ""
        if prod_by_axis:
            parts = [f"d{k}={prod_by_axis[k]:.3e}({prod_by_axis[k] / 1e-4:.2f}x)" for k in ("Ixy", "Ixz", "Iyz") if k in prod_by_axis]
            prod_detail = f" [{' '.join(parts)}]"
        dens_a = mass_a.get("document_density") if density_normalized and mass_a.get("document_density") is not None else mass_a.get("density")
        dens_b = mass_b.get("document_density") if density_normalized and mass_b.get("document_density") is not None else mass_b.get("density")
        dens_str = ""
        norm_str = ""
        if isinstance(dens_a, (int, float)) and isinstance(dens_b, (int, float)) and dens_a > 0 and dens_b > 0:
            dens_str = f" density A={fmt(dens_a, '.6g')} B={fmt(dens_b, '.6g')}"
            ratio = float(dens_a) / float(dens_b)
            if not density_normalized and abs(ratio - 1.0) > 1e-4:
                dens_mismatch = True
                density_ratio = ratio
                dens_a_val = float(dens_a)
                dens_b_val = float(dens_b)
                norm_pcts = [
                    abs(_delta_pct(mass_a[k], float(mass_b[k]) * ratio))
                    for k in ("Ixx", "Iyy", "Izz")
                    if _delta_pct(mass_a[k], float(mass_b[k]) * ratio) is not None
                ]
                norm_max = max(norm_pcts) if norm_pcts else None
                norm_prod_diffs = [
                    abs(float(mass_b[k]) * ratio - float(mass_a[k]))
                    for k in ("Ixy", "Ixz", "Iyz")
                    if isinstance(mass_a.get(k), (int, float)) and isinstance(mass_b.get(k), (int, float))
                ]
                norm_max_prod = max(norm_prod_diffs) if norm_prod_diffs else None
                norm_str = f" norm_max_diag={fmt(norm_max, '.4f')}% (density_ratio={ratio:.4f})"
                if norm_max_prod is not None:
                    norm_str += f" norm_max_prod={fmt(norm_max_prod, '.3e')} kg*m^2"
        if density_normalized:
            norm_str += " density_normalized=true"
        tag = "[gated]" if verification_policy in ("strict_extended", "feature_level_strict") else "[informational]"
        line += (
            f"\ninertia: max_diag={fmt(max_diag, '.4f')}% "
            f"max_prod={fmt(max_prod, '.3e')} kg*m^2{prod_detail}{dens_str}{norm_str} {tag}"
        )

    # v0.9.13 + v0.26.8 + v0.27.2: Six-criteria gate applies to solid parts under strict_extended
    # and feature_level_strict; pure surface-only parts keep PASS_SURFACE_ONLY cleanly.
    # When both documents report differing positive densities, gate inertia on I/ρ so material-only
    # mismatches never cause false geometric failures while remaining explicitly disclosed.
    if verification_policy in ("strict_extended", "feature_level_strict"):
        if surface_only:
            line += "\nsix_criteria: NOT_APPLICABLE(surface_only)"
        else:
            c_topo = topology_exact
            c_vol = dv is not None and abs(dv) <= 1.0
            c_area = da is not None and abs(da) <= 1.0
            eff_diag = norm_max if dens_mismatch else max_diag
            eff_prod = norm_max_prod if dens_mismatch else max_prod
            c_diag = eff_diag is not None and eff_diag <= 1.0
            c_prod = eff_prod is not None and eff_prod <= 1e-4
            max_body_dv = None
            n_bodies_a = int(geo_a["bodies"]) if isinstance(geo_a.get("bodies"), (int, float)) else None
            n_bodies_b = int(geo_b["bodies"]) if isinstance(geo_b.get("bodies"), (int, float)) else None
            if n_bodies_a == 1 and n_bodies_b == 1:
                c_bodies = c_vol
                max_body_dv = abs(dv) if dv is not None else None
            elif isinstance(bodies_a, list) and isinstance(bodies_b, list) and len(bodies_a) == len(bodies_b) and len(bodies_a) > 0:
                vols_a = sorted(float(b.get("volume") or 0.0) for b in bodies_a)
                vols_b = sorted(float(b.get("volume") or 0.0) for b in bodies_b)
                bdvs = [abs(_delta_pct(va, vb)) for va, vb in zip(vols_a, vols_b) if _delta_pct(va, vb) is not None]
                if len(bdvs) == len(vols_a):
                    max_body_dv = max(bdvs)
                    c_bodies = max_body_dv <= 1.0
                else:
                    c_bodies = False
            else:
                c_bodies = False
            all_six = c_topo and c_vol and c_area and c_diag and c_prod and c_bodies
            pass_label = "PASS_STRICT_EXTENDED" if verification_policy == "strict_extended" else "PASS_FEATURE_LEVEL_STRICT"
            new_label = pass_label if all_six else "FAIL"
            line = line.replace(
                f"verified_criteria={verdict_label}",
                f"verified_criteria={new_label}",
                1,
            )
            verdict_label = new_label
            verified = all_six
            dens_mismatch_str = (
                f" density_mismatch=true(A={fmt(dens_a_val, '.6g')},B={fmt(dens_b_val, '.6g')},ratio={density_ratio:.4f},inertia_gated_on=I/rho)"
                if dens_mismatch
                else ""
            )
            line += (
                f"\nsix_criteria: topo={'PASS' if c_topo else 'FAIL'} "
                f"dV={'PASS' if c_vol else 'FAIL'} dA={'PASS' if c_area else 'FAIL'} "
                f"inertia_diag={'PASS' if c_diag else 'FAIL'} inertia_prod={'PASS' if c_prod else 'FAIL'} "
                f"body_volumes={'PASS' if c_bodies else 'FAIL'}(max_dV={fmt(max_body_dv, '.4f')}%)"
                f"{dens_mismatch_str}"
            )

    if want_faces:
        missing, extra = _diff_faces(faces_a, faces_b)
        total_area_a = sum(float(f.get("area") or 0.0) for f in faces_a if isinstance(f.get("area"), (int, float)))
        total_area_b = sum(float(f.get("area") or 0.0) for f in faces_b if isinstance(f.get("area"), (int, float)))
        unmatched_area = (
            sum(float(f.get("area") or 0.0) for f in missing if isinstance(f.get("area"), (int, float)))
            + sum(float(f.get("area") or 0.0) for f in extra if isinstance(f.get("area"), (int, float)))
        )
        near_zero_count = sum(
            1 for f in (missing + extra)
            if isinstance(f.get("area"), (int, float)) and abs(float(f.get("area"))) < 1e-10
        )
        unmatched_total = len(missing) + len(extra)
        all_unmatched_zero_area = unmatched_total > 0 and near_zero_count == unmatched_total
        area_ratio = (unmatched_area / (total_area_a + total_area_b) * 100.0) if (total_area_a + total_area_b) > 0 else None
        area_ratio_str = f" unmatched_area_ratio={area_ratio:.2f}%" if area_ratio is not None else ""
        zero_str = f" near_zero_area_faces={near_zero_count}" if near_zero_count > 0 else ""
        if not topology_exact and all_unmatched_zero_area:
            zero_str += f" zero_area_sliver_only=true(count={near_zero_count})"
            if ignore_zero_area_faces and not surface_only:
                if verification_policy == "strict" and dv is not None and abs(dv) <= 1.0 and da is not None and abs(da) <= 1.0:
                    if "verified_criteria=FAIL" in line:
                        line = line.replace("verified_criteria=FAIL", "verified_criteria=PASS_GEOMETRY_EQUIV_ZERO_AREA", 1)
                        verdict_label = "PASS_GEOMETRY_EQUIV_ZERO_AREA"
                        verified = True
                elif (
                    verification_policy in ("strict_extended", "feature_level_strict")
                    and c_vol and c_area and c_diag and c_prod and c_bodies
                ):
                    if "verified_criteria=FAIL" in line:
                        line = line.replace("verified_criteria=FAIL", "verified_criteria=PASS_GEOMETRY_EQUIV_ZERO_AREA", 1)
                        line = line.replace(
                            "six_criteria: topo=FAIL",
                            f"six_criteria: topo=ZERO_AREA_SLIVER_ONLY({near_zero_count})",
                            1,
                        )
                        verdict_label = "PASS_GEOMETRY_EQUIV_ZERO_AREA"
                        verified = True
            elif not ignore_zero_area_faces and not surface_only:
                zero_str += " hint=strict_FAIL_only_zero_area_slivers_differ(retry with ignore_zero_area_faces=True)"

        # v0.5.12: Support-surface area aggregation for 1:N face segmentation (e.g. ICE split cylinders/planes).
        def _support_key(f: dict):
            kind = str(f.get("kind") or ("plane" if f.get("planar") else "other")).lower()
            if kind == "plane" or f.get("planar"):
                n = f.get("normal")
                p = f.get("point")
                if isinstance(n, list) and len(n) >= 3 and isinstance(p, list) and len(p) >= 3:
                    nx, ny, nz = float(n[0]), float(n[1]), float(n[2])
                    # Canonicalize sign of normal so opposing/same-plane faces share key
                    for c in (nx, ny, nz):
                        if abs(c) > 1e-4:
                            if c < 0:
                                nx, ny, nz = -nx, -ny, -nz
                            break
                    d = nx * float(p[0]) + ny * float(p[1]) + nz * float(p[2])
                    return ("plane", round(nx, 3), round(ny, 3), round(nz, 3), round(d, 4))
            if kind == "cylinder":
                ax = f.get("axis")
                orig = f.get("origin") or f.get("point")
                rad = f.get("radius")
                if isinstance(ax, list) and len(ax) >= 3 and isinstance(orig, list) and len(orig) >= 3 and isinstance(rad, (int, float)):
                    ax0, ax1, ax2 = float(ax[0]), float(ax[1]), float(ax[2])
                    for c in (ax0, ax1, ax2):
                        if abs(c) > 1e-4:
                            if c < 0:
                                ax0, ax1, ax2 = -ax0, -ax1, -ax2
                            break
                    ox, oy, oz = float(orig[0]), float(orig[1]), float(orig[2])
                    proj = ox * ax0 + oy * ax1 + oz * ax2
                    px, py, pz = ox - proj * ax0, oy - proj * ax1, oz - proj * ax2
                    return ("cylinder", round(ax0, 3), round(ax1, 3), round(ax2, 3), round(px, 4), round(py, 4), round(pz, 4), round(float(rad), 4))
            # v0.18.2: Dedicated canonical keys for torus & cone so axis-flipped torus/cone faces
            # group together for surface_orientation_flip_count diagnostics (fixes Excavator torus=2 leak).
            if kind == "torus":
                ax = f.get("axis")
                ctr = f.get("center") or f.get("origin") or f.get("point")
                maj = f.get("major_radius")
                mnr = f.get("minor_radius")
                if (
                    isinstance(ax, list) and len(ax) >= 3
                    and isinstance(ctr, list) and len(ctr) >= 3
                    and isinstance(maj, (int, float)) and isinstance(mnr, (int, float))
                ):
                    ax0, ax1, ax2 = float(ax[0]), float(ax[1]), float(ax[2])
                    for c in (ax0, ax1, ax2):
                        if abs(c) > 1e-4:
                            if c < 0:
                                ax0, ax1, ax2 = -ax0, -ax1, -ax2
                            break
                    return (
                        "torus",
                        round(float(ctr[0]), 4), round(float(ctr[1]), 4), round(float(ctr[2]), 4),
                        round(ax0, 3), round(ax1, 3), round(ax2, 3),
                        round(float(maj), 4), round(float(mnr), 4),
                    )
            if kind == "cone":
                ax = f.get("axis")
                orig = f.get("origin") or f.get("point")
                ha = f.get("half_angle")
                if isinstance(ax, list) and len(ax) >= 3 and isinstance(orig, list) and len(orig) >= 3 and isinstance(ha, (int, float)):
                    ax0, ax1, ax2 = float(ax[0]), float(ax[1]), float(ax[2])
                    for c in (ax0, ax1, ax2):
                        if abs(c) > 1e-4:
                            if c < 0:
                                ax0, ax1, ax2 = -ax0, -ax1, -ax2
                            break
                    ox, oy, oz = float(orig[0]), float(orig[1]), float(orig[2])
                    proj = ox * ax0 + oy * ax1 + oz * ax2
                    px, py, pz = ox - proj * ax0, oy - proj * ax1, oz - proj * ax2
                    return (
                        "cone",
                        round(ax0, 3), round(ax1, 3), round(ax2, 3),
                        round(px, 4), round(py, 4), round(pz, 4),
                        round(float(ha), 4),
                    )
            # v0.5.13: Never collapse distinct non-analytic surfaces (bspline/torus/sphere/cone/other)
            # into a single (kind,) bucket — key by quantized (point, area) so genuinely different
            # freeform faces cannot cancel each other out in agg_area_diff.
            p = f.get("point")
            area = f.get("area")
            if isinstance(p, list) and len(p) >= 3 and isinstance(area, (int, float)):
                return (kind, round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3), round(float(area), 6))
            return (kind, id(f))

        agg_a: dict = {}
        cnt_a: dict = {}
        for f in faces_a:
            k = _support_key(f)
            agg_a[k] = agg_a.get(k, 0.0) + float(f.get("area") or 0.0)
            cnt_a[k] = cnt_a.get(k, 0) + 1
        agg_b: dict = {}
        cnt_b: dict = {}
        for f in faces_b:
            k = _support_key(f)
            agg_b[k] = agg_b.get(k, 0.0) + float(f.get("area") or 0.0)
            cnt_b[k] = cnt_b.get(k, 0) + 1
        all_keys = set(agg_a) | set(agg_b)
        agg_diff = sum(abs(agg_a.get(k, 0.0) - agg_b.get(k, 0.0)) for k in all_keys)
        agg_ratio = (agg_diff / (total_area_a + total_area_b) * 100.0) if (total_area_a + total_area_b) > 0 else None
        segmented_groups = sum(
            1 for k in all_keys
            if cnt_a.get(k, 0) > 0 and cnt_b.get(k, 0) > 0 and cnt_a.get(k, 0) != cnt_b.get(k, 0)
        )
        agg_str = ""
        if not topology_exact and agg_ratio is not None:
            agg_str = f" agg_area_diff={agg_ratio:.2f}% segmented_groups={segmented_groups}"

        geom_eq_tol = max(0.0, float(geometry_equiv_tol_pct))
        geom_eq_str = ""
        is_geom_equiv = (
            not topology_exact
            and dv is not None and abs(dv) <= 1.0
            and da is not None and abs(da) <= 1.0
            and ((area_ratio is not None and area_ratio <= geom_eq_tol) or (agg_ratio is not None and agg_ratio <= geom_eq_tol))
        )
        if is_geom_equiv:
            geom_eq_str = f" geometry_equivalent=true(face_segmentation_only) tol={geom_eq_tol:g}%"
            if verification_policy == "geometry_equivalent" and not verified:
                line = line.replace("verified_criteria=FAIL", "verified_criteria=PASS_GEOMETRY_EQUIVALENT", 1)
        # v0.13.2 + v0.17.3: Count matched analytic faces whose underlying surface parameterization vector
        # (plane surface_normal_raw / cylinder, torus, cone axis) is antiparallel (dot < -0.99) — distinguishes
        # Parasolid historical parameterization flips from geometric/dimension errors.
        fa_by_key: dict = {}
        for f in faces_a:
            fa_by_key.setdefault(_support_key(f), []).append(f)
        fb_by_key: dict = {}
        for f in faces_b:
            fb_by_key.setdefault(_support_key(f), []).append(f)
        flip_counts = {"plane": 0, "cylinder": 0, "torus": 0, "cone": 0}
        for k in set(fa_by_key) & set(fb_by_key):
            if not (isinstance(k, tuple) and k and k[0] in flip_counts):
                continue
            la = sorted(fa_by_key[k], key=lambda x: float(x.get("area") or 0.0))
            lb = sorted(fb_by_key[k], key=lambda x: float(x.get("area") or 0.0))
            for fa_i, fb_i in zip(la, lb):
                if k[0] == "plane":
                    va = fa_i.get("surface_normal_raw") or fa_i.get("normal")
                    vb = fb_i.get("surface_normal_raw") or fb_i.get("normal")
                else:
                    va = fa_i.get("axis")
                    vb = fb_i.get("axis")
                if isinstance(va, list) and len(va) >= 3 and isinstance(vb, list) and len(vb) >= 3:
                    dot = float(va[0]) * float(vb[0]) + float(va[1]) * float(vb[1]) + float(va[2]) * float(vb[2])
                    if dot < -0.99:
                        flip_counts[k[0]] += 1
        flip_total = sum(flip_counts.values())
        flip_str = (
            f" surface_orientation_flip_count={flip_total}"
            f"(plane={flip_counts['plane']},cylinder={flip_counts['cylinder']},"
            f"torus={flip_counts['torus']},cone={flip_counts['cone']})"
            if flip_total > 0 else ""
        )

        line += (f"\nfaces: matched={len(faces_a) - len(missing)} "
                 f"MISSING(in A only)={len(missing)} EXTRA(in B only)={len(extra)}"
                 f"{area_ratio_str}{zero_str}{agg_str}{geom_eq_str}{flip_str}")

        def _list(faces, cap=20):
            shown = "; ".join(_face_desc(f) for f in faces[:cap])
            if len(faces) > cap:
                shown += f"; …(+{len(faces) - cap} more)"
            return shown
        if missing:
            line += "\n  MISSING: " + _list(missing)
        if extra:
            line += "\n  EXTRA:   " + _list(extra)

    # v0.21.0 (P1-3b/c): Optional Parasolid kernel congruence check via IBody2.GetCoincidenceTransform2.
    if congruence_check == "coincidence_transform":
        if sequential_same_stem:
            line += "\ncongruence: coincidence_transform=SKIPPED(sequential_same_stem_not_both_open)"
        else:
            cc_resp = _call_raw("check_coincidence", {
                "doc_a": identity_a["title"],
                "doc_b": identity_b["title"],
            })
            if cc_resp.get("status") == "COMPLETED":
                cc_items = _analysis_items(cc_resp)
                cc_data = json.loads(cc_items[0]) if cc_items else {}
                is_cong = bool(cc_data.get("congruent"))
                matched_b = cc_data.get("matched_bodies", 0)
                total_b = cc_data.get("total_bodies", 0)
                max_tr = cc_data.get("max_translation_m")
                all_id = bool(cc_data.get("all_identity_pose"))
                tr_str = f"{float(max_tr):.6f}m" if isinstance(max_tr, (int, float)) else "?"
                status_tok = "CONGRUENT" if is_cong else "NOT_CONGRUENT"
                extra_tok = ""
                inertia_ok_for_seam = (
                    (max_diag is None or max_diag <= 1.0)
                    and (max_prod is None or max_prod <= 1e-4)
                )
                if verification_policy in ("strict_extended", "feature_level_strict"):
                    inertia_ok_for_seam = (
                        max_diag is not None and max_diag <= 1.0
                        and max_prod is not None and max_prod <= 1e-4
                    )
                seam_only = (
                    is_cong
                    and all_id
                    and not verified
                    and topo_a[:3] == topo_b[:3]
                    and None not in topo_a[:3]
                    and dv is not None and abs(dv) <= 1.0
                    and da is not None and abs(da) <= 1.0
                    and inertia_ok_for_seam
                )
                if seam_only:
                    extra_tok = " seam_vertex_only_congruent=true"
                    if "verified_criteria=FAIL" in line:
                        line = line.replace("verified_criteria=FAIL", "verified_criteria=PASS_CONGRUENT", 1)
                        verified = True
                reason_tok = f" reason={cc_data['reason']}" if cc_data.get("reason") else ""
                line += (
                    f"\ncongruence: coincidence_transform={status_tok}"
                    f"(matched={matched_b}/{total_b}, max_trans={tr_str}, identity={str(all_id).lower()})"
                    f"{reason_tok}{extra_tok}"
                )
            else:
                cc_err = cc_resp.get("error") or {}
                line += (
                    f"\ncongruence: coincidence_transform=ERROR"
                    f"({cc_err.get('code', 'UNKNOWN')}: {cc_err.get('message', '')})"
                )

    # v0.19.0: Optional feature-level compliance gate (closes BaseBody dumb-solid loophole).
    if want_feature_level:
        _SYSTEM_TYPES = frozenset({
            "OriginProfileFeature", "RefPlane", "ProfileFeature", "3DProfileFeature",
            "HistoryFolder", "SolidBodyFolder", "SurfaceBodyFolder", "MaterialFolder",
            "EnvFolder", "DocFolder", "CommentsFolder", "SensorFolder", "FavoriteFolder",
            "SelectionSetFolder", "DetailCabinet", "NotesAreaFtrFolder", "AmbientLight",
            "DirectionLight", "EqnFolder", "TableFolder", "DesignTableFolder",
            "RefAxis", "CoordSys", "RefPoint", "SurfaceFolder", "Sketch",
            "FeatSurfaceBodyFolder", "FeatSolidBodyFolder", "RefAxisFtrFolder",
            "RefPlaneFtrFolder", "FeatGraphicsBodyFolder", "ProfileFtrFolder", "CurveFtrFolder",
            "AnnotationViewFeat", "NativeConfigurationTableFeature",
            "ConfigCommentsFolder", "ConfigTableFolder", "DesignTableFeature",
            "SketchBitmap", "SketchBlockDef", "SheetMetal", "FlatPattern",
        })
        _DUMB_TYPES = frozenset({"BaseBody", "Imported", "Stock", "StockSolid", "MBimport"})
        feat_resp = _call_raw("analyze_model", {
            "analysis_type": "features",
            "name": "",
            "document": identity_b.get("title") or "",
        })
        feat_items = _analysis_items(feat_resp) if feat_resp.get("status") == "COMPLETED" else []
        feat_objs: list = []
        for item in feat_items:
            try:
                parsed = json.loads(item)
                if isinstance(parsed, dict) and isinstance(parsed.get("features"), list):
                    feat_objs.extend(parsed["features"])
                elif isinstance(parsed, dict) and "type" in parsed:
                    feat_objs.append(parsed)
            except Exception:  # noqa: BLE001
                pass
        has_base_body = False
        parametric_count = 0
        for fo in feat_objs:
            if not isinstance(fo, dict):
                continue
            if fo.get("suppressed") is True:
                continue
            ft = str(fo.get("type") or "")
            if ft in _DUMB_TYPES:
                has_base_body = True
            elif ft and ft not in _SYSTEM_TYPES and not ft.endswith("FtrFolder") and not ft.endswith("BodyFolder"):
                parametric_count += 1
        base_body_only = has_base_body and parametric_count == 0
        comp_warn = " compliance_warning=contains_base_body" if has_base_body else ""
        line += (
            f"\nfeature_tree_summary: total={len(feat_objs)} parametric={parametric_count} "
            f"has_base_body={str(has_base_body).lower()} base_body_only={str(base_body_only).lower()}{comp_warn}"
        )
        if base_body_only:
            for pass_tok in ("verified_criteria=PASS_FEATURE_LEVEL_STRICT",
                             "verified_criteria=PASS_STRICT_EXTENDED",
                             "verified_criteria=PASS_GEOMETRY_EQUIV_ZERO_AREA",
                             "verified_criteria=PASS_GEOMETRY_EQUIVALENT",
                             "verified_criteria=PASS_CONGRUENT",
                             "verified_criteria=PASS_SURFACE_ONLY",
                             "verified_criteria=PASS",
                             "verified_criteria=FAIL"):
                if pass_tok in line:
                    line = line.replace(pass_tok, "verified_criteria=COMPLIANCE_FAIL(base_body_only)", 1)
                    break
    return line


_FACE_POS_TOL = 5e-5   # 50µm — supporting plane offset / point match
_FACE_RAD_TOL = 5e-5   # 50µm — cylinder radius match


def _faces_compatible(fa: dict, fb: dict) -> bool:
    """True if two faces (from analyze_model(faces) JSON) are the SAME SURFACE within tolerance —
    matched by supporting geometry, not by trim/area. Planar → same unit normal (sign-canonicalized)
    AND same signed offset from origin (±50µm). Cylinder → parallel axis AND same radius (±50µm).
    Other → same kind AND representative point within 50µm. This is deliberately looser than the
    <=1% verified gate: a face-DIFF looks for surfaces one part has and the other doesn't, so
    sub-µm/µm parameter drift on a shared surface must PAIR, leaving only true add/drops unmatched."""
    ka, kb = _face_cat(fa), _face_cat(fb)
    if ka != kb:
        return False
    if ka == "plane":
        na, oa = _plane_no(fa)
        nb, ob = _plane_no(fb)
        dot = na[0] * nb[0] + na[1] * nb[1] + na[2] * nb[2]
        return dot > 0.999 and abs(oa - ob) <= _FACE_POS_TOL
    if ka == "cyl":
        aa = [abs(float(x)) for x in fa["axis"]]
        ab = [abs(float(x)) for x in fb["axis"]]
        parallel = sum(x * y for x, y in zip(aa, ab)) > 0.999
        return parallel and abs(float(fa.get("radius", 0)) - float(fb.get("radius", 0))) <= _FACE_RAD_TOL
    # v0.9.12: Analytic torus/cone matching keys (invariant to UV seam representative point).
    if ka == "torus" and all(k in fa and k in fb for k in ("center", "axis", "major_radius", "minor_radius")):
        ca, cb = fa["center"], fb["center"]
        aa, ab = fa["axis"], fb["axis"]
        if (isinstance(ca, list) and isinstance(cb, list) and len(ca) >= 3 and len(cb) >= 3
                and isinstance(aa, list) and isinstance(ab, list) and len(aa) >= 3 and len(ab) >= 3):
            dot = abs(sum(float(x) * float(y) for x, y in zip(aa[:3], ab[:3])))
            cdist = sum((float(x) - float(y)) ** 2 for x, y in zip(ca[:3], cb[:3])) ** 0.5
            r_maj = abs(float(fa["major_radius"]) - float(fb["major_radius"]))
            r_min = abs(float(fa["minor_radius"]) - float(fb["minor_radius"]))
            if dot > 0.999 and cdist <= _FACE_POS_TOL and r_maj <= _FACE_RAD_TOL and r_min <= _FACE_RAD_TOL:
                area_a, area_b = fa.get("area"), fb.get("area")
                if isinstance(area_a, (int, float)) and isinstance(area_b, (int, float)) and area_a > 0:
                    return abs(float(area_a) - float(area_b)) / float(area_a) <= 0.01
                return True
    if ka == "cone" and all(k in fa and k in fb for k in ("origin", "axis", "half_angle")):
        oa, ob = fa["origin"], fb["origin"]
        aa, ab = fa["axis"], fb["axis"]
        if (isinstance(oa, list) and isinstance(ob, list) and len(oa) >= 3 and len(ob) >= 3
                and isinstance(aa, list) and isinstance(ab, list) and len(aa) >= 3 and len(ab) >= 3):
            dot = abs(sum(float(x) * float(y) for x, y in zip(aa[:3], ab[:3])))
            da = abs(float(fa["half_angle"]) - float(fb["half_angle"]))
            if dot > 0.999 and da <= 1e-3:
                # Check coaxiality: perpendicular distance from ob to axis through oa.
                dv = [float(ob[i]) - float(oa[i]) for i in range(3)]
                proj = sum(dv[i] * float(aa[i]) for i in range(3))
                perp = sum((dv[i] - proj * float(aa[i])) ** 2 for i in range(3)) ** 0.5
                if perp <= _FACE_POS_TOL:
                    area_a, area_b = fa.get("area"), fb.get("area")
                    if isinstance(area_a, (int, float)) and isinstance(area_b, (int, float)) and area_a > 0:
                        return abs(float(area_a) - float(area_b)) / float(area_a) <= 0.01
                    return True
    pa, pb = fa.get("point"), fb.get("point")
    if isinstance(pa, list) and isinstance(pb, list) and len(pa) >= 3 and len(pb) >= 3:
        if all(abs(float(x) - float(y)) <= _FACE_POS_TOL for x, y in zip(pa[:3], pb[:3])):
            return True
        # v0.5.3: Torus/sphere/cone surfaces may pick different representative UV points;
        # pair when points are within 2 mm AND areas agree within 1%.
        aa, ab = fa.get("area"), fb.get("area")
        if isinstance(aa, (int, float)) and isinstance(ab, (int, float)) and aa > 0:
            dist = sum((float(x) - float(y)) ** 2 for x, y in zip(pa[:3], pb[:3])) ** 0.5
            if dist <= 2e-3 and abs(float(aa) - float(ab)) / float(aa) <= 0.01:
                return True
    return False


def _face_cat(f: dict) -> str:
    if f.get("planar") and isinstance(f.get("normal"), list) and isinstance(f.get("point"), list):
        return "plane"
    if f.get("kind") == "cylinder" and isinstance(f.get("axis"), list):
        return "cyl"
    return f.get("kind", "surf")


def _plane_no(f: dict):
    """Unit normal (sign-canonicalized so the dominant axis is positive) + signed offset from origin."""
    n = [float(x) for x in f["normal"]]
    p = [float(x) for x in f["point"]]
    offset = n[0] * p[0] + n[1] * p[1] + n[2] * p[2]
    dom = max(range(3), key=lambda i: abs(n[i]))
    if n[dom] < 0:
        n = [-x for x in n]
        offset = -offset
    return n, offset


def _diff_faces(faces_a: list, faces_b: list):
    """Greedy tolerance set-difference of two face lists. Returns (missing, extra): missing = faces
    in A that pair with no face in B; extra = faces in B that pair with none in A. Same-surface faces
    pair through sub-µm/µm parameter drift (_faces_compatible), so only genuine add/drops remain."""
    used_b = [False] * len(faces_b)
    missing = []
    for fa in faces_a:
        hit = -1
        for j, fb in enumerate(faces_b):
            if not used_b[j] and _faces_compatible(fa, fb):
                hit = j
                break
        if hit >= 0:
            used_b[hit] = True
        else:
            missing.append(fa)
    extra = [fb for j, fb in enumerate(faces_b) if not used_b[j]]
    return missing, extra


def _face_desc(f: dict) -> str:
    """Compact human description of a face for the diff report."""
    i = f.get("i")
    if f.get("planar"):
        n = f.get("normal")
        area = f.get("area")
        nstr = ("[" + ",".join(format(float(x), ".3g") for x in n) + "]") if isinstance(n, list) else "?"
        return f"i={i} plane n={nstr} area={format(float(area), '.4g') if isinstance(area, (int, float)) else '?'}"
    if f.get("kind") == "cylinder":
        return f"i={i} cyl r={format(float(f.get('radius', 0)), '.4g')}"
    return f"i={i} {f.get('kind', 'surf')}"


# ---------------------------------------------------------------------------
# Tool: compare_assemblies  (adapter-only — the assembly round-trip verifier, ADR-047 B4)
# ---------------------------------------------------------------------------
_ASM_DEFAULT_CONFIG_ALIASES = frozenset({
    "default", "默认", "по умолчанию",
    "varsayılan", "varsayilan", "standard",
    "par défaut", "par defaut", "既定",
    "predeterminado", "predeterminada", "기본값", "predefinito",
})


def _normalize_asm_config(cfg: str) -> str:
    s = (cfg or "").strip()
    if s.casefold() in _ASM_DEFAULT_CONFIG_ALIASES:
        return "<default>"
    return s.casefold()


def _pose_delta(ta, tb):
    if not (isinstance(ta, list) and isinstance(tb, list) and len(ta) >= 12 and len(tb) >= 12):
        return None
    rot = max(abs(float(ta[i]) - float(tb[i])) for i in range(9))
    pos = max(abs(float(ta[i]) - float(tb[i])) for i in range(9, 12))
    return rot, pos


@mcp.tool(structured_output=False)
def compare_assemblies(
    doc_a: str,
    doc_b: str,
    name_map_json: str = "",
    pos_tol_m: float = 1e-6,
    rot_tol_rad: float = 1e-6,
    mate_detail: Literal["summary", "full"] = "summary",
    verification_policy: Literal["strict", "pose_relaxed"] = "strict",
    flat_components: bool = False,
) -> str:
    """Objectively diff two ASSEMBLY documents against the RATIFIED verified criteria
    (ADR-047): component set EXACT (source file + config + instance counts) AND every
    component transform within tolerance (default position <= 1µm, rotation <= 1e-6; configurable via
    pos_tol_m / rot_tol_rad) AND mate count + types match AND mass properties within V1 thresholds
    (|dV| <= 1%, |dA| <= 1%).

    doc_a / doc_b: EITHER an absolute .SLDASM path OR the TITLE of an already-open document
        (e.g. 'Assem2' for an unsaved rebuild). doc_a is the REFERENCE (the original). Both
        references are read back; same-title ambiguity and resolved A==B fail closed, never PASS.
        The result reports each resolved title, full path when saved, and file-hash prefix.
    name_map_json (optional): JSON object mapping rebuilt component basenames to source
        basenames (e.g. '{"r1_shaft.sldprt":"shaft.sldprt"}'), or '{"strip_prefix":"R1_"}' /
        '{"strip_suffix":"_rebuild"}' (v0.18.4) when rebuilt parts carry a uniform prefix or stem suffix.
    pos_tol_m / rot_tol_rad (optional, v0.9.13): configurable position (meters, default 1e-6) and
        rotation (radians, default 1e-6) tolerances for component transform checks.
    mate_detail (optional, v0.9.13): 'summary' (default) or 'full' (pairs mates between A and B and
        reports alignment match count, max distance/angle value delta, and entity-kind mismatches).
    verification_policy (optional, v0.9.17): 'strict' (default — requires mates to match too) or
        'pose_relaxed' (returns verified_criteria=POSE_VERIFIED_RELAXED when component set, poses,
        and mass properties all match even if mate count/types differ).
    Output also includes fixed_state (A=<n>fixed/<m>float B=<n>fixed/<m>float) so pose-locked
    rebuilds are clearly distinguished from floating-DOF equivalents.

    Multiple instances of the same component are paired by nearest pose (order-independent);
    locale default configurations ('Default' / '默认' / 'По умолчанию' / 'Varsayılan' etc.) are treated as equivalent.
    The verdict is a REPORT; writing ir.verification into the artifact stays the caller's job."""
    def _read(ref: dict, label: str):
        identity = _read_compare_identity(ref, label, skip_open_if_active=True)
        comp_mode = "components_flat" if flat_components else "components"
        comps = json.loads(_analysis_items(_call_raw("analyze_assembly", {"analysis_type": comp_mode}))[0])
        mates = json.loads(_analysis_items(_call_raw("analyze_assembly", {"analysis_type": "mates"}))[0])
        mass = _kv_dict(_analysis_items(_call_raw("analyze_model", {"analysis_type": "mass_properties", "name": ""})))
        return comps.get("components", []), mates.get("mates", []), mass, identity

    name_map: dict = {}
    strip_prefix = ""
    strip_suffix = ""
    strip_suffix_a = ""
    strip_suffix_b = ""
    apply_to = "b"
    if name_map_json and name_map_json.strip():
        try:
            raw_map = json.loads(name_map_json)
            if not isinstance(raw_map, dict):
                _fail("FAILED | INVALID_PARAMETER | name_map_json must be a JSON object")
            strip_prefix = str(raw_map.get("strip_prefix") or "")
            strip_suffix = str(raw_map.get("strip_suffix") or "")
            strip_suffix_a = str(raw_map.get("strip_suffix_a") or "")
            strip_suffix_b = str(raw_map.get("strip_suffix_b") or "")
            apply_to = str(raw_map.get("apply_to") or "b").strip().lower()
            name_map = {
                str(k).strip().lower(): str(v).strip().lower()
                for k, v in raw_map.items()
                if k not in ("strip_prefix", "strip_suffix", "strip_suffix_a", "strip_suffix_b", "apply_to") and isinstance(v, str)
            }
        except Exception as ex:
            _fail(f"FAILED | INVALID_PARAMETER | name_map_json is invalid JSON: {ex}")

    try:
        ref_a, ref_b = _compare_references(doc_a, doc_b, allow_same_stem_paths=True)
        sequential_same_stem = bool(ref_a.get("same_stem_sequential"))
        comps_a, mates_a, mass_a, identity_a = _read(ref_a, "A")
        if sequential_same_stem:
            close_resp = _call_raw("close_document", {"document": identity_a["title"], "save": False})
            if close_resp.get("status") != "COMPLETED":
                err = close_resp.get("error") or {}
                raise RuntimeError(
                    f"DOC_A_CLOSE_FAILED | could not close '{identity_a['title']}' before opening same-stem B | "
                    f"{err.get('code')}: {err.get('message')}")
        comps_b, mates_b, mass_b, identity_b = _read(ref_b, "B")
        _assert_distinct_compare_documents(identity_a, identity_b, allow_same_stem_paths=sequential_same_stem)
    except (RuntimeError, ValueError, IndexError) as ex:
        _fail(f"FAILED | {ex}")

    def _norm_base(path_val: str, is_b: bool) -> str:
        base = os.path.basename(path_val or "").lower()
        if is_b:
            if base in name_map:
                base = name_map[base]
            else:
                if strip_prefix and base.startswith(strip_prefix.lower()):
                    base = base[len(strip_prefix):]
                sfx = strip_suffix_b or (strip_suffix if apply_to in ("b", "both") else "")
                if sfx:
                    stem, ext = os.path.splitext(base)
                    if stem.endswith(sfx.lower()):
                        base = stem[:-len(sfx)] + ext
        else:
            sfx_a = strip_suffix_a or (strip_suffix if apply_to in ("a", "both") else "")
            if sfx_a:
                stem, ext = os.path.splitext(base)
                if stem.endswith(sfx_a.lower()):
                    base = stem[:-len(sfx_a)] + ext
        return base

    def _group(comps, is_b: bool):
        groups: dict = {}
        for c in comps:
            key = (_norm_base(c.get("path") or "", is_b), _normalize_asm_config(c.get("config") or ""))
            groups.setdefault(key, []).append(c)
        return groups

    groups_a = _group(comps_a, False)
    groups_b = _group(comps_b, True)
    set_exact = (
        set(groups_a.keys()) == set(groups_b.keys())
        and all(len(groups_a[k]) == len(groups_b[k]) for k in groups_a)
    )

    # Transform comparison over nearest-pose paired instances within each (basename, config) group.
    max_rot = max_pos = 0.0
    mismatch_pairs = []
    transforms_ok = set_exact
    if set_exact:
        for k in sorted(groups_a.keys()):
            ga = groups_a[k]
            gb = groups_b[k]
            used_b = [False] * len(gb)
            # Build all candidate pairs sorted by pose cost (translation + 0.1 * rotation)
            # so closest instances always claim each other first regardless of tree order.
            candidates = []
            valid_all = True
            for i, ca in enumerate(ga):
                for j, cb in enumerate(gb):
                    delta = _pose_delta(ca.get("transform"), cb.get("transform"))
                    if delta is None:
                        valid_all = False
                        break
                    rot, pos = delta
                    candidates.append((pos + 0.1 * rot, rot, pos, i, j))
                if not valid_all:
                    break
            if not valid_all:
                transforms_ok = False
                break
            candidates.sort(key=lambda item: item[0])
            used_a = [False] * len(ga)
            paired = 0
            for _cost, rot, pos, i, j in candidates:
                if used_a[i] or used_b[j]:
                    continue
                used_a[i] = True
                used_b[j] = True
                paired += 1
                max_rot = max(max_rot, rot)
                max_pos = max(max_pos, pos)
                if rot > rot_tol_rad or pos > pos_tol_m:
                    mismatch_pairs.append((pos, rot, ga[i].get("name") or f"A[{i}]", gb[j].get("name") or f"B[{j}]"))
                if paired == len(ga):
                    break
            if paired != len(ga):
                transforms_ok = False
                break
        transforms_ok = transforms_ok and max_rot <= rot_tol_rad and max_pos <= pos_tol_m

    types_a = sorted(m.get("type") or "" for m in mates_a)
    types_b = sorted(m.get("type") or "" for m in mates_b)
    mates_ok = len(mates_a) == len(mates_b) and types_a == types_b

    mate_detail_line = ""
    if mate_detail == "full":
        def _mate_sig(m: dict):
            ents = m.get("entities") or []
            kinds = tuple(sorted(str(e.get("kind") or "") for e in ents if isinstance(e, dict)))
            return (str(m.get("type") or ""), str(m.get("alignment") or ""), kinds)

        used_mb = [False] * len(mates_b)
        exact_sig = 0
        align_match = 0
        kind_mismatch = 0
        max_val_diff = 0.0
        for ma in mates_a:
            sa = _mate_sig(ma)
            best_j = None
            best_score = -1
            for j, mb in enumerate(mates_b):
                if used_mb[j]:
                    continue
                if (mb.get("type") or "") != (ma.get("type") or ""):
                    continue
                sb = _mate_sig(mb)
                score = 2 if sa == sb else (1 if sa[1] == sb[1] else 0)
                if score > best_score:
                    best_score = score
                    best_j = j
                    if score == 2:
                        break
            if best_j is not None:
                used_mb[best_j] = True
                mb = mates_b[best_j]
                sb = _mate_sig(mb)
                if sa == sb:
                    exact_sig += 1
                if sa[1] == sb[1]:
                    align_match += 1
                if sa[2] != sb[2]:
                    kind_mismatch += 1
                va, vb = ma.get("value"), mb.get("value")
                if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                    max_val_diff = max(max_val_diff, abs(float(vb) - float(va)))
        mate_detail_line = (
            f"\nmate_detail: paired={sum(used_mb)}/{len(mates_a)} "
            f"exact_type_align_kind={exact_sig} align_match={align_match} "
            f"entity_kind_mismatch={kind_mismatch} max_val_diff={max_val_diff:.3g}"
        )

    def _delta_pct(a, b):
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or a == 0:
            return None
        return (b - a) / a * 100.0

    dv = _delta_pct(mass_a.get("volume"), mass_b.get("volume"))
    da = _delta_pct(mass_a.get("surface_area"), mass_b.get("surface_area"))
    mass_ok = dv is not None and da is not None and abs(dv) <= 1.0 and abs(da) <= 1.0

    verified = set_exact and transforms_ok and mates_ok and mass_ok
    if verified:
        verdict_label = "PASS"
    elif verification_policy == "pose_relaxed" and set_exact and transforms_ok and mass_ok:
        verdict_label = "POSE_VERIFIED_RELAXED"
    else:
        verdict_label = "FAIL"
    fmt = lambda v, spec=".6g": ("?" if v is None else format(v, spec))  # noqa: E731
    tf_summary = (
        f"transforms max_rot={fmt(max_rot, '.3g')} max_pos={fmt(max_pos, '.3g')} m {'OK' if transforms_ok else 'FAIL'}"
        if set_exact
        else "transforms=SKIPPED (component set differs)"
    )
    mismatch_line = ""
    if not set_exact:
        only_a = sorted(f"{k[0]}({len(groups_a[k])})" for k in set(groups_a) - set(groups_b))
        only_b = sorted(f"{k[0]}({len(groups_b[k])})" for k in set(groups_b) - set(groups_a))
        cnt_diff = sorted(
            f"{k[0]}(A={len(groups_a[k])},B={len(groups_b[k])})"
            for k in (set(groups_a) & set(groups_b))
            if len(groups_a[k]) != len(groups_b[k])
        )
        parts_diff = []
        if only_a:
            parts_diff.append("only_in_A=" + ",".join(only_a[:12]))
        if only_b:
            parts_diff.append("only_in_B=" + ",".join(only_b[:12]))
        if cnt_diff:
            parts_diff.append("count_diff=" + ",".join(cnt_diff[:12]))
        if parts_diff:
            mismatch_line = "\nset_diff: " + " | ".join(parts_diff)
    elif mismatch_pairs:
        mismatch_pairs.sort(key=lambda x: (x[0], x[1]), reverse=True)
        top_str = "; ".join(f"{na}<->{nb}(dpos={pos:.6g}m,drot={rot:.3g})" for pos, rot, na, nb in mismatch_pairs[:5])
        mismatch_line = f"\nmismatch_top: {top_str}"
    fixed_a = sum(1 for c in comps_a if c.get("fixed"))
    fixed_b = sum(1 for c in comps_b if c.get("fixed"))
    fixed_flag = "" if (fixed_a == fixed_b and len(comps_a) == len(comps_b)) else " [fixed_state_differs]"
    fixed_line = f"\nfixed_state: A={fixed_a}fixed/{len(comps_a) - fixed_a}float B={fixed_b}fixed/{len(comps_b) - fixed_b}float{fixed_flag}"
    return (f"COMPLETED | verified_criteria={verdict_label} | "
            f"components A={len(comps_a)} B={len(comps_b)} set={'EXACT' if set_exact else 'DIFFER'} | "
            f"{tf_summary} | "
            f"mates A={len(mates_a)} B={len(mates_b)} types={'MATCH' if types_a == types_b else 'DIFFER'} | "
            f"volume dV={fmt(dv, '.4f')}% area dA={fmt(da, '.4f')}% | reference=A ({doc_a})\n"
            f"documents: {_compare_document_evidence(identity_a, identity_b)}{fixed_line}{mismatch_line}{mate_detail_line}")


def _load_validation_engine():
    planner_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner"))
    if planner_dir not in sys.path:
        sys.path.insert(0, planner_dir)
    from validation import engine as validation_engine
    return validation_engine


def _baseline_to_validation_spec(baseline: dict) -> dict:
    """S6 (v0.17.0): Convert a crosscad-package/1 baseline.json or verification_baseline.json
    into a Mode B validation spec dict (no source .SLDPRT required)."""
    expected = {}
    topo = baseline.get("topology") or {}
    for k in ("bodies", "faces", "edges", "vertices"):
        if isinstance(topo.get(k), int):
            expected[k] = topo[k]
    if "bodies" not in expected and isinstance(baseline.get("solid_body_count"), int):
        expected["bodies"] = baseline["solid_body_count"]
    if "faces" not in expected and isinstance(baseline.get("face_count"), int):
        expected["faces"] = baseline["face_count"]

    mp = baseline.get("mass_properties") or {}
    vol = mp.get("volume_m3") if mp.get("volume_m3") is not None else baseline.get("volume_m3")
    area = mp.get("surface_area_m2") if mp.get("surface_area_m2") is not None else (
        baseline.get("surface_area_m2") if baseline.get("surface_area_m2") is not None else baseline.get("area_m2")
    )
    if isinstance(vol, (int, float)):
        expected["volume_m3"] = float(vol)
    if isinstance(area, (int, float)):
        expected["surface_area_m2"] = float(area)

    cg_raw = mp.get("center_of_mass_m") or baseline.get("center_of_mass_m")
    if isinstance(cg_raw, list) and len(cg_raw) >= 3:
        expected["cg"] = {"x": float(cg_raw[0]), "y": float(cg_raw[1]), "z": float(cg_raw[2])}
    elif isinstance(cg_raw, dict) and all(k in cg_raw for k in ("x", "y", "z")):
        expected["cg"] = {"x": float(cg_raw["x"]), "y": float(cg_raw["y"]), "z": float(cg_raw["z"])}

    bb = baseline.get("bbox_meters") or baseline.get("tight_bbox_m") or {}
    bmin = bb.get("min")
    bmax = bb.get("max")
    if isinstance(bmin, list) and len(bmin) >= 3 and isinstance(bmax, list) and len(bmax) >= 3:
        expected["bounding_box"] = {
            "min_x": float(bmin[0]), "min_y": float(bmin[1]), "min_z": float(bmin[2]),
            "max_x": float(bmax[0]), "max_y": float(bmax[1]), "max_z": float(bmax[2]),
            "dx": float(bmax[0]) - float(bmin[0]),
            "dy": float(bmax[1]) - float(bmin[1]),
            "dz": float(bmax[2]) - float(bmin[2]),
        }

    th = baseline.get("acceptance_thresholds") or {}
    tols = {
        "volume_rel": float(th.get("volume_rel_diff_max", 0.01)),
        "area_rel": float(th.get("area_rel_diff_max", 0.01)),
        "cg_m": float(th.get("cg_m_max", 1e-4)),
        "bbox_m": float(th.get("bbox_m_max", 1e-4)),
    }
    return {
        "policy_version": "crosscad-baseline/1.0",
        "expected": expected,
        "tolerances": tols,
        "_baseline_raw": baseline,
    }


def _principal_inertia_3x3(
    ixx: float, iyy: float, izz: float,
    ixy: float = 0.0, ixz: float = 0.0, iyz: float = 0.0,
    sign_mode: str = "solidworks_engineering",
) -> tuple[list[float], list[list[float]]]:
    """S6 (v0.17.2): Pure-Python Jacobi eigensolver for a 3x3 symmetric inertia tensor.

    Returns (sorted_moments [I1 <= I2 <= I3], unit_eigenvectors [v1, v2, v3]).
    In SolidWorks engineering convention, products of inertia are reported as positive
    integrals (+∫xy dm), so the tensor off-diagonals are (-Ixy, -Ixz, -Iyz).
    """
    s = -1.0 if sign_mode == "solidworks_engineering" else 1.0
    a = [
        [float(ixx), s * float(ixy), s * float(ixz)],
        [s * float(ixy), float(iyy), s * float(iyz)],
        [s * float(ixz), s * float(iyz), float(izz)],
    ]
    v = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    for _ in range(40):
        # Find largest off-diagonal element
        p, q, max_off = 0, 1, abs(a[0][1])
        if abs(a[0][2]) > max_off:
            p, q, max_off = 0, 2, abs(a[0][2])
        if abs(a[1][2]) > max_off:
            p, q, max_off = 1, 2, abs(a[1][2])
        if max_off < 1e-18:
            break
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        tau = (aqq - app) / (2.0 * apq)
        t = (1.0 / (abs(tau) + math.sqrt(1.0 + tau * tau))) * (1.0 if tau >= 0 else -1.0)
        c = 1.0 / math.sqrt(1.0 + t * t)
        sn = t * c
        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = a[q][p] = 0.0
        r = 3 - p - q
        arp, arq = a[r][p], a[r][q]
        a[r][p] = a[p][r] = c * arp - sn * arq
        a[r][q] = a[q][r] = sn * arp + c * arq
        for k in range(3):
            vkp, vkq = v[k][p], v[k][q]
            v[k][p] = c * vkp - sn * vkq
            v[k][q] = sn * vkp + c * vkq
    pairs = sorted(
        [(a[i][i], [v[0][i], v[1][i], v[2][i]]) for i in range(3)],
        key=lambda item: item[0],
    )
    moments = [p[0] for p in pairs]
    axes = []
    for _, vec in pairs:
        nrm = math.sqrt(vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2]) or 1.0
        axes.append([vec[0] / nrm, vec[1] / nrm, vec[2] / nrm])
    return moments, axes


def _evaluate_crosscad_tier(baseline: dict, report: dict, mass_kv: dict, bodies_data: dict | None) -> tuple[str, dict]:
    """S6 (v0.17.0 / v0.17.2): Compute 4-tier Cross-CAD verdict (strict_topology_pass /
    geometry_equivalent / approximated_geometry / failed) including COM inertia, principal
    moments/axes (§8.2), and per-body volume checks."""
    th = baseline.get("acceptance_thresholds") or {}
    diag_tol = float(th.get("inertia_diag_rel_diff_max", 0.01))
    prod_tol = float(th.get("inertia_prod_abs_diff_max", 1e-4))
    pmom_tol = float(th.get("principal_moments_rel_diff_max", diag_tol))
    paxis_deg_tol = float(th.get("principal_axis_angle_deg_max", 0.5))
    body_tol = float(th.get("per_body_volume_rel_diff_max", 0.01))

    extra: dict = {
        "inertia_diag_ok": True,
        "inertia_prod_ok": True,
        "principal_moments_ok": True,
        "principal_axes_ok": True,
        "body_volumes_ok": True,
    }
    mp = baseline.get("mass_properties") or {}
    exp_in = mp.get("inertia_com_kg_m2") or baseline.get("inertia_com_kg_m2") or {}
    if exp_in:
        max_diag = 0.0
        for k in ("Ixx", "Iyy", "Izz"):
            ev = exp_in.get(k)
            av = mass_kv.get(k)
            if isinstance(ev, (int, float)) and abs(ev) > 1e-12:
                if not isinstance(av, (int, float)):
                    extra["inertia_diag_ok"] = False
                else:
                    rel = abs(av - ev) / abs(ev)
                    max_diag = max(max_diag, rel)
                    if rel > diag_tol:
                        extra["inertia_diag_ok"] = False
        extra["max_inertia_diag_rel"] = round(max_diag, 6)
        max_prod = 0.0
        for k in ("Ixy", "Ixz", "Iyz"):
            ev = exp_in.get(k)
            av = mass_kv.get(k)
            if isinstance(ev, (int, float)):
                if not isinstance(av, (int, float)):
                    extra["inertia_prod_ok"] = False
                else:
                    diff = abs(av - ev)
                    max_prod = max(max_prod, diff)
                    if diff > prod_tol:
                        extra["inertia_prod_ok"] = False
        extra["max_inertia_prod_abs"] = max_prod

        # v0.17.2 (S6-4 / §8.2): Principal moments & principal axes angle comparison
        if all(isinstance(exp_in.get(k), (int, float)) for k in ("Ixx", "Iyy", "Izz")) and all(
            isinstance(mass_kv.get(k), (int, float)) for k in ("Ixx", "Iyy", "Izz")
        ):
            sign_mode = str(exp_in.get("inertia_product_sign") or "solidworks_engineering")
            exp_m, exp_ax = _principal_inertia_3x3(
                exp_in["Ixx"], exp_in["Iyy"], exp_in["Izz"],
                exp_in.get("Ixy", 0.0), exp_in.get("Ixz", 0.0), exp_in.get("Iyz", 0.0),
                sign_mode=sign_mode,
            )
            act_m, act_ax = _principal_inertia_3x3(
                mass_kv["Ixx"], mass_kv["Iyy"], mass_kv["Izz"],
                mass_kv.get("Ixy", 0.0), mass_kv.get("Ixz", 0.0), mass_kv.get("Iyz", 0.0),
                sign_mode="solidworks_engineering",
            )
            max_pm = 0.0
            for em, am in zip(exp_m, act_m):
                if abs(em) > 1e-12:
                    rel = abs(am - em) / abs(em)
                    max_pm = max(max_pm, rel)
                    if rel > pmom_tol:
                        extra["principal_moments_ok"] = False
            extra["max_principal_moment_rel"] = round(max_pm, 6)
            max_ang = 0.0
            for i in range(3):
                # §8.2: skip axis comparison when principal moments are nearly equal (degenerate)
                degenerate = any(
                    abs(exp_m[i] - exp_m[j]) / max(abs(exp_m[i]), abs(exp_m[j]), 1e-12) <= 1e-2
                    for j in range(3) if j != i
                )
                if degenerate:
                    continue
                dot = abs(sum(exp_ax[i][c] * act_ax[i][c] for c in range(3)))
                ang_deg = math.degrees(math.acos(min(1.0, max(0.0, dot))))
                max_ang = max(max_ang, ang_deg)
                if ang_deg > paxis_deg_tol:
                    extra["principal_axes_ok"] = False
            extra["max_principal_axis_angle_deg"] = round(max_ang, 6)

    exp_bvols = baseline.get("per_body_volumes_m3_sorted")
    if isinstance(exp_bvols, list) and exp_bvols and isinstance(bodies_data, dict):
        act_bvols = sorted(
            float(b.get("volume", 0.0)) for b in (bodies_data.get("bodies") or [])
            if isinstance(b.get("volume"), (int, float))
        )
        if len(act_bvols) != len(exp_bvols):
            extra["body_volumes_ok"] = False
        else:
            max_bv = 0.0
            for ev, av in zip(sorted(float(v) for v in exp_bvols), act_bvols):
                rel = abs(av - ev) / max(abs(ev), 1e-15)
                max_bv = max(max_bv, rel)
                if rel > body_tol:
                    extra["body_volumes_ok"] = False
            extra["max_body_vol_rel"] = round(max_bv, 6)

    # v0.20.1 (BUG-SW-P3-2): validation.engine emits metric names with the "topology." prefix
    # (e.g. "topology.faces"). Accept bare names too so legacy/external callers remain compatible.
    topo_metrics = {
        "topology.bodies", "topology.faces", "topology.edges", "topology.vertices",
        "bodies", "faces", "edges", "vertices",
    }
    non_topo_fail = any(m["status"] == "FAIL" and m["metric"] not in topo_metrics for m in report.get("metrics", []))
    topo_fail = any(m["status"] == "FAIL" and m["metric"] in topo_metrics for m in report.get("metrics", []))
    any_unknown = any(m["status"] == "UNKNOWN" for m in report.get("metrics", []))
    extra_ok = (
        extra["inertia_diag_ok"]
        and extra["inertia_prod_ok"]
        and extra["principal_moments_ok"]
        and extra["principal_axes_ok"]
        and extra["body_volumes_ok"]
    )
    if non_topo_fail or any_unknown or not extra_ok:
        return "failed", extra
    if not topo_fail:
        return "strict_topology_pass", extra
    if baseline.get("approximated") is True:
        return "approximated_geometry", extra
    return "geometry_equivalent", extra


@mcp.tool(structured_output=False)
def validate_part_reconstruction(
    source_artifact_path: str = "",
    target_doc: str = "",
    spec_json: str = "",
    verify_source_file: bool = True,
    report_path: str = "",
    baseline_path: str = "",
) -> str:
    """Run independent dual-mode validation on a live SolidWorks part document (PASS / FAIL / UNKNOWN).

    Mode A (roundtrip): pass `source_artifact_path` (an existing *.analysis.json from save_analysis)
        and leave `spec_json` and `baseline_path` empty.
    Mode B (external spec / crosscad baseline): pass `spec_json` OR `baseline_path` (path to a
        `verification_baseline.json` / `crosscad-package/1` `*.baseline.json` — zero source `.SLDPRT`
        required). Evaluates topology, volume, area, CG, per-axis bbox, inertia, per-body volumes,
        and 4-tier `crosscad_verdict` (strict_topology_pass / geometry_equivalent / approximated_geometry / failed).
    Optional `report_path`: atomically saves the full structured JSON validation report to disk.
    Never coerces missing readings to 0 or PASS; FAIL is never hidden by UNKNOWN."""
    has_artifact = bool(source_artifact_path and source_artifact_path.strip())
    has_spec = bool(spec_json and spec_json.strip())
    has_baseline = bool(baseline_path and baseline_path.strip())
    if sum((has_artifact, has_spec, has_baseline)) != 1:
        _fail("FAILED | INVALID_PARAMETER | provide exactly one of source_artifact_path (Mode A), spec_json (Mode B), or baseline_path (Mode B external baseline)")

    try:
        vengine = _load_validation_engine()
    except Exception as ex:
        _fail(f"FAILED | VALIDATION_ENGINE_UNAVAILABLE | {type(ex).__name__}: {ex}")

    source_artifact = None
    spec_obj = None
    baseline_raw = None
    if has_artifact:
        art_path = os.path.abspath(source_artifact_path)
        if not os.path.isfile(art_path):
            _fail(f"FAILED | ARTIFACT_NOT_FOUND | {art_path}")
        try:
            with open(art_path, "r", encoding="utf-8-sig") as fh:
                source_artifact = json.load(fh)
        except (OSError, ValueError) as ex:
            _fail(f"FAILED | ARTIFACT_UNREADABLE | {ex}")
    elif has_baseline:
        b_path = os.path.abspath(baseline_path)
        if not os.path.isfile(b_path):
            _fail(f"FAILED | BASELINE_NOT_FOUND | {b_path}")
        try:
            with open(b_path, "r", encoding="utf-8-sig") as fh:
                baseline_raw = json.load(fh)
        except (OSError, ValueError) as ex:
            _fail(f"FAILED | BASELINE_UNREADABLE | {ex}")
        if not isinstance(baseline_raw, dict):
            _fail("FAILED | INVALID_BASELINE | baseline_path root must be a JSON object")
        spec_obj = _baseline_to_validation_spec(baseline_raw)
    else:
        try:
            spec_obj = json.loads(spec_json)
        except Exception as ex:
            _fail(f"FAILED | INVALID_JSON | {ex}")
        if not isinstance(spec_obj, dict):
            _fail("FAILED | INVALID_SPEC | spec_json root must be a JSON object")

    try:
        if target_doc and target_doc.strip():
            ref = _compare_reference(target_doc, "TARGET")
            _read_compare_identity(ref, "TARGET")
        verify_resp = _call_raw("verify_state", {})
        if verify_resp.get("status") != "COMPLETED":
            err = verify_resp.get("error") or {}
            raise RuntimeError(f"VERIFY_STATE_FAILED | {err.get('code')}: {err.get('message')}")
        geo_resp = _call_raw("analyze_model", {"analysis_type": "geometry", "name": ""})
        mass_resp = _call_raw("analyze_model", {"analysis_type": "mass_properties", "name": ""})
        feat_resp = _call_raw("analyze_model", {"analysis_type": "features", "name": ""})
        geo_kv = _kv_dict(_analysis_items(geo_resp))
        mass_kv = _kv_dict(_analysis_items(mass_resp))
        feat_items = _analysis_items(feat_resp)
        features_payload = json.loads(feat_items[0]) if feat_items else None
    except (RuntimeError, ValueError, TypeError) as ex:
        _fail(f"FAILED | READBACK_FAILED | {ex}")

    vs_state = verify_resp.get("cadState") or {}
    bbox_keys = ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z", "dx", "dy", "dz")
    if all(isinstance(geo_kv.get(f"bbox_{k}"), (int, float)) for k in bbox_keys):
        geo_kv["bounding_box"] = {k: geo_kv[f"bbox_{k}"] for k in bbox_keys}

    def _op_entry(resp: dict) -> dict:
        return {
            "operation_id": resp.get("operationId"),
            "state_version": resp.get("stateVersion"),
            "server_instance": resp.get("server_instance"),
        }

    actual_evidence = {
        "server_instance": verify_resp.get("server_instance"),
        "solidworks_version": vs_state.get("solidworks_version"),
        "document": {
            "title": vs_state.get("activeDocument"),
            "path": vs_state.get("activeDocumentPath"),
            "configuration": vs_state.get("activeConfiguration"),
            "is_dirty": vs_state.get("is_dirty"),
            "update_stamp": vs_state.get("update_stamp"),
        },
        "operations": {
            "verify_state": _op_entry(verify_resp),
            "geometry": _op_entry(geo_resp),
            "mass_properties": _op_entry(mass_resp),
            "features": _op_entry(feat_resp),
        },
        "geometry": geo_kv,
        "mass_properties": {
            "volume_m3": mass_kv.get("volume"),
            "surface_area_m2": mass_kv.get("surface_area"),
            "cg": {"x": mass_kv.get("cx"), "y": mass_kv.get("cy"), "z": mass_kv.get("cz")},
        },
        "features": features_payload,
    }

    bodies_data = None
    if has_baseline:
        try:
            b_resp = _call_raw("analyze_model", {"analysis_type": "bodies", "name": ""})
            b_items = _analysis_items(b_resp)
            bodies_data = json.loads(b_items[0]) if b_items else None
        except Exception:
            bodies_data = None

    if has_artifact:
        report = vengine.validate_roundtrip_evidence(
            source_artifact, actual_evidence, verify_source_file=verify_source_file,
        )
    else:
        report = vengine.validate_against_spec(spec_obj, actual_evidence)

    crosscad_note = ""
    if baseline_raw is not None:
        tier, extra_checks = _evaluate_crosscad_tier(baseline_raw, report, mass_kv, bodies_data)
        report["crosscad_verdict"] = tier
        report["crosscad_extra_checks"] = extra_checks
        crosscad_note = f" | crosscad_verdict={tier}"

    saved_note = ""
    if report_path and report_path.strip():
        out_path = os.path.abspath(report_path)
        try:
            atomic_write_text(out_path, json.dumps(report, ensure_ascii=False, indent=2))
            saved_note = f" | report={out_path}"
        except OSError as ex:
            _fail(f"FAILED | REPORT_WRITE_FAILED | {ex}")

    counts = report["summary"]["counts"]
    failed_names = [m["metric"] for m in report["metrics"] if m["status"] == "FAIL"]
    unknown_names = [m["metric"] for m in report["metrics"] if m["status"] == "UNKNOWN"]
    return (
        f"COMPLETED | mode={report['mode']} | verdict={report['verdict']}{crosscad_note} | "
        f"policy={report['policy_version']} | "
        f"pass={counts['PASS']} fail={counts['FAIL']} unknown={counts['UNKNOWN']} | "
        f"failed={failed_names} | unknown_metrics={unknown_names}{saved_note}"
    )


def _load_json_or_file(raw_or_path: str, param_name: str):
    """Parse *raw_or_path* as JSON text, or load it from disk if it points to an existing file."""
    text = (raw_or_path or "").strip()
    if not text:
        _fail(f"FAILED | INVALID_PARAMETER | {param_name} must not be empty")
    if not text.startswith(("{", "[")) and os.path.isfile(text):
        try:
            with open(text, "r", encoding="utf-8-sig") as fh:
                return json.load(fh)
        except (OSError, ValueError) as ex:
            _fail(f"FAILED | FILE_UNREADABLE | {param_name} ({text}): {ex}")
    try:
        return json.loads(text)
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | INVALID_JSON | {param_name}: {ex}")


@mcp.tool(structured_output=False)
def capture_reference_evidence(evidence_path: str = "", include_curved: bool = False) -> str:
    """Capture complete face/edge durable reference evidence from the active PART.

    Read-only (does not bump state_version). Verifies single-body scope including hidden bodies,
    collects owner features, adjacency pairs, raw coverage, and full state/snapshot binding for
    build_reference_request / resolve_durable_reference and reference_guard_json pre-write checks.

    Returns a directly `json.loads`-parseable JSON string:
      - `include_curved=False` (default): `r8-evidence/1` (planar faces & linear edges).
      - `include_curved=True` (Stage S4): `r9-evidence/1` (adds cylinder faces, B-Spline/freeform
        faces with 3x3 UV point/normal samples, and seam-angle-invariant circle edges).
    Note: the active SolidWorks PART must be saved to disk so `binding.path` and `source_sha256`
    are populated before passing evidence to build_reference_request / resolve_durable_reference.

    evidence_path: optional file path to atomically save the captured JSON evidence for reuse.
    include_curved: set True for Stage S4 `r9-evidence/1` curved face/edge fingerprints."""
    params = {"include_curved": True} if include_curved else {}
    resp = _call_raw("capture_reference_evidence", params)
    if resp.get("status") != "COMPLETED":
        err = resp.get("error") or {}
        _fail(f"FAILED | REFERENCE_READ_FAILED | {err.get('code')}: {err.get('message')}")
    items = _analysis_items(resp)
    if not items:
        _fail("FAILED | PAYLOAD_UNPARSEABLE | capture_reference_evidence returned empty payload")
    try:
        payload_obj = json.loads(items[0])
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | PAYLOAD_UNPARSEABLE | {ex}")
    if not isinstance(payload_obj, dict):
        _fail("FAILED | PAYLOAD_UNPARSEABLE | expected JSON object from capture_reference_evidence")
    rendered = json.dumps(payload_obj, ensure_ascii=False)
    if evidence_path and evidence_path.strip():
        out_path = os.path.abspath(evidence_path.strip())
        try:
            atomic_write_text(out_path, json.dumps(payload_obj, ensure_ascii=False, indent=2) + "\n")
        except OSError as ex:
            _fail(f"FAILED | WRITE_FAILED | {out_path}: {ex}")
    return rendered


def _load_durable_reference():
    compiler_dir = os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "compiler", "solidworks")
    )
    if compiler_dir not in sys.path:
        sys.path.insert(0, compiler_dir)
    from pycompiler import durable_reference
    return durable_reference


@mcp.tool(structured_output=False)
def build_reference_request(
    evidence_json: str,
    entity_kind: Literal["face", "edge"],
    source_index: Annotated[int, Field(ge=0)],
    role: str = "sketch_plane",
    point_padding_m: Annotated[float, Field(ge=0.0)] = 0.001,
    measure_rel_padding: Annotated[float, Field(ge=0.0, lt=1.0)] = 0.05,
    radius_rel_padding: Annotated[float, Field(ge=0.0, lt=1.0)] = 0.02,
    surface_point_tol_m: Annotated[float, Field(ge=0.0)] = 0.001,
    normal_angle_tol_deg: Annotated[float, Field(ge=0.0, le=90.0)] = 5.0,
) -> str:
    """Build a valid `r8-request/1` or `r9-request/1` JSON payload directly from `capture_reference_evidence`.

    Automatically detects `r8-evidence/1` (plane/line) vs `r9-evidence/1` (plane/cylinder/bspline/line/circle)
    and emits `source_constraints` + padded target `constraints` ready for `resolve_durable_reference`.

    evidence_json: `r8-evidence/1` or `r9-evidence/1` JSON string OR file path.
    entity_kind: 'face' or 'edge'.
    source_index: entity index `i` from `evidence['faces']` or `evidence['edges']`.
    role: semantic role label (e.g. 'sketch_plane', 'fillet_edge', 'chamfer_edge', 'curved_face').
    point_padding_m: symmetric XYZ range padding in meters for target spatial ranges.
    measure_rel_padding: relative area/length tolerance in [0, 1).
    radius_rel_padding: relative radius tolerance in [0, 1) (r9 cylinder/circle only).
    surface_point_tol_m: UV sample point distance tolerance in meters (r9 bspline only).
    normal_angle_tol_deg: UV sample unit-normal angle tolerance in degrees (r9 bspline only)."""
    evidence = _load_json_or_file(evidence_json, "evidence_json")
    try:
        dr = _load_durable_reference()
        req = dr.build_reference_request(
            evidence,
            entity_kind,
            source_index,
            role=role,
            point_padding_m=point_padding_m,
            measure_rel_padding=measure_rel_padding,
            radius_rel_padding=radius_rel_padding,
            surface_point_tol_m=surface_point_tol_m,
            normal_angle_tol_deg=normal_angle_tol_deg,
        )
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | INVALID_REFERENCE_REQUEST | {ex}")
    return json.dumps(req, ensure_ascii=False)


@mcp.tool(structured_output=False)
def resolve_durable_reference(
    request_json: str,
    current_evidence_json: str = "",
) -> str:
    """Resolve a planar/curved face or linear/circular edge durable reference by audited hard constraints (Stage 2 + Stage S4).

    Supports both `r9-request/1` (default, planar + cylinder + bspline faces + line + circle edges,
    policy_version=`r9-curved-surface/1`) and legacy `r8-request/1` (planar faces + linear edges,
    100% backwards-compatible).

    Returns JSON with status=RESOLVED | AMBIGUOUS | UNRESOLVED, selected index, candidate reasons,
    and (when RESOLVED) the exact `reference_guard` binding to pass into create_sketch/add_edge_feature.

    Workflow:
      1. Save the PART to disk (`save_document`) so `binding.path` and `source_sha256` are non-empty.
      2. Call `capture_reference_evidence(include_curved=True)` to get `r9-evidence/1` JSON (or `include_curved=False` for `r8-evidence/1`).
      3. Call `build_reference_request(evidence_json, entity_kind, source_index)` to generate `r9-request/1` (or `r8-request/1`).
      4. Call `resolve_durable_reference(request_json)` (or pass `current_evidence_json`).

    Minimal `r9-request/1` schema (prefer `build_reference_request` over manual construction):
      {
        "schema_version": "r9-request/1",
        "entity_kind": "face" | "edge",
        "role": "sketch_plane" | "fillet_edge",
        "source": <r9-evidence/1 dict from capture_reference_evidence(include_curved=True)>,
        "source_index": 0,
        "source_constraints": {
          "kind": "plane" | "cylinder" | "bspline" | "line" | "circle",
          "owner": {"name": "...", "type": "..."},
          "direction": [nx, ny, nz],
          "point_ranges": [[xmin, xmax], [ymin, ymax], [zmin, zmax]],
          "measure_range": [min_area_or_len, max_area_or_len],
          "radius_range": [r_min, r_max],
          "adjacent_normals": [[nx, ny, nz], ...]
        },
        "constraints": <same shape as source_constraints, with padded tolerances>
      }

    request_json: `r9-request/1` (or legacy `r8-request/1`) JSON string OR file path to a saved request JSON.
    current_evidence_json: optional `r9-evidence/1` (or `r8-evidence/1`) JSON string OR file path; if blank, captures
        fresh evidence from the active SolidWorks PART (auto-enabling `include_curved=True` for `r9-request/1`)."""
    req = _load_json_or_file(request_json, "request_json")

    if current_evidence_json and current_evidence_json.strip():
        current = _load_json_or_file(current_evidence_json, "current_evidence_json")
    else:
        cap_params = {"include_curved": True} if isinstance(req, dict) and req.get("schema_version") == "r9-request/1" else {}
        resp = _call_raw("capture_reference_evidence", cap_params)
        if resp.get("status") != "COMPLETED":
            err = resp.get("error") or {}
            _fail(f"FAILED | REFERENCE_READ_FAILED | {err.get('code')}: {err.get('message')}")
        items = _analysis_items(resp)
        try:
            current = json.loads(items[0]) if items else None
        except Exception as ex:
            _fail(f"FAILED | PAYLOAD_UNPARSEABLE | {ex}")

    try:
        dr = _load_durable_reference()
    except Exception as ex:
        _fail(f"FAILED | DURABLE_REFERENCE_UNAVAILABLE | {type(ex).__name__}: {ex}")

    resolution = dr.resolve_reference(req, current)
    out = {
        "status": resolution["status"],
        "policy_version": resolution["policy_version"],
        "selected": resolution["selected"],
        "score": resolution["score"],
        "reason": resolution["reason"],
        "candidate_count": len(resolution["candidates"]),
        "reference_guard": current.get("binding") if resolution["status"] == "RESOLVED" and isinstance(current, dict) else None,
    }
    return json.dumps(out, ensure_ascii=False)


def _collect_live_actual_evidence() -> dict:
    """Independently read active document state, geometry (+bbox), mass_properties, and features."""
    verify_resp = _call_raw("verify_state", {})
    if verify_resp.get("status") != "COMPLETED":
        err = verify_resp.get("error") or {}
        raise RuntimeError(f"VERIFY_STATE_FAILED | {err.get('code')}: {err.get('message')}")
    geo_resp = _call_raw("analyze_model", {"analysis_type": "geometry", "name": ""})
    mass_resp = _call_raw("analyze_model", {"analysis_type": "mass_properties", "name": ""})
    feat_resp = _call_raw("analyze_model", {"analysis_type": "features", "name": ""})
    geo_kv = _kv_dict(_analysis_items(geo_resp))
    mass_kv = _kv_dict(_analysis_items(mass_resp))
    feat_items = _analysis_items(feat_resp)
    features_payload = json.loads(feat_items[0]) if feat_items else None

    vs_state = verify_resp.get("cadState") or {}
    bbox_keys = ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z", "dx", "dy", "dz")
    if all(isinstance(geo_kv.get(f"bbox_{k}"), (int, float)) for k in bbox_keys):
        geo_kv["bounding_box"] = {k: geo_kv[f"bbox_{k}"] for k in bbox_keys}

    def _op_entry(resp: dict) -> dict:
        return {
            "operation_id": resp.get("operationId"),
            "state_version": resp.get("stateVersion"),
            "server_instance": resp.get("server_instance"),
        }

    return {
        "server_instance": verify_resp.get("server_instance"),
        "solidworks_version": vs_state.get("solidworks_version"),
        "document": {
            "title": vs_state.get("activeDocument"),
            "path": vs_state.get("activeDocumentPath"),
            "configuration": vs_state.get("activeConfiguration"),
            "is_dirty": vs_state.get("is_dirty"),
            "update_stamp": vs_state.get("update_stamp"),
        },
        "operations": {
            "verify_state": _op_entry(verify_resp),
            "geometry": _op_entry(geo_resp),
            "mass_properties": _op_entry(mass_resp),
            "features": _op_entry(feat_resp),
        },
        "geometry": geo_kv,
        "mass_properties": {
            "volume_m3": mass_kv.get("volume"),
            "surface_area_m2": mass_kv.get("surface_area"),
            "cg": {"x": mass_kv.get("cx"), "y": mass_kv.get("cy"), "z": mass_kv.get("cz")},
        },
        "features": features_payload,
    }


def _load_repair_session():
    planner_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner"))
    if planner_dir not in sys.path:
        sys.path.insert(0, planner_dir)
    from repair import session as repair_session
    return repair_session


@mcp.tool(structured_output=False)
def run_bounded_repair(
    source_artifact_path: str,
    candidate_graph_json: str,
    session_dir: str,
    run_id: str = "",
    max_rounds: Annotated[int, Field(ge=1, le=2, description="Maximum repair rounds (strictly capped at 2)")] = 2,
    verify_source_file: bool = True,
) -> str:
    """Run Stage 3 bounded structured repair loop (Diagnose -> Patch -> Safety Gate -> Fresh Rebuild -> Revalidate).

    Never overwrites the source CAD or source analysis artifact. Each round rebuilds in a dedicated
    fresh unsaved document, runs Stage 1 independent roundtrip validation, and closes the temporary
    document. Budget (max 2 rounds) is persisted in `<session_dir>/ledger.json` by lineage hash so
    changing run_id or restarting from a failed child graph cannot reset the budget.
    Returns JSON summary with status=VERIFIED | MANUAL_REVIEW, rounds_consumed, ledger_path, and reason."""
    art_path = os.path.abspath(source_artifact_path)
    if not os.path.isfile(art_path):
        _fail(f"FAILED | ARTIFACT_NOT_FOUND | {art_path}")
    try:
        with open(art_path, "r", encoding="utf-8-sig") as fh:
            source_artifact = json.load(fh)
    except (OSError, ValueError) as ex:
        _fail(f"FAILED | ARTIFACT_UNREADABLE | {ex}")

    try:
        candidate_graph = json.loads(candidate_graph_json)
    except Exception as ex:
        _fail(f"FAILED | INVALID_JSON | candidate_graph_json: {ex}")
    if not isinstance(candidate_graph, dict):
        _fail("FAILED | INVALID_GRAPH | candidate_graph_json root must be a JSON object")

    try:
        vengine = _load_validation_engine()
        rsession = _load_repair_session()
    except Exception as ex:
        _fail(f"FAILED | REPAIR_ENGINE_UNAVAILABLE | {type(ex).__name__}: {ex}")

    expected_sha = (
        (source_artifact.get("evidence") or {}).get("snapshot_sha256")
        or vengine.canonical_snapshot_sha256(source_artifact.get("recipe") or {})
    )

    def _rebuild_and_validate(graph_obj: dict, _round_idx: int) -> dict:
        text, ok, _sv = _run_graph(graph_obj, fresh_document=True)
        try:
            if not ok or text.startswith("FAILED"):
                raise RuntimeError(f"REBUILD_FAILED | {text}")
            actual = _collect_live_actual_evidence()
            return vengine.validate_roundtrip_evidence(
                source_artifact, actual, verify_source_file=verify_source_file,
            )
        finally:
            try:
                _call_raw("close_document", {"save": False})
            except Exception:
                pass

    try:
        initial_report = _rebuild_and_validate(candidate_graph, 0)
    except Exception as ex:
        _fail(f"FAILED | INITIAL_VALIDATION_FAILED | {ex}")

    result = rsession.run_repair_session(
        candidate_graph,
        initial_report,
        expected_sha,
        _rebuild_and_validate,
        session_dir,
        run_id=run_id or None,
        max_rounds=max_rounds,
        source_input_path=art_path,
    )
    out = {
        "status": result["status"],
        "run_id": result["run_id"],
        "rounds_consumed": result["rounds_consumed"],
        "max_rounds": result["max_rounds"],
        "verdict": (result.get("final_validation") or {}).get("verdict"),
        "ledger_path": result.get("ledger_path"),
        "reason": result.get("reason"),
    }
    return json.dumps(out, ensure_ascii=False)


@mcp.tool(structured_output=False)
def get_capability_registry(baseline_json: str = "") -> str:
    """Return Mechdog's 6-stage Capability Registry (extract/normalize/ir/compile/execute/validate)
    with live SHA-256 fingerprints of authoritative source files and drift status:
      - UNBOUND: no baseline_json was supplied, so drift cannot be judged (NOT an error or drift).
      - CLEAN: every authoritative source file matches the supplied baseline_json SHA-256.
      - DRIFT: one or more source files changed relative to baseline_json (listed in drifted_files).

    Each capability entry also reports `mcp_surface` and `mcp_tools`.
    Optional baseline_json: JSON object of previous `stage_fingerprints` to detect source drift."""
    planner_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner"))
    repo_root = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    if planner_dir not in sys.path:
        sys.path.insert(0, planner_dir)
    baseline = None
    if baseline_json and baseline_json.strip():
        try:
            baseline = json.loads(baseline_json)
        except Exception as ex:
            _fail(f"FAILED | INVALID_JSON | baseline_json: {ex}")
        if not isinstance(baseline, dict):
            _fail("FAILED | INVALID_PARAMETER | baseline_json must be a JSON object")
    from capability.registry import build_capability_registry
    reg = build_capability_registry(repo_root, baseline_fingerprints=baseline)
    return json.dumps(reg, ensure_ascii=False)


@mcp.tool(structured_output=False)
def compile_evidence_context(
    artifact_path: str,
    level: Literal["L0", "L1", "L2", "L3"] = "L1",
) -> str:
    """Compile a token-frugal, provenance-preserving AI context from a *.analysis.json artifact.
    L0: minimal provenance + geometry/bbox invariants; L1 (default): + compact modeling features & IR summary;
    L2: + sketch parameters, operation pointers, and full IR graph; L3: + raw artifact.
    Units, direction/reversed flags, source/snapshot hashes, and field_status are NEVER dropped."""
    path = os.path.abspath(artifact_path)
    if not os.path.isfile(path):
        _fail(f"FAILED | ARTIFACT_NOT_FOUND | {path}")
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            artifact = json.load(fh)
    except (OSError, ValueError) as ex:
        _fail(f"FAILED | ARTIFACT_UNREADABLE | {ex}")
    planner_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner"))
    if planner_dir not in sys.path:
        sys.path.insert(0, planner_dir)
    from context.engine import compile_context
    ctx = compile_context(artifact, level=level)
    return json.dumps(ctx, ensure_ascii=False)


def _ensure_planner_on_path() -> str:
    planner_dir = os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner")
    )
    if planner_dir not in sys.path:
        sys.path.insert(0, planner_dir)
    return planner_dir


@mcp.tool(structured_output=False)
def compute_cost_report(runs_json: str) -> str:
    """Aggregate Stage 4 verified-model cost metrics across a list of run records.

    Strict accounting: failed / MANUAL_REVIEW / UNKNOWN runs remain in the numerator (total
    consumption); only VERIFIED runs (deduplicated by `run_id`) enter the denominator; missing or
    non-finite metrics stay 'UNKNOWN' (never coerced to 0).

    runs_json: JSON array of run dicts (or file path to a JSON array), each containing keys such as
        `run_id`, `verified`, `prompt_tokens`, `completion_tokens`, `duration_s`, `ai_calls`,
        `exec_ops`, `repair_rounds`."""
    runs = _load_json_or_file(runs_json, "runs_json")
    if not isinstance(runs, list):
        _fail("FAILED | INVALID_PARAMETER | runs_json must decode to a JSON array of run dicts")
    _ensure_planner_on_path()
    from cost.engine import compute_cost_report as _compute_cost_report
    try:
        report = _compute_cost_report(runs)
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | COST_REPORT_ERROR | {ex}")
    return json.dumps(report, ensure_ascii=False)


@mcp.tool(structured_output=False)
def build_drawing_evidence(
    source_path: str,
    raw_analysis_json: str,
    reader_version: str = "mechdog-dxf-reader/1",
    evidence_path: str = "",
) -> str:
    """Pin an existing DXF/DWG analysis payload with source SHA-256, field_status, and snapshot_sha256.

    Wraps Mechdog's existing DXF/DWG reader output without replacing it (Stage 4 Drawing Evidence).

    source_path: path to the source DXF/DWG file on disk (hashed for provenance).
    raw_analysis_json: JSON object (or file path) containing the drawing analysis (`views`,
        `dimensions`, `notes`, `title_block`, `units`, `dimlfac`).
    reader_version: optional reader identifier (default 'mechdog-dxf-reader/1').
    evidence_path: optional output file path to atomically save the pinned evidence JSON."""
    raw_analysis = _load_json_or_file(raw_analysis_json, "raw_analysis_json")
    if not isinstance(raw_analysis, dict):
        _fail("FAILED | INVALID_PARAMETER | raw_analysis_json must decode to a JSON object")
    _ensure_planner_on_path()
    from drawing.evidence import wrap_drawing_evidence
    try:
        ev = wrap_drawing_evidence(source_path, raw_analysis, reader_version=reader_version)
    except FileNotFoundError as ex:
        _fail(f"FAILED | FILE_NOT_FOUND | {ex}")
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | DRAWING_EVIDENCE_ERROR | {ex}")
    if evidence_path and evidence_path.strip():
        out_path = os.path.abspath(evidence_path.strip())
        try:
            atomic_write_text(out_path, json.dumps(ev, ensure_ascii=False, indent=2) + "\n")
        except OSError as ex:
            _fail(f"FAILED | WRITE_FAILED | {out_path}: {ex}")
    return json.dumps(ev, ensure_ascii=False)


@mcp.tool(structured_output=False)
def validate_drawing_evidence(
    evidence_json: str,
    expected_spec_json: str,
    tolerance: Annotated[float, Field(gt=0.0)] = 0.001,
) -> str:
    """Independently validate pinned drawing evidence against expected_spec (PASS / FAIL / UNKNOWN).

    Verifies snapshot_sha256 integrity, optional source_sha256, view_count, required_dimensions
    (within `tolerance`), and required_notes. Never hides FAIL behind UNKNOWN or PASS.

    evidence_json: `mechdog-drawing-evidence/1` JSON string OR file path from `build_drawing_evidence`.
    expected_spec_json: JSON object (or file path) with optional `source_sha256`, `view_count`,
        `required_dimensions` (list of numbers), `required_notes` (list of strings).
    tolerance: numeric matching tolerance for `required_dimensions` (default 0.001)."""
    evidence = _load_json_or_file(evidence_json, "evidence_json")
    expected = _load_json_or_file(expected_spec_json, "expected_spec_json")
    if not isinstance(evidence, dict) or not isinstance(expected, dict):
        _fail("FAILED | INVALID_PARAMETER | evidence_json and expected_spec_json must be JSON objects")
    _ensure_planner_on_path()
    from drawing.evidence import validate_drawing_evidence as _validate_drawing_evidence
    try:
        report = _validate_drawing_evidence(evidence, expected, tolerance=tolerance)
    except Exception as ex:  # noqa: BLE001
        _fail(f"FAILED | DRAWING_VALIDATION_ERROR | {ex}")
    return json.dumps(report, ensure_ascii=False)


@mcp.tool(structured_output=False)
def build_run_record(
    run_id: str,
    graph_json: str,
    operations_json: str,
    validation_report_json: str = "",
    server_version: str = MECHDOG_VERSION,
    exe_sha256: str = "",
    stop_reason: str = "",
    artifacts_json: str = "{}",
    measured_readback_json: str = "{}",
    record_path: str = "",
) -> str:
    """Create a self-contained Stage 4 replayable run record (`mechdog-run-record/1`).

    Captures `ir_sha256`, versions, operations, artifacts, measured readback, and independent
    validation verdict (`engineering_verified` is True ONLY when `validation_report.verdict == 'PASS'`).

    graph_json: Feature Graph IR JSON object (or file path).
    operations_json: JSON array (or file path) of operation records.
    validation_report_json: optional validation report JSON object (or file path); blank => UNKNOWN.
    record_path: optional output path to atomically save the run record JSON."""
    graph = _load_json_or_file(graph_json, "graph_json")
    operations = _load_json_or_file(operations_json, "operations_json")
    if not isinstance(graph, dict):
        _fail("FAILED | INVALID_PARAMETER | graph_json must be a JSON object")
    if not isinstance(operations, list):
        _fail("FAILED | INVALID_PARAMETER | operations_json must be a JSON array")
    val_report = (
        _load_json_or_file(validation_report_json, "validation_report_json")
        if validation_report_json and validation_report_json.strip()
        else None
    )
    artifacts = _load_json_or_file(artifacts_json or "{}", "artifacts_json")
    readback = _load_json_or_file(measured_readback_json or "{}", "measured_readback_json")
    if not isinstance(artifacts, dict) or not isinstance(readback, dict):
        _fail("FAILED | INVALID_PARAMETER | artifacts_json and measured_readback_json must be JSON objects")

    _ensure_planner_on_path()
    from replay.record import build_run_record as _build_run_record
    record = _build_run_record(
        run_id=run_id,
        graph=graph,
        operations=operations,
        validation_report=val_report,
        server_version=server_version,
        exe_sha256=exe_sha256 or None,
        stop_reason=stop_reason or None,
        artifacts=artifacts,
        measured_readback=readback,
    )
    if record_path and record_path.strip():
        out_path = os.path.abspath(record_path.strip())
        try:
            atomic_write_text(out_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        except OSError as ex:
            _fail(f"FAILED | WRITE_FAILED | {out_path}: {ex}")
    return json.dumps(record, ensure_ascii=False)


@mcp.tool(structured_output=False)
def compare_replay_runs(records_json: str) -> str:
    """Compare N Stage 4 replay run records while keeping `replay_consistent` distinct from
    `engineering_verified` (N identical runs with FAIL/UNKNOWN verdicts are NEVER engineering_verified).

    records_json: JSON array of run-record objects (or JSON array of file paths to saved run records,
        or path to a JSON file containing an array of run-record objects)."""
    raw_records = _load_json_or_file(records_json, "records_json")
    if not isinstance(raw_records, list):
        _fail("FAILED | INVALID_PARAMETER | records_json must decode to a JSON array")
    records = []
    for idx, item in enumerate(raw_records):
        if isinstance(item, str):
            loaded = _load_json_or_file(item, f"records_json[{idx}]")
            if not isinstance(loaded, dict):
                _fail(f"FAILED | INVALID_PARAMETER | records_json[{idx}] must be a run record object")
            records.append(loaded)
        elif isinstance(item, dict):
            records.append(item)
        else:
            _fail(f"FAILED | INVALID_PARAMETER | records_json[{idx}] must be a run record object or path")

    _ensure_planner_on_path()
    from replay.record import compare_replay_runs as _compare_replay_runs
    return json.dumps(_compare_replay_runs(records), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tool: submit_feature_graph  (the FORWARD IR door — intent → IR → pycompiler → SolidWorks.
# Re-enabled GATE-FREE 2026-07-16 for the forward vocabulary effort (IR-ADR-017); the old
# experimental gates were deleted by IR-ADR-005. Two doors, ONE pycompiler: rebuild_from_ir
# replays an artifact's stored graph, this tool takes a graph directly — never fork the compiler.)
# ---------------------------------------------------------------------------
def _resync_state_version() -> int:
    """Realign the adapter's local state_version with the authoritative GET /state.

    A submit_feature_graph run performs MANY execution ops (each bumping state_version) OUTSIDE the
    normal _call() path, so afterwards — success OR failure — we resync the local value, or the NEXT
    normal tool call would fail INVALID_STATE_VERSION (KNOWN-LIMITATIONS #5)."""
    global _state_version
    try:
        _state_version = get_state()
    except Exception:  # noqa: BLE001
        pass
    return _state_version


def _run_graph(graph_obj, fresh_document, *, close_previous: bool = False,
               checkpoint_path: str = "", resume: bool = False,
               discard_on_failure: bool = False, doc_registry: dict | None = None):
    """The ONE path from a Feature Graph to live geometry — shared by every IR door.

    IR-ADR-005 forbids FORKING the compiler, not having several doors into it. There are three
    (submit_feature_graph takes a graph, rebuild_from_ir replays an artifact's stored one,
    analyze_drawing(mode='build') lowers a drawing), and they all land here, so the document
    choice, the compiler entry point and the post-run resync cannot diverge between them.

    Returns (text, ok, state_version). On failure `text` is already a complete FAILED line."""
    # Fail-closed offline validation BEFORE opening any SolidWorks document (zero CAD calls on error)
    # for Layer 1 CrossCAD-IR graphs and envelope/package closures.
    _is_l1_or_env = (
        doc_registry is not None
        or (
            isinstance(graph_obj, dict)
            and isinstance(graph_obj.get("schema_version"), str)
            and graph_obj["schema_version"].startswith("crosscad-ir/")
        )
    )
    if _is_l1_or_env:
        try:
            pre_errors = _validate_doc_closure(graph_obj, doc_registry)
        except Exception as ex:  # noqa: BLE001
            return f"FAILED | COMPILER_UNAVAILABLE | {type(ex).__name__}: {ex}", False, _state_version
        if pre_errors:
            return (
                "FAILED | VALIDATION_FAILED | " + "; ".join(pre_errors) + " | no execution performed",
                False,
                _state_version,
            )

    opened_doc_title = None
    if resume:
        fresh_document = False
    if fresh_document:
        # The graph type picks the document: an assembly graph (component/mate nodes) needs an
        # assembly, a part graph a part. Hybrid base_brep graphs open their STEP blank at nodes[0].
        nodes = graph_obj.get("nodes") or [] if isinstance(graph_obj, dict) else []
        starts_with_base_brep = bool(nodes and isinstance(nodes[0], dict) and nodes[0].get("type") == "base_brep")
        if not starts_with_base_brep:
            is_assembly_graph = any(isinstance(n, dict) and n.get("type") in ("component", "mate")
                                    for n in nodes)
            new_tool = "open_new_assembly" if is_assembly_graph else "open_new_part"
            open_params = {"close_previous": True} if close_previous else {}
            opened = _call_raw(new_tool, open_params)
            if opened.get("status") != "COMPLETED":
                err = opened.get("error") or {}
                return (f"FAILED | {new_tool.upper()}_FAILED | {err.get('code')}: {err.get('message')}",
                        False, _state_version)
            opened_doc_title = (opened.get("cadState") or {}).get("activeDocument")

    # Lazy import: a missing compiler tree degrades to a clean tool error instead of killing the
    # whole MCP server at startup.
    try:
        from ir_execution_port import run_feature_graph
    except Exception as ex:  # noqa: BLE001
        return f"FAILED | COMPILER_UNAVAILABLE | {ex}", False, _state_version

    # NEVER let an exception crash the MCP server; resync state_version regardless (IR-ADR-001) —
    # one run performs MANY state-bumping sub-ops outside _call() (KNOWN-LIMITATIONS #5).
    auto_ckpt_path = ""
    try:
        ckpt_clean = checkpoint_path.strip() if checkpoint_path else ""
        # v0.9.12: Auto-enable a recovery checkpoint on large graphs (>= 20 nodes) when caller didn't
        # pass checkpoint_path so a mid-assembly timeout never loses completed work.
        if not ckpt_clean and not resume and isinstance(graph_obj, dict) and len(graph_obj.get("nodes") or []) >= 20:
            import tempfile
            import uuid
            auto_ckpt_path = os.path.join(tempfile.gettempdir(), f"mcp_ir_ckpt_{uuid.uuid4().hex[:10]}.json")
            ckpt_clean = auto_ckpt_path
        if ckpt_clean or resume:
            _rfg_kwargs = {"checkpoint_path": ckpt_clean or None, "resume": resume}
            if doc_registry is not None:
                _rfg_kwargs["doc_registry"] = doc_registry
            result = run_feature_graph(graph_obj, **_rfg_kwargs)
            # v0.5.3: Automatic one-shot reconnect + checkpoint resume on COM/transport disconnect.
            if result.status == "FAILED" and ckpt_clean and os.path.isfile(ckpt_clean):
                err = result.error or {}
                err_code = str(err.get("code") or "")
                err_msg = str(err.get("message") or "")
                is_still_running = (err_code == "OPERATION_STILL_RUNNING")
                is_unsafe = (err_code == "RESUME_UNSAFE")
                is_disconnect = (
                    not is_still_running
                    and not is_unsafe
                    and err_code in ("COM_ATTACH_FAILED", "NODE_UNEXPECTED", "OPERATION_UNCONFIRMED")
                    and any(tok in err_msg for tok in (
                        "0x800706BE", "0x800706BA", "COM", "ConnectError", "ReadTimeout",
                        "RemoteProtocolError", "disconnect", "Connection", "operation_id=",
                        "10054", "10053", "10060", "远程主机", "强迫关闭", "reset by peer", "broken pipe",
                    ))
                )
                if is_disconnect:
                    try:
                        _ensure_ready()
                        _retry_kwargs = {"checkpoint_path": ckpt_clean, "resume": True}
                        if doc_registry is not None:
                            _retry_kwargs["doc_registry"] = doc_registry
                        retry_res = run_feature_graph(graph_obj, **_retry_kwargs)
                        retry_res.warnings.append("auto_reconnected_and_resumed_from_checkpoint")
                        result = retry_res
                    except Exception:  # noqa: BLE001
                        pass
        else:
            if doc_registry is not None:
                result = run_feature_graph(graph_obj, doc_registry=doc_registry)
            else:
                result = run_feature_graph(graph_obj)
    except Exception as ex:  # noqa: BLE001
        sv = _resync_state_version()
        return (f"FAILED | UNEXPECTED | {type(ex).__name__}: {ex} | state_version resynced to {sv}",
                False, sv)
    if auto_ckpt_path:
        if result.status == "COMPLETED":
            try:
                if os.path.isfile(auto_ckpt_path):
                    os.remove(auto_ckpt_path)
            except Exception:  # noqa: BLE001
                pass
        elif os.path.isfile(auto_ckpt_path):
            result.warnings.append(
                f"auto_checkpoint_saved={auto_ckpt_path} (pass checkpoint_path and resume=True to continue)"
            )
    if opened_doc_title and not result.active_document:
        result.active_document = opened_doc_title
    elif opened_doc_title and result.active_document and opened_doc_title.casefold() != result.active_document.casefold():
        result.warnings.append(
            f"active_document drifted during compile: opened='{opened_doc_title}', final='{result.active_document}'"
        )
    summary = result.summary()
    if result.status == "COMPLETED" and isinstance(getattr(result, "node_log", None), list):
        nf = {
            e["id"]: (e.get("feature_name") or e.get("feature"))
            for e in result.node_log
            if isinstance(e, dict) and e.get("id") and (e.get("feature_name") or e.get("feature"))
        }
        if nf and len(nf) <= 300:
            summary += " | node_features=" + json.dumps(nf, ensure_ascii=False, separators=(",", ":"))
        comp_node_ids = {
            str(n.get("id"))
            for n in (graph_obj.get("nodes") or [])
            if isinstance(n, dict) and n.get("type") == "component" and n.get("id")
        }
        comp_name_map = {
            str(e["id"]): str(e.get("component_name") or e.get("feature_name") or e.get("feature"))
            for e in result.node_log
            if (
                isinstance(e, dict)
                and e.get("id")
                and (e.get("type") == "component" or str(e["id"]) in comp_node_ids)
                and (e.get("component_name") or e.get("feature_name") or e.get("feature"))
            )
        }
        if comp_name_map:
            summary += " | component_name_map=" + json.dumps(comp_name_map, ensure_ascii=False, separators=(",", ":"))
            if any(
                isinstance(n, dict) and n.get("type") == "component" and isinstance(n.get("transform"), list) and len(n["transform"]) >= 12
                for n in (graph_obj.get("nodes") or [])
            ):
                try:
                    aa_resp = _call_raw("analyze_assembly", {"analysis_type": "components"})
                    aa_items = _analysis_items(aa_resp) if isinstance(aa_resp, dict) and aa_resp.get("status") == "COMPLETED" else []
                    if aa_items:
                        aa_obj = json.loads(aa_items[0])
                        act_comps = aa_obj.get("components") if isinstance(aa_obj, dict) else None
                        if isinstance(act_comps, list):
                            pose_chk = _compute_assembly_pose_check(graph_obj, comp_name_map, act_comps)
                            summary += " | pose_check=" + json.dumps(pose_chk, ensure_ascii=False, separators=(",", ":"))
                            if pose_chk.get("status") == "mismatched":
                                summary += (
                                    f" | WARNING=POSE_CHECK_MISMATCH("
                                    f"mismatched={pose_chk.get('mismatch_count', len(pose_chk.get('mismatches') or []))}/{pose_chk.get('total', 0)},"
                                    f"max_trans_m={pose_chk.get('max_translation_err_m', 0)},"
                                    f"max_rot={pose_chk.get('max_rotation_err', 0)})"
                                )
                except Exception:  # noqa: BLE001
                    pass
    _res_err = getattr(result, "error", None)
    unconfirmed = (
        ("operation_id=" in str(_res_err))
        or ((_res_err or {}).get("code") in ("OPERATION_UNCONFIRMED", "OPERATION_STILL_RUNNING", "RESUME_UNSAFE"))
    )
    if discard_on_failure and fresh_document and opened_doc_title and result.status != "COMPLETED" and not unconfirmed:
        try:
            _call_raw("close_document", {"document": opened_doc_title})
            summary += f" | discarded_failed_document={opened_doc_title}"
        except Exception:  # noqa: BLE001
            pass
    elif fresh_document and result.status == "COMPLETED":
        # v0.7.0: Warn when > 10 SolidWorks documents accumulate (prevents 2.5x rebuild slowdown).
        try:
            ld_resp = _call_raw("list_documents", {})
            ld_items = _analysis_items(ld_resp) if isinstance(ld_resp, dict) and ld_resp.get("status") == "COMPLETED" else []
            if ld_items:
                ld_obj = json.loads(ld_items[0])
                # v0.9.13: Count only VISIBLE windows for OPEN_DOCUMENTS_HIGH (assemblies keep
                # invisible referenced component docs in SolidWorks GetDocuments() memory).
                open_cnt = int(ld_obj.get("visible_count", ld_obj.get("count", len(ld_obj.get("documents") or []))))
                if open_cnt > 10:
                    summary += (
                        f" | open_docs={open_cnt}"
                        " | WARNING=OPEN_DOCUMENTS_HIGH(pass close_previous=True or close_document to prevent SW slowdown)"
                    )
        except Exception:  # noqa: BLE001
            pass
    return summary, True, _resync_state_version()


@mcp.tool(structured_output=False)
def submit_feature_graph(
    graph: str = "",
    fresh_document: bool = True,
    close_previous: bool = False,
    checkpoint_path: str = "",
    resume: bool = False,
    discard_on_failure: bool = False,
    defer_mate_rebuild: bool = False,
    sketch_mode: Literal["frozen", "auto_dimension", "fully_defined"] = "frozen",
    graph_file: str = "",
    base_dir: str = "",
    patch_file: str = "",
) -> str:
    """Build a part (or assembly) from a Feature Graph IR in ONE call — the deterministic
    compiler lowers each IR node to the right low-level tool sequence and resolves references
    (geometric anchors, runtime feature names) against live geometry.

    ★ PRIMARY BUILD PATH — prefer this whenever you are CREATING a part/assembly (including a
    reverse reconstruction from a drawing). Assemble the WHOLE feature graph and submit it ONCE;
    do NOT hand-build feature-by-feature with the individual low-level tools
    (create_sketch/extrude_feature/add_edge_feature/…). One graph keeps tree order intact, lets
    the compiler resolve anchors + runtime feature names deterministically, and takes far fewer
    round-trips. The low-level tools are for RECOVERY (re-doing one failed node), a genuine
    one-off edit, or a feature the IR vocabulary cannot yet express — not for routine
    construction. If you truly cannot express the whole part in one graph yet, still submit the
    LARGEST coherent batches (fresh_document=True for the first, append with fresh_document=False),
    never one node at a time.

    graph: the Feature Graph as a JSON STRING (mutually exclusive with graph_file). Authoring from DESIGN INTENT: read the MCP resource
        `recipe://usage/forward` FIRST (grammar, anchor design, self-verification), plus
        `schema://feature-graph` — the schema IS the capability registry.
        Replaying an ANALYZED part instead: `recipe://usage/canonicalization` +
        `recipe://usage/mapping_part` (…/mapping_sheet_metal, …/mapping_assembly).
        Essentials: units METERS, angles RADIANS (the compiler converts at tool boundaries);
        nodes build in array order (tree order is law); extrude/revolve/rib/sheet_metal/
        sketched_bend consume the IMMEDIATELY preceding sketch node; sweep (profile & path), loft
        profiles, pattern seeds and mirror features reference EARLIER nodes by id; an optional
        graph-level material {name, library?} applies after the last node.
        External / Cross-CAD IR (`crosscad-ir/1.0`, `1.1`, `1.2`; no source `.SLDPRT` required): pass a graph
        with lowercase `schema_version: "crosscad-ir/1.0"` (or `1.1`/`1.2`), `units: "meters"`, `nodes: [...]`
        (`circle.radius` is auto-normalized to `diameter`; run `crosscad-ir validate` before cross-CAD handoff);
        recommend `fresh_document=True`, `discard_on_failure=True`,
        and for large assemblies `defer_mate_rebuild=True` + `checkpoint_path`.
    graph_file (optional, v0.12.2): path to a UTF-8 JSON file containing the Feature Graph (mutually
        exclusive with graph; recommended for 20+ node / 30–60 KB graphs to avoid inline escaping).
    base_dir (optional, v0.12.2): base directory for resolving relative component source.path entries
        in assembly graphs (defaults to graph_file's parent directory when graph_file is given,
        preventing relative paths from resolving against the execution server CWD).
    fresh_document (default True): open a new blank document first — part graphs a part,
        assembly graphs (component/mate nodes) an assembly. Pass False to build into the
        CURRENT active document instead.
    sketch_mode (optional, v0.9.15, default 'frozen'): controls parametric sketch authoring across
        all sketch nodes in the graph (individual sketch nodes can still override with
        `fully_define: false` / `auto_dimension: false`):
        - 'frozen' (default): exact frozen coordinates, no extra solver passes — RECOMMENDED for
          reverse engineering, cross-CAD replay, and complex/spline/open-path sketches. Note:
          sketch nodes carrying explicit `eid` + `constraints[]`/`dimensions[]` (`refs`, e.g.
          `sketch_mode: "hybrid"`) STILL automatically run the `1e-6 m` `apply_sketch_intent`
          per-item rollback sandbox — RECOMMENDED primary pattern for forward mechanical design
          (see `recipe://usage/forward`).
        - 'fully_defined': runs SolidWorks native FullyDefineSketch (geometric relations + driving
          dimensions) fallback for simple prismatic forward/drawing sketches without explicit
          `constraints[]`/`dimensions[]`.
        - 'auto_dimension': adds driving dimensions only without extra geometric relations.

    Returns the compiler's per-node report: COMPLETED n/n, or FAILED with a feature-level error
    and how far it got. CAD ops are NOT transactional — on failure partial geometry remains
    (reported, never hidden). The adapter resyncs state_version after every run, so subsequent
    normal tools keep working. Verify the result objectively (analyze_model / compare_parts) —
    never assume."""
    graph_obj, load_err = _load_graph_input(graph, graph_file, base_dir)
    if load_err:
        _fail(f"FAILED | {load_err}")
    if isinstance(graph_obj, dict) and "nodes" not in graph_obj and isinstance(graph_obj.get("ir"), dict):
        _fail(
            "FAILED | VALIDATION_FAILED | received a top-level save_analysis artifact instead of a Feature Graph IR; "
            "pass artifact['ir']['graph'] to submit_feature_graph or call rebuild_from_ir(artifact_path=...)."
        )
    doc_registry = None
    if isinstance(graph_obj, dict) and graph_obj.get("schema_version") == "creo-analysis/1":
        graph_obj, doc_registry, _meta, env_err = _unpack_creo_analysis_envelope(
            graph_obj, source_path=os.path.abspath(graph_file.strip()) if graph_file and graph_file.strip() else ""
        )
        if env_err:
            _fail(f"FAILED | {env_err}")
    elif isinstance(graph_obj, dict) and graph_obj.get("package_schema") == "crosscad-package/1":
        if not (graph_file and graph_file.strip()):
            _fail("FAILED | PACKAGE_REQUIRES_FILE | pass crosscad-package/1 manifest.json via graph_file")
        graph_obj, doc_registry, _meta, pkg_err = _unpack_crosscad_package_manifest(
            graph_obj, os.path.abspath(graph_file.strip())
        )
        if pkg_err:
            _fail(f"FAILED | {pkg_err}")
    if isinstance(graph_obj, dict) and patch_file and patch_file.strip():
        pf_path = os.path.abspath(patch_file.strip())
        if not os.path.isfile(pf_path):
            _fail(f"FAILED | FILE_NOT_FOUND | patch_file not found: {pf_path}")
        try:
            with open(pf_path, "r", encoding="utf-8-sig") as pfh:
                patch_obj = json.load(pfh)
            compiler_dir = os.path.normpath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "compiler", "solidworks")
            )
            if compiler_dir not in sys.path:
                sys.path.insert(0, compiler_dir)
            from pycompiler.ir_schema import apply_ir_patch
            part_key = ""
            if graph_file and graph_file.strip():
                part_key = os.path.splitext(os.path.basename(graph_file.strip()))[0]
                if part_key.lower().endswith(".ir"):
                    part_key = part_key[:-3]
            graph_obj, _ = apply_ir_patch(graph_obj, patch_obj, part_key=part_key)
        except Exception as pex:
            _fail(f"FAILED | INVALID_PATCH | {pf_path}: {pex}")
    if defer_mate_rebuild and isinstance(graph_obj, dict) and not graph_obj.get("defer_mate_rebuild"):
        graph_obj = dict(graph_obj)
        graph_obj["defer_mate_rebuild"] = True
    if isinstance(graph_obj, dict):
        graph_obj = dict(graph_obj)
        if sketch_mode == "frozen":
            graph_obj.setdefault("sketch_mode", "frozen")
        elif sketch_mode == "fully_defined" and "fully_define_sketches" not in graph_obj:
            graph_obj["fully_define_sketches"] = True
        elif sketch_mode == "auto_dimension" and "auto_dimension_sketches" not in graph_obj:
            graph_obj["auto_dimension_sketches"] = True

    text, ok, sv = _run_graph(
        graph_obj, fresh_document,
        close_previous=close_previous,
        checkpoint_path=checkpoint_path,
        resume=resume,
        discard_on_failure=discard_on_failure,
        doc_registry=doc_registry,
    )
    if not ok or text.startswith("FAILED"):
        _fail(text)
    return text + f" | state_version={sv}"


@mcp.tool(structured_output=False)
def create_belt_chain(
    pulleys_json: str,
    use_belt_thickness: bool = False,
    belt_thickness: float = 0.0,
    driving_length: bool = False,
    belt_length: float = 0.0,
    engage_belt: bool = True,
    create_belt_part: bool = False,
    preserve_pose: bool = False,
) -> str:
    """Create a native SolidWorks Belt/Chain assembly feature (IBeltChainFeatureData).

    pulleys_json: JSON array of >= 2 pulley specs:
        [{"component": "<runtime component Name2>", "kind": "face"|"edge", "index": <int>, "flip": false}, ...].
        Each entity should be a cylindrical face or circular edge on an assembly component.
    use_belt_thickness / belt_thickness (meters): optional belt thickness offset.
    driving_length / belt_length (meters): optional fixed driving belt length.
    engage_belt (default True): engage belt transmission (generates belt-derived gear mates).
    create_belt_part (default False): create virtual belt part in the assembly.
    preserve_pose (default False, v0.18.4): snapshot top-level component transforms before creation and
        restore after rebuild so SW's belt solver does not flip driven pulleys 180 deg."""
    params: dict[str, Any] = {
        "pulleys_json": pulleys_json,
        "use_belt_thickness": use_belt_thickness,
        "driving_length": driving_length,
        "engage_belt": engage_belt,
        "create_belt_part": create_belt_part,
    }
    if belt_thickness > 0:
        params["belt_thickness"] = belt_thickness
    if belt_length > 0:
        params["belt_length"] = belt_length
    if preserve_pose:
        params["preserve_pose"] = True
    return _call("create_belt_chain", params)


@mcp.tool(structured_output=False)
def step_to_sldprt(
    step_path: str,
    out_sldprt: str = "",
    sketch_mode: Literal["frozen", "auto_dimension", "fully_defined"] = "fully_defined",
    verify_gates: bool = True,
    reference_sldprt: str = "",
    inspect_assembly: bool = False,
) -> str:
    """One-click STEP -> native editable SolidWorks .SLDPRT reverse pipeline (v0.22.0 Phase 4, L4/L5).

    Runs pure-Rust quiddity 0.7.3 (zero LoadFile4 COM instability) to recognize turned bodies
    (revolve), prismatic plates/steps/pockets/slots/polygonal sockets, circular/counterbore/
    countersink holes, fillets, and chamfers, then compiles the Feature Graph IR natively via
    submit_feature_graph (default sketch_mode='fully_defined' for L5 driving sketch dimensions)
    and optionally audits Gate D (native tree), Gate E (dimension editability), and Gate F (reload).

    For multi-part STEP assemblies (or when inspect_assembly=True), inspects quiddity.parts()
    with zero COM calls and returns the portable assembly_ir_skeleton (13-element MCP transforms
    in meters) + per-part manifest instead of forcing a single-part build.

    step_path: absolute path to a .STEP/.STP file.
    out_sldprt (optional): output .SLDPRT path; blank builds in an unsaved SolidWorks part.
    sketch_mode (default 'fully_defined'): 'fully_defined' (L5), 'auto_dimension', or 'frozen' (L4).
    verify_gates (default True): run Gate D/E/F verification after build.
    reference_sldprt (optional): reference .SLDPRT for strict_extended + coincidence_transform compare.
    inspect_assembly (default False): force multi-part assembly skeleton inspection without building."""
    if not step_path or not os.path.isfile(step_path):
        _fail(f"FAILED | FILE_NOT_FOUND | STEP file not found: {step_path}")
    step_path = _norm_long_path(step_path)
    if out_sldprt:
        out_sldprt = _norm_long_path(out_sldprt)
    if reference_sldprt:
        reference_sldprt = _norm_long_path(reference_sldprt)

    cad_planner_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "cad-planner"))
    if cad_planner_dir not in sys.path:
        sys.path.insert(0, cad_planner_dir)

    from step_reverse.pipeline import run_step_to_sldprt as _run_step_pipeline
    from step_reverse.quiddity_adapter import extract_step_assembly_skeleton as _extract_asm_skel

    if inspect_assembly:
        skel = _extract_asm_skel(step_path)
        if skel.get("error"):
            _fail(f"FAILED | STEP_ASSEMBLY_INSPECT_FAILED | {skel['error']}")
        return "COMPLETED | mode=assembly_skeleton | " + json.dumps(skel, ensure_ascii=False)

    # Auto-detect multi-part STEP assemblies before single-part build to avoid mixing bodies.
    try:
        skel_probe = _extract_asm_skel(step_path)
        if skel_probe.get("available") and skel_probe.get("is_multi_part"):
            return (
                "COMPLETED | mode=multi_part_assembly_skeleton | "
                "Multi-part STEP detected; use per-part reverse or save_body_as_part with this assembly_ir_skeleton | "
                + json.dumps(skel_probe, ensure_ascii=False)
            )
    except Exception:
        pass

    live_sw_version = "unknown"
    try:
        h_info = get_health()
        if isinstance(h_info, dict) and h_info.get("swVersion"):
            live_sw_version = str(h_info["swVersion"])
    except (ExecutionLayerError, OSError, ValueError):
        pass
    report = _run_step_pipeline(
        sys.modules[__name__],
        step_path,
        out_sldprt=out_sldprt,
        reference_sldprt=reference_sldprt or None,
        sketch_mode=sketch_mode,
        verify_gates=verify_gates,
        sw_version=live_sw_version,
    )
    if not report.get("supported", True) and not report.get("ir_draft"):
        _fail("FAILED | STEP_UNSUPPORTED | " + json.dumps(report, ensure_ascii=False))
    verdict = (report.get("geometry") or {}).get("verdict") or "UNVERIFIED"
    level = report.get("achieved_level") or "UNVERIFIED"
    if verdict == "FAIL" and (report.get("geometry") or {}).get("error"):
        _fail("FAILED | STEP_BUILD_FAILED | " + json.dumps(report, ensure_ascii=False))
    return f"COMPLETED | level={level} | verdict={verdict} | " + json.dumps(report, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tool-surface normalisation (prompt cost)
# ---------------------------------------------------------------------------
def _normalize_tool_surface() -> None:
    """Undo three SDK artefacts that ride in the tools/list prompt on every turn.

    1. Docstrings keep their source indentation (the SDK does not dedent them).
    2. Every parameter gets an auto-generated `title` that just re-spells its own name.
    3. `additionalProperties` is absent, so a typo'd param name is not rejected by the
       schema — the P0.4 stance is to reject at the MCP layer, before any REST/COM
       round-trip, so put it back.

    `Tool.description` / `Tool.parameters` are plain mutable fields that `list_tools()`
    reads at call time, so one pass after registration is enough. Without this the payload
    is ~9% larger than the FastMCP surface it replaced; with it, ~2% smaller.

    Touches `mcp._tool_manager` (private). The public alternative is the `middleware`
    hook, which the SDK marks provisional — revisit if this breaks on an SDK bump; the
    schema-contract test is what catches it.
    """
    for tool in mcp._tool_manager.list_tools():
        if tool.description:
            tool.description = inspect.cleandoc(tool.description)
        schema = tool.parameters
        if isinstance(schema, dict):
            schema.pop("title", None)
            for prop in (schema.get("properties") or {}).values():
                if isinstance(prop, dict):
                    prop.pop("title", None)
            schema.setdefault("additionalProperties", False)


_normalize_tool_surface()

import discovery as _discovery  # noqa: E402
_DISCOVERY_CATALOG = _discovery.apply_discovery_mode(mcp, normalize_fn=_normalize_tool_surface)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    mcp.run()
