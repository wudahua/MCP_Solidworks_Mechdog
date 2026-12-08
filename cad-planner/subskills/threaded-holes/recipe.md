# Subskill: Metric Threaded Holes & Counterbores (`threaded-holes`)

> **Mainline Rule**: Always model hole geometry through `submit_feature_graph` (Feature Graph IR) and verify with `validate_part_reconstruction` / `analyze_model`. Units in Feature Graph IR are **METERS** (`1 mm = 0.001 m`).

---

## 1. ISO Metric Coarse Thread Reference Table (GB/T 196 / ISO 261)

| Nominal | Pitch (mm) | Tap Drill Ø (mm) | Tap Drill Ø (m) | Clearance Ø Medium GB/T 5277 (mm) | SHCS Counterbore Ø × Depth (mm) | Min Effective Thread Depth (Steel / Al) |
|---|---:|---:|---:|---:|---|---|
| M3 | 0.50 | 2.5 | `0.0025` | 3.4 | Ø6.0 × 3.4 | 3.0 mm / 5.0 mm |
| M4 | 0.70 | 3.3 | `0.0033` | 4.5 | Ø7.5 × 4.4 | 4.0 mm / 6.5 mm |
| M5 | 0.80 | 4.2 | `0.0042` | 5.5 | Ø9.0 × 5.4 | 5.0 mm / 8.0 mm |
| M6 | 1.00 | 5.0 | `0.0050` | 6.6 | Ø10.5 × 6.4 | 6.0 mm / 10.0 mm |
| M8 | 1.25 | 6.8 | `0.0068` | 9.0 | Ø14.0 × 8.6 | 8.0 mm / 13.0 mm |
| M10 | 1.50 | 8.5 | `0.0085` | 11.0 | Ø17.0 × 10.6 | 10.0 mm / 16.0 mm |
| M12 | 1.75 | 10.2 | `0.0102` | 13.5 | Ø19.5 × 12.6 | 12.0 mm / 19.0 mm |
| M16 | 2.00 | 14.0 | `0.0140` | 17.5 | Ø25.5 × 16.6 | 16.0 mm / 25.0 mm |
| M20 | 2.50 | 17.5 | `0.0175` | 22.0 | Ø31.5 × 20.6 | 20.0 mm / 32.0 mm |

### Blind Tap-Drill Depth Rule
- Total drilled depth `L_drill = L_thread + 3 × Pitch` (leaves bottom-tap lead clearance).
- Minimum remaining bottom wall thickness `>= 0.35 × D` (at least `2.0 mm` for CNC aluminum plates).
- Minimum edge distance from hole center to part edge `>= 1.5 × D`.

---

## 2. IR-Native Build Pattern (Preferred)

1. **Base Solid**: `box` or `sketch` + `extrude` (`operation: "boss"`).
2. **Tap-Drill Blind Bore**: `sketch` on the top datum offset (`ref: {datum: "top", offset: <plate_thickness_m>}`) with a `circle` of `diameter = tap_drill_m`, immediately followed by `extrude` (`operation: "cut"`, `end: "blind"`, `depth: L_drill_m`, `reversed: true` when cutting downward from top `+Y`).
3. **Counterbore (optional)**: Second `sketch` on the same top offset with `diameter = cbore_d_m`, followed by `extrude` (`operation: "cut"`, `end: "blind"`, `depth: cbore_depth_m`, `reversed: true`).
4. **Through Clearance Hole**: Use `extrude` (`operation: "cut"`, `end: "through_all"`, `reversed: true`) or the `hole` shorthand node for centered through-holes.
5. **Hole Arrays**: Use `linear_pattern` (note: single-direction per node; compose a 2D grid as a `linear_pattern` seeded on an earlier `linear_pattern`) or `circular_pattern` (axis from two datums, e.g. `["front", "right"]` for Y-axis).

Reference validated IR template: `cad-planner/subskills/threaded-holes/examples/m6_blind_hole_plate.ir.json`.

---

## 3. Capability Boundaries (Do NOT Hallucinate Unsupported IR Nodes)

- **Do NOT invent** `hole_wizard` or `helix_thread` IR node types — they are outside `feature-graph.schema.json`.
- **Do NOT cut helical 3D threads** on routine mounting plates (heavy B-rep cost and slow rebuilds). Model the exact tap-drill cylinder so mass/volume/bounding-box validation remains deterministic.
- Query `get_capability_registry` before promising Hole Wizard metadata or cosmetic thread callouts.

---

## 4. Verification Checklist

1. Validate graph offline via `validate_ir` before `submit_feature_graph`.
2. Verify plate thickness > blind hole depth (no unintended breakthrough).
3. Run `analyze_model` or `validate_part_reconstruction` to confirm `body_count == 1`, expected bounding box, and volume delta matching `N × π × (d/2)² × depth`.
