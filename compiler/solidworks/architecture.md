# compiler/solidworks — Architecture

Role: **Deterministic CAD Compiler (SolidWorks-specific)**

This layer sits **between the Feature Graph IR and the Execution Layer**. It is **deterministic — it contains NO LLM and NO AI calls.** It is the "second planner," but a deterministic, reproducible one (this is intentional, not the thing we were avoiding — what we avoid is a *second LLM* re-doing the host model's reasoning).

```
Feature Graph IR  ──▶  compiler/solidworks  ──▶  Execution Layer (REST)  ──▶ SolidWorks
                       (compiler + resolver)
```

## Responsibilities

- Lower a validated CAD-neutral **Feature Graph IR** into an ordered sequence of concrete execution-layer tool calls (`create_sketch`, `add_sketch_entity`, `extrude_feature`, …).
- **Reference resolution** (the hard, make-or-break part): turn semantic references — `top_face`, `center`, `concentric to edge X` — into concrete coordinates / selectors against the **live B-rep state**, by querying `verify_state` / `analyze_model`.
- **Geometric validation** at compile/exec time: referenced face exists after prior features, hole fits, a selector resolves to exactly one entity.
- Map low-level execution failures back up to a **feature-level** error the Planner/host can reason about (so recovery isn't lost below the IR).

## Constraints

- No SolidWorks COM access (only the Execution Layer touches COM).
- No MCP. The compiler calls the Execution Layer over **plain REST** — MCP is the *top* boundary (host → IR), never an internal transport.
- Deterministic: same IR + same starting state ⇒ same tool sequence.
- SolidWorks-specific. A different CAD backend = a different compiler (e.g. `fusion-compiler`), with the IR and `cad-planner` unchanged.

## Internal modules (target)

| Module | Job |
|---|---|
| Lowering | IR node → ordered tool calls for a fixed feature vocabulary |
| Reference Resolver | semantic ref → concrete selector/coords via live state queries — **isolate ruthlessly; this is where the project lives or dies** |
| Geometric Validator | compile/exec-time feasibility checks |
| Failure Mapper | low-level tool error → feature-level error |

## Status

**Implemented as `pycompiler/`.** A pure Python package behind an injected
`ExecutionPort` (no MCP, no COM, no HTTP of its own) that runs in-process in the adapter today
and is extractable to a standalone service later. Modules map to the table above:
`lowering.py`, `resolver.py` (geometric anchors + normal/finite-bbox/cone face scoring),
`ir_schema.py` (structural validation), `compiler.py` (orchestration + feature-level failure
mapping), with an offline test suite (`pycompiler/tests/`, fake port — runs in CI, no
SolidWorks needed). Both `submit_feature_graph` and `rebuild_from_ir` are live in production
and run this same compiler.

For Cross-CAD `crosscad-ir/1.0` replay, `pycompiler/` additionally supports:
- `sketch_normal_reference="ir_frame"` (with `prefer_plane`) automatic normal compensation and `sketch_mode="frozen"` raw constraint/dimension bypass;
- `fillet_policy="verified"` geometric coverage proof (`ABSORBED` / `ALREADY_APPLIED`), smooth-rail exclusion, prior-endcap bridge clamping, and `FALLBACK_NO_PROPAGATE` / `FALLBACK_PROPAGATE_REQUIRED` retry;
- pre-write checkpoint v2 (`pending_node`, `operation_id`, `document`, `server_instance`, `graph_sha256`, `sketch_frames`) with post-restart live feature-tree reconciliation (`COMPLETED_RECONCILED`);
- declarative external patch ledgers (`apply_ir_patch` / `patch_file`), dependency analysis, and `plan_safe_slices` cross-batch persistence.
