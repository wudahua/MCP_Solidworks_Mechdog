# Subskill: CNC Pocket Fillets & Edge Chamfers (`fillet-chamfer-cnc`)

> **Mainline Rule**: Model base solids, pockets, fillets, and chamfers through `submit_feature_graph` (Feature Graph IR) with deterministic `edge_anchor` midpoints (`near: [x, y, z]` in **METERS**). Never guess arbitrary `edge_indices` when building in IR.

---

## 1. CNC Machinability Rules

| Feature | Recommended Standard | Engineering Rationale |
|---|---|---|
| Internal vertical pocket corners | `R >= R_endmill + 0.5 mm` (typical `R3.0`, `R4.0`, `R5.0`, `R6.0`) | Prevents endmill chatter and full-slot engagement at sharp 90° corners |
| Pocket depth-to-radius ratio | `Depth <= 4 × R_corner` (ideally `<= 3 × R_corner`) | Avoids excessive tool deflection and long-reach endmills |
| Outer edge deburring chamfer | `C0.5 × 45°` or `C1.0 × 45°` (`distance: 0.0005` or `0.001`, `angle: 0.785398`) | Removes sharp burrs cleanly with a standard 90° spot/chamfer mill |
| Mating/lead-in chamfer | `C1.5` – `C2.0 × 45°` | Aids assembly alignment without weakening wall sections |

### Golden Feature-Tree Ordering (Tree Order Is Law)
1. Primary solid body (`box` or `sketch` + `extrude` boss)
2. Pockets, slots, and holes (`sketch` + `extrude` cut)
3. **Large internal fillets first** (e.g. `R4.0` pocket corners)
4. **Smaller fillets second** (if any)
5. **Outer edge chamfers last** (e.g. `C1.0 × 45°` top perimeter)

Applying chamfers before fillets or small fillets before large fillets frequently consumes adjacent edges and causes `REFERENCE_UNRESOLVED` or SolidWorks rebuild failures.

---

## 2. IR-Native Build Pattern (Preferred)

- **3D Edge Fillet (`fillet`)**:
  - `radius` in meters (`> 0`).
  - `edges`: list of `{ "near": [x, y, z], "hint": "..." }` where `near` is the exact midpoint of each target edge in the **pre-fillet** geometry state.
- **3D Edge Chamfer (`chamfer`)**:
  - `chamfer_type`: `"distance_angle"` (default; `angle` in **RADIANS**, `45° = 0.785398`) or `"distance_distance"` (`distance` + `distance2`, optional `flip`).
  - `edges`: list of `{ "near": [x, y, z], "hint": "..." }` in the **pre-chamfer** geometry state.

Reference validated IR template: `cad-planner/subskills/fillet-chamfer-cnc/examples/cnc_pocket_fillet_chamfer.ir.json`.

---

## 3. Failure Recovery & Durable References

1. If `fillet` or `chamfer` fails with `REFERENCE_AMBIGUOUS` or `REFERENCE_UNRESOLVED`:
   - Inspect live edge midpoints via `analyze_model(include_edges=true)` or `capture_reference_evidence`.
   - Use `resolve_durable_reference` when re-targeting edges after an upstream parameter edit.
2. If a multi-edge fillet fails in SolidWorks:
   - Split into separate `fillet` nodes grouped by edge family (vertical pocket corners vs horizontal floor edges) and verify `radius < 0.45 × min_adjacent_wall_thickness`.

---

## 4. Capability Boundaries

- Constant-radius, conic, and full-round (`mode: "full_round"` + `face_sets`) `fillet` as well as `distance_angle` / `distance_distance` `chamfer` (including `edge_indices`, `edge_conditions`, and `direct_edge_coords`) are fully covered in IR.
- Variable-radius fillets and setback fillets are NOT in the current IR vocabulary — verify against `get_capability_registry`.
