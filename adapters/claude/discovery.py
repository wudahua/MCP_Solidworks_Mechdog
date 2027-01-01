"""Optional MCP search-discovery surface for MCP_Solidworks_Mechdog (v0.1.6+).

Controlled by `MECHDOG_MCP_DISCOVERY`:
  - `full`   (default): expose all catalog tools directly (100% backwards compatible).
  - `search` (Option B — IR mainline pinned, 5 tools):
      Keep `ensure_ready` and `submit_feature_graph` pinned on the top-level
      `tools/list` surface alongside 3 meta-tools:
        * `mechdog_search_tools(query, category?, limit=10)`
        * `mechdog_describe_tool(tool_name)`
        * `mechdog_call_tool(tool_name, arguments_json="{}")`

All normalized catalog tools remain in an immutable internal catalog. Invoking any
tool through `mechdog_call_tool` enforces `additionalProperties=False`, full
Pydantic `Literal`/`Field` validation, `structured_output=False`, and `ToolError`
propagation identical to `full` mode.
"""
from __future__ import annotations

import inspect
import json
import os
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Optional

from mcp import types as mcp_types
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

_MCP_CONTENT_BLOCK_TYPES = tuple(
    t
    for t in (
        getattr(mcp_types, "TextContent", None),
        getattr(mcp_types, "ImageContent", None),
        getattr(mcp_types, "AudioContent", None),
        getattr(mcp_types, "EmbeddedResource", None),
        getattr(mcp_types, "ResourceLink", None),
    )
    if t is not None
)


def _is_mcp_content_result(value: Any) -> bool:
    """Return True for MCP CallToolResult or content-block values that must pass through verbatim."""
    call_result_cls = getattr(mcp_types, "CallToolResult", None)
    if call_result_cls is not None and isinstance(value, call_result_cls):
        return True
    if _MCP_CONTENT_BLOCK_TYPES and isinstance(value, _MCP_CONTENT_BLOCK_TYPES):
        return True
    if isinstance(value, (list, tuple)) and len(value) > 0 and _MCP_CONTENT_BLOCK_TYPES:
        return all(isinstance(item, _MCP_CONTENT_BLOCK_TYPES) for item in value)
    return False

DISCOVERY_ENV_VAR = "MECHDOG_MCP_DISCOVERY"
PINNED_TOOLS = ("ensure_ready", "submit_feature_graph")
META_TOOLS = ("mechdog_search_tools", "mechdog_describe_tool", "mechdog_call_tool")

TOOL_CATEGORIES: dict[str, str] = {
    # bootstrap & document lifecycle (10)
    "ensure_ready": "bootstrap",
    "server_info": "bootstrap",
    "open_document": "bootstrap",
    "open_new_part": "bootstrap",
    "open_new_assembly": "bootstrap",
    "activate_document": "bootstrap",
    "save_document": "bootstrap",
    "close_document": "bootstrap",
    "export_document": "bootstrap",
    "batch_export": "bootstrap",
    "verify_state": "bootstrap",
    "list_documents": "bootstrap",
    "get_operation_status": "bootstrap",
    # IR mainline, validation, repair, capability & Stage 4 governance (13)
    "submit_feature_graph": "ir_primary",
    "rebuild_from_ir": "ir_primary",
    "validate_ir": "ir_primary",
    "attach_ir": "ir_primary",
    "save_analysis": "ir_primary",
    "validate_part_reconstruction": "ir_primary",
    "run_bounded_repair": "ir_primary",
    "get_capability_registry": "ir_primary",
    "compile_evidence_context": "ir_primary",
    "compute_cost_report": "ir_primary",
    "build_run_record": "ir_primary",
    "compare_replay_runs": "ir_primary",
    "get_recipe": "ir_primary",
    "step_to_sldprt": "ir_primary",
    # sketch (10)
    "create_sketch": "sketch",
    "create_3d_sketch": "sketch",
    "edit_sketch": "sketch",
    "exit_sketch": "sketch",
    "add_sketch_entity": "sketch",
    "add_3d_sketch_entity": "sketch",
    "add_sketch_entities": "sketch",
    "delete_sketch_entity": "sketch",
    "add_sketch_constraint": "sketch",
    "add_dimension": "sketch",
    "modify_dimension": "sketch",
    # surface & 3D curves (3)
    "create_helix": "surface",
    "surface_feature": "surface",
    "surface_finish_feature": "surface",
    # part features (9)
    "extrude_feature": "part_feature",
    "add_edge_feature": "part_feature",
    "create_pattern": "part_feature",
    "create_rib": "part_feature",
    "create_hole_wizard": "part_feature",
    "shell_feature": "part_feature",
    "edit_feature": "part_feature",
    "delete_feature": "part_feature",
    "add_reference_geometry": "part_feature",
    "set_part_material": "part_feature",
    "set_body_appearance": "part_feature",
    "set_component_appearance": "assembly",
    "save_body_as_part": "part_feature",
    "recognize_features": "inspection",
    "capture_view": "inspection",
    # sheet metal (1)
    "sheet_metal_feature": "sheet_metal",
    # assembly (7)
    "insert_component": "assembly",
    "insert_components": "assembly",
    "create_component_pattern": "assembly",
    "add_mate": "assembly",
    "add_mates": "assembly",
    "create_belt_chain": "assembly",
    "set_component_fixed": "assembly",
    "set_component_transform": "assembly",
    "analyze_assembly": "assembly",
    "compare_assemblies": "assembly",
    # drawing (12)
    "create_drawing": "drawing",
    "add_drawing_view": "drawing",
    "add_section_view": "drawing",
    "add_flat_pattern_view": "drawing",
    "add_drawing_dimension": "drawing",
    "auto_dimension_drawing": "drawing",
    "add_hole_callout": "drawing",
    "auto_center_marks": "drawing",
    "analyze_drawing": "drawing",
    "analyze_slddrw_test": "drawing",
    "build_drawing_evidence": "drawing",
    "validate_drawing_evidence": "drawing",
    # durable references & selection (4)
    "capture_reference_evidence": "reference",
    "build_reference_request": "reference",
    "resolve_durable_reference": "reference",
    "get_selection": "reference",
    # inspection & comparison (2)
    "analyze_model": "inspection",
    "compare_parts": "inspection",
}

VALID_CATEGORIES = (
    "bootstrap",
    "ir_primary",
    "sketch",
    "part_feature",
    "surface",
    "sheet_metal",
    "assembly",
    "drawing",
    "reference",
    "inspection",
)

# Bilingual query expansion for Chinese/English CAD terms.
_SYNONYM_MAP: dict[str, tuple[str, ...]] = {
    "螺纹": ("hole", "callout", "extrude", "cut", "thread"),
    "孔": ("hole", "callout", "extrude", "cut", "pattern"),
    "圆角": ("fillet", "edge", "add_edge_feature"),
    "倒角": ("chamfer", "edge", "add_edge_feature"),
    "草图": ("sketch", "create_sketch", "add_sketch_entity"),
    "拉伸": ("extrude", "extrude_feature", "submit_feature_graph"),
    "阵列": ("pattern", "create_pattern"),
    "抽壳": ("shell", "shell_feature"),
    "异形孔": ("hole_wizard", "create_hole_wizard"),
    "螺纹孔": ("tap", "create_hole_wizard"),
    "筋": ("rib", "create_rib"),
    "钣金": ("sheet_metal", "sheet_metal_feature", "flat_pattern"),
    "装配": ("assembly", "component", "mate"),
    "配合": ("mate", "add_mate"),
    "工程图": ("drawing", "view", "dimension", "section"),
    "校验": ("validate", "compare", "verify", "validate_part_reconstruction"),
    "验证": ("validate", "compare", "verify", "validate_part_reconstruction"),
    "修复": ("repair", "run_bounded_repair"),
    "逆向": ("analysis", "save_analysis", "rebuild_from_ir", "analyze_model"),
    "重建": ("rebuild", "rebuild_from_ir", "submit_feature_graph"),
    "锚点": ("reference", "durable", "capture_reference_evidence", "resolve_durable_reference"),
    "引用": ("reference", "durable", "capture_reference_evidence", "resolve_durable_reference"),
    "材料": ("material", "set_part_material"),
    "导出": ("export", "export_document", "batch_export"),
    "能力": ("capability", "get_capability_registry"),
    "证据": ("evidence", "compile_evidence_context", "capture_reference_evidence"),
    "曲面": ("surface", "surface_feature", "surface_finish_feature", "loft", "sweep", "helix", "3d"),
    "螺旋": ("helix", "create_helix", "sweep"),
    "引导线": ("guide", "loft", "sweep", "extrude_feature", "surface_feature"),
    "3d草图": ("3d_sketch", "create_3d_sketch", "add_3d_sketch_entity"),
    "缝合": ("knit", "surface_finish_feature", "surface"),
    "加厚": ("thicken", "surface_finish_feature", "surface"),
    "平面曲面": ("planar", "surface_feature", "surface"),
    "体镜像": ("mirror_body", "surface_finish_feature", "mirror"),
    "布尔": ("combine", "surface_finish_feature", "add", "subtract", "common"),
    "组合": ("combine", "surface_finish_feature"),
    "回执": ("operation", "status", "get_operation_status"),
    "超时": ("operation", "status", "get_operation_status"),
}


@dataclass(frozen=True)
class CatalogEntry:
    name: str
    category: str
    summary: str
    description: str
    parameters: dict[str, Any]
    pinned: bool
    tool_obj: Any


class ToolCatalog:
    """Read-only snapshot of all normalized MCP tools for search/describe/call."""

    def __init__(self, entries: dict[str, CatalogEntry]) -> None:
        self._entries = entries

    @classmethod
    def from_mcp(cls, mcp_server: Any) -> "ToolCatalog":
        entries: dict[str, CatalogEntry] = {}
        for tool in mcp_server._tool_manager.list_tools():
            desc = inspect.cleandoc(tool.description or "")
            summary = desc.splitlines()[0].strip() if desc else ""
            params = tool.parameters if isinstance(tool.parameters, dict) else {}
            category = TOOL_CATEGORIES.get(tool.name, "part_feature")
            entries[tool.name] = CatalogEntry(
                name=tool.name,
                category=category,
                summary=summary,
                description=desc,
                parameters=params,
                pinned=tool.name in PINNED_TOOLS,
                tool_obj=tool,
            )
        return cls(entries)

    def names(self) -> list[str]:
        return sorted(self._entries)

    def get(self, name: str) -> Optional[CatalogEntry]:
        return self._entries.get(name)

    def search(
        self,
        query: str = "",
        category: Optional[str] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        q_raw = (query or "").strip().lower()
        tokens = [t for t in re.split(r"[\s,;/|]+", q_raw) if t]
        expanded: list[str] = list(tokens)
        for zh_key, en_terms in _SYNONYM_MAP.items():
            if zh_key in q_raw:
                expanded.extend(en_terms)
        # De-duplicate while preserving order.
        terms = list(dict.fromkeys(expanded))

        scored: list[tuple[int, str, CatalogEntry]] = []
        for entry in self._entries.values():
            if category and entry.category != category:
                continue
            name_l = entry.name.lower()
            cat_l = entry.category.lower()
            desc_l = entry.description.lower()
            params_l = " ".join((entry.parameters.get("properties") or {}).keys()).lower()

            if not terms:
                score = 10 if entry.category == "ir_primary" else (5 if entry.pinned else 1)
            else:
                score = 0
                for term in terms:
                    if term == name_l:
                        score += 100
                    elif term in name_l:
                        score += 40
                    if term == cat_l:
                        score += 25
                    elif term in cat_l:
                        score += 12
                    if term in params_l:
                        score += 10
                    if term in desc_l:
                        score += 6
                if score == 0:
                    continue
                if entry.category == "ir_primary":
                    score += 8
                if entry.pinned:
                    score += 4
            scored.append((score, entry.name, entry))

        scored.sort(key=lambda item: (-item[0], item[1]))
        out: list[dict[str, Any]] = []
        for _score, _name, entry in scored[: max(1, min(limit, max(len(self._entries), 1)))]:
            out.append(
                {
                    "name": entry.name,
                    "category": entry.category,
                    "pinned": entry.pinned,
                    "summary": entry.summary,
                    "required_params": list(entry.parameters.get("required") or []),
                }
            )
        return out


def get_discovery_mode() -> str:
    raw = (os.getenv(DISCOVERY_ENV_VAR) or "full").strip().lower()
    return "search" if raw == "search" else "full"


def apply_discovery_mode(
    mcp_server: Any,
    *,
    mode: Optional[str] = None,
    normalize_fn: Optional[Any] = None,
) -> Optional[ToolCatalog]:
    """Configure `mcp_server` for `full` (no-op) or `search` (5-tool IR-pinned) mode.

    Returns the captured `ToolCatalog` when `search` mode is activated, else `None`.
    """
    active_mode = (mode or get_discovery_mode()).strip().lower()
    if active_mode != "search":
        return None

    catalog = ToolCatalog.from_mcp(mcp_server)
    tm = mcp_server._tool_manager

    # Remove all non-pinned tools from the exposed tools/list surface.
    for name in catalog.names():
        if name not in PINNED_TOOLS:
            tm.remove_tool(name)

    @mcp_server.tool(structured_output=False)
    def mechdog_search_tools(
        query: str = "",
        category: Optional[
            Literal[
                "bootstrap",
                "ir_primary",
                "sketch",
                "part_feature",
                "surface",
                "sheet_metal",
                "assembly",
                "drawing",
                "reference",
                "inspection",
            ]
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 10,
    ) -> str:
        """Search the full Mechdog tool catalog by keyword or category (supports EN/ZH terms).

        Use this in `search` discovery mode before calling `mechdog_describe_tool` and
        `mechdog_call_tool`. Note that `ensure_ready` and `submit_feature_graph` are already
        pinned directly on the top-level tool surface — prefer `submit_feature_graph` for
        all routine part/assembly creation."""
        matches = catalog.search(query=query, category=category, limit=limit)
        payload = {
            "mode": "search",
            "total_catalog_tools": len(catalog.names()),
            "pinned_tools": list(PINNED_TOOLS),
            "query": query,
            "category": category,
            "count": len(matches),
            "tools": matches,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @mcp_server.tool(structured_output=False)
    def mechdog_describe_tool(tool_name: str) -> str:
        """Return the full docstring and JSON input schema for any tool in the Mechdog catalog."""
        entry = catalog.get(tool_name)
        if entry is None:
            raise ToolError(
                f"FAILED | UNKNOWN_TOOL | '{tool_name}' is not in the Mechdog tool catalog. "
                "Call mechdog_search_tools to find valid tool names."
            )
        payload = {
            "name": entry.name,
            "category": entry.category,
            "pinned": entry.pinned,
            "description": entry.description,
            "inputSchema": entry.parameters,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @mcp_server.tool(structured_output=False)
    async def mechdog_call_tool(
        tool_name: str,
        arguments_json: str = "{}",
    ) -> Any:
        """Invoke any tool from the Mechdog catalog with full schema validation.

        arguments_json: JSON object string mapping parameter names to values (use "{}" for
            no-argument tools). Unknown parameters and Pydantic constraint violations are
            rejected with ToolError before reaching SolidWorks.

        Multimodal MCP results (e.g. capture_view(return_image=True)) are passed through
        verbatim instead of being JSON-serialized."""
        entry = catalog.get(tool_name)
        if entry is None:
            raise ToolError(
                f"FAILED | UNKNOWN_TOOL | '{tool_name}' is not in the Mechdog tool catalog."
            )

        raw = (arguments_json or "").strip()
        if not raw:
            args_dict: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw)
            except Exception as ex:  # noqa: BLE001
                raise ToolError(
                    f"FAILED | INVALID_JSON | arguments_json must be a valid JSON object: {ex}"
                ) from ex
            if not isinstance(parsed, dict):
                raise ToolError(
                    "FAILED | INVALID_ARGUMENTS | arguments_json must decode to a JSON object"
                )
            args_dict = parsed

        # Enforce additionalProperties=False identically to the top-level MCP surface.
        allowed_props = set((entry.parameters.get("properties") or {}).keys())
        unknown = sorted(set(args_dict) - allowed_props)
        if unknown:
            raise ToolError(
                f"FAILED | INVALID_ARGUMENTS | unknown parameter(s) for '{tool_name}': {unknown}. "
                f"Allowed: {sorted(allowed_props)}"
            )

        result = await entry.tool_obj.run(args_dict, context=None, convert_result=False)
        if isinstance(result, str) or _is_mcp_content_result(result):
            return result
        return json.dumps(result, ensure_ascii=False)

    if normalize_fn is not None:
        normalize_fn()

    # Enforce strict extra="forbid" on the 3 meta-tools so unknown top-level parameters
    # (e.g. `arguments` instead of `arguments_json`) are rejected with ToolError instead of
    # being silently ignored by Pydantic's default extra="ignore".
    tm = mcp_server._tool_manager
    for meta_name in META_TOOLS:
        meta_tool = tm.get_tool(meta_name)
        if meta_tool is None:
            continue
        arg_model = getattr(getattr(meta_tool, "fn_metadata", None), "arg_model", None)
        if arg_model is not None and hasattr(arg_model, "model_config"):
            arg_model.model_config = {**arg_model.model_config, "extra": "forbid"}
            arg_model.model_rebuild(force=True)
        if isinstance(getattr(meta_tool, "parameters", None), dict):
            meta_tool.parameters["additionalProperties"] = False

    return catalog


def restore_full_surface(mcp_server: Any, catalog: ToolCatalog) -> None:
    """Restore all catalog tools and remove the 3 meta-tools (used by unit tests)."""
    tm = mcp_server._tool_manager
    for meta in META_TOOLS:
        if tm.get_tool(meta) is not None:
            tm.remove_tool(meta)
    for name in catalog.names():
        if tm.get_tool(name) is None:
            entry = catalog.get(name)
            if entry is not None:
                tm._tools[name] = entry.tool_obj
