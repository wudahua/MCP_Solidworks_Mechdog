# adapters/claude — Architecture

Role: **MCP Adapter / Protocol Bridge (Claude)**

The communication bridge between the AI host (Claude) and the system. Pure translation/routing — no CAD logic, no planning logic.

## The MCP boundary sits at the TOP

This is the key architectural decision: **MCP is the boundary where the AI host meets the system — not an internal transport.**

- **Target (Feature Graph architecture):** the adapter exposes **one** high-level tool, `submit_feature_graph(graph)` (plus a few read-only tools like `verify_state`). The host model (Claude) emits the CAD-neutral IR; everything below the IR (compiler → resolver → execution) is deterministic and is reached over plain REST, **not** MCP.
- **Phase 1 (current, transitional):** the adapter exposes **85** MCP tools (or **5** pinned tools when `MECHDOG_MCP_DISCOVERY=search` is enabled), including low-level tools plus orchestration/reliability tools such as `submit_feature_graph`, `get_operation_status`, `save_analysis`, and `rebuild_from_ir`. The low-level surface collapses further as the IR vocabulary and durable resolver mature.
- **The recipe/contract prose is a RESOURCE surface, not tools** (ADR-069, 2026-07-30): **14** static read-only resources and **2** resource templates over `cad-planner/` (`recipe://usage/*`, `schema://*`). Tools are for *doing*; resources are for *reading* near-static, caller-independent content. The distinction is economic as well as conceptual — a tool's docstring is paid on every turn, a resource's body only when read.

```
Target:   Claude ──MCP: submit_feature_graph(graph)──▶ [adapter] ──REST──▶ compiler ──▶ execution
Phase 1:  Claude ──MCP: 85 tools (5 in search mode)─▶ [adapter] ──REST──▶ execution
          Claude ──MCP: submit_feature_graph / rebuild_from_ir ─(in-process pycompiler)─REST──▶ execution
```

## Responsibilities

- Implement the MCP protocol server (official MCP Python SDK v2 — `MCPServer`, stdio).
- Translate host tool calls into Execution Layer REST requests.
- Generate `operation_id` (UUID4) per call; track `state_version`.
- Recover from HTTP timeouts and HTTP `409` responses via non-blocking `GET /api/tool/operations/{operationId}` receipt polling (`execution_client.py` / `get_operation_status`).
- Map `ExecutionResponse` → MCP result.

## Constraints

- No CAD logic, no planning logic, no COM.
- Provider-specific shell only — the reusable bridge core (id/version/mapping/client) should be factored out so additional adapters (OpenAI, etc.) reuse it instead of re-implementing.

## Model-facing guidance lives HERE, not in the contracts

The host model only ever sees the **MCP tool definition** (docstring → description, type hints → input schema). It does **not** see `tool-schemas.json`. Therefore tool-usage guidance that prevents the model from sending bad data (enums, units, required params, value ranges) must be encoded in the MCP layer — via `Literal` types and Pydantic `Field` constraints — and `tool-schemas.json` must be kept in sync by a contract test, not hand-maintained in parallel (see `tests/test_schema_contract.py`; it runs in CI on every push).
