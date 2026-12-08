# Native Surface Loft, Knit-to-Solid, Thicken & Curved References (`surface-loft-knit`)

Use this recipe when building freeform surfaces, twisted blades, hulls, pipes, springs, or curved-face durable references through Mechdog's deterministic `submit_feature_graph` mainline (`v0.2.2+`, verified on SolidWorks 2024 SP4 across R17–R22).

---

## 1. Golden Patterns (Live-Verified on SolidWorks 2024 SP4)

### Pattern A: Symmetric Open-Loft Shell → Watertight Solid (Bulbous Bow / Fairing)
1. Author open half-sections on parallel offset planes (`ref: {"datum": "front", "offset": ...}`) using `spline` through-points (for NURBS control polygons from external specs, sample 15–30 exact curve points via de Boor evaluation rather than passing raw control points).
2. Add a final `sketch` with a single `{"kind": "point", "x": ..., "y": ...}` if the nose converges to a sharp/rounded tip.
3. Build the half-shell with `surface_loft` (optionally add `sketch_3d` / `sketch` `guide_curves`).
4. Mirror the sheet body across the symmetry datum plane using `mirror_body` (`knit_surfaces: false`).
5. Cap open planar ends with `surface_planar` referencing a closed planar sketch (for symmetric spline caps, draw the starboard spline + reversed mirrored port spline in one sketch so endpoints match identically).
6. Close into a single watertight solid with `knit_surface` (`try_to_form_solid: true`).

### Pattern B: Open Surface Extrude → Uniform Wall Solid (`thicken`)
- Draw an open curve (`arc` / `spline` / `line` chain) → `surface_extrude` → `thicken` (`side: "side1" | "side2" | "both"`, `thickness > 0` in meters).

### Pattern C: Twisted Solid Loft with Exact Tangency (Propeller / Blade)
- Use `loft` with `maintain_tangency: true`, `start_tangency` / `end_tangency`, `start_tangent_length`, `reverse_start_tangent`, `reverse_end_tangent`.
- **Critical SolidWorks tangency distinction** (verified on Drone Blade P03, 0.008% volume accuracy):
  - `"default"` → `ILoftFeatureData` code `6` (`swBoundaryBossTangency_Default` applied via `ModifyDefinition`). Use this for SolidWorks UI's default smooth spline tangency.
  - `"normal_to_profile"` → code `1` (forces perpendicular departure from the sketch plane; can over-bulge narrow twisted sections if `default` was intended).
- **Feature-order rule**: If a blade root overlaps a central hub bore, cut the central bore **AFTER** the `loft` (otherwise `merge_result: true` fills the bore).
- **Full-round tip fillet rule**: When a fillet radius equals *exactly* half the local wall thickness (`2 * R == thickness`, e.g., `R=1.27 mm` on a `2.54 mm` tip), Parasolid may reject the zero-width degenerate face; leave a `1 µm` clearance (`0.001269 m`) to preserve `< 0.001%` geometry fidelity without kernel collapse.

### Pattern D: 3D Pipes & Springs (`sketch_3d` + `helix` + `sweep`)
- Constant-diameter pipes/railings: `sketch_3d` path → `sweep` with `circular_diameter > 0` (omit `sketch`).
- Helical springs: circle `sketch` → `helix` (`pitch_and_revolution` / `height_and_revolution` / `height_and_pitch`) → `sweep` (`path: "<helix_id>"`).

---

## 2. Verification & Curved Durable References (`r9-evidence/1`)

- **Bounding Box on B-Spline bodies**: `analyze_model("geometry")` uses 6-direction `IBody2.GetExtremePoint` (eliminating 1–2.5 mm NURBS control-point convex-hull inflation from `GetBodyBox`).
- **Pure-surface validation**: When `bodies == 0` and `surface_body_count > 0`, `validate_part_reconstruction` marks `mass.volume_m3` and `mass.cg.*` as `NOT_APPLICABLE` while still strictly checking `surface_area_m2` and `bbox.*`.
- **Curved durable references (Cylinder / B-Spline / Circle Edge)**:
  1. Save the PART to disk (`save_document`).
  2. Call `capture_reference_evidence(include_curved=True)` → returns `r9-evidence/1` (cylinder axis/radius, B-Spline 3×3 UV point/normal samples, and seam-angle-invariant circle edges).
  3. Call `build_reference_request(evidence_json, entity_kind, source_index, role=...)` → returns `r9-request/1`.
  4. Call `resolve_durable_reference(request_json)` → pass the returned `reference_guard` into dependent writes (`add_edge_feature` / `create_sketch`).

---

## 3. Reference Example

See `examples/half_hull_knit_solid.ir.json` for a validated `submit_feature_graph` IR demonstrating `surface_loft` + `mirror_body` + `surface_planar` + `knit_surface(try_to_form_solid=True)`.
