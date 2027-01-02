# recipe-usage.md — The IR Generation Recipe (usage edition)

**Version: 0.31.0-mechdog** · Owner: cad-planner · Served to the model section-by-section through
**TWO channels reading this same file**: the **`get_recipe(section)` TOOL** — the one the model
can actually call, restored 2026-09-03 (ADR-077) — and the `recipe://usage/<slug>` **MCP
resources**, indexed by `recipe://usage/index` (ADR-069). Resources live in the CLIENT's
action space, not the model's: where a host provides no bridge, the tool is the only way in. This is the
operational rule set for turning an analysis artifact's recipe into a Feature Graph IR (and for
producing reconstructable drawings). Sections are addressed by the slug in each `##` header.

Any IR block written into an artifact MUST record which `recipe_version` produced it
(`ir.generator.recipe_version` in `analysis-artifact.schema.json`).

## contract — Input / output contract

- **Input:** one analysis artifact's `recipe` block (features in tree order, mass_properties,
  geometry counts, parameters table). Optionally live `analyze_model` reads when a detail
  (e.g. an exact sketch profile via `analysis_type='sketch'`) is missing from the artifact.
- **Output:** a Feature Graph IR conforming to `feature-graph.schema.json`
  (see the `schema://feature-graph` resource), written into the artifact's `ir.graph` — plus an
  honest `ir.verification` block (see the `verification` section). Never write a graph without
  a verification status.
- **Never** emit raw tool sequences; the IR is the only output. Lowering belongs to the
  deterministic compiler.

## canonicalization — Rules C1–C7

The same part must always yield the same IR, modulo parameter values:

- **C1 — Tree order is law.** IR nodes follow the artifact's feature order EXACTLY. Never
  reorder, never group "similar" features — overlapping boss/cut results are order-dependent.
- **C2 — Deterministic node ids.** `n1..nN` assigned in tree order. A sketch consumed by the
  next feature gets its own node immediately before the consumer.
- **C3 — Lift parameters, don't inline them.** Every dimension in the artifact's `parameters`
  table is referenced by NAME in the `ir.graph._params` side table
  (`{param_name: {node, field, value_si}}` — additive, ignored by the compiler). Two bolts must
  differ only in parameter values, never in graph shape.
- **C4 — Units and precision.** SI meters, radians internally / degrees at tool boundaries.
  Default reads remain 6 decimals for compatibility; strict reconstruction uses `precision=9`
  (or higher when justified) consistently across sketch/face/edge reads and records it in the artifact.
- **C5 — No silent gaps.** A feature the vocabulary cannot express is NOT skipped quietly: stop
  (or degrade explicitly) and record the gap (`VOCABULARY_GAP` with the missing type named).
- **C6 — Suppressed features** are carried in the recipe but NOT emitted as IR nodes (they add
  no geometry); note them in `notes` so a variant workflow can unsuppress deliberately.
- **C7 — Ground-truth readback for orientation-carrying state.** When a feature's behaviour
  depends on a stored SELECTION or DIRECTION FLAG (a sheet-metal blank's thickness flags, a
  sketched bend's fixed-side pick, any reverse/flip), copy the ORIGINAL feature's own stored
  value — the reader reports them — and never reconstruct "an equivalent" from the resulting
  geometry. Two constructions can be B-rep-identical yet carry opposite intrinsic orientations
  that downstream features are measured against.
- **CrossCAD-IR v1.2.0 interop checklist (before handing off to Creo / CATIA):**
  - Always run `crosscad-ir validate` on any exported `.ir.json` / `crosscad-package/1` before
    sending it to another CAD (expect 0 errors and 0 gaps).
  - **Never manually alter `schema_version` casing** (keep exact lowercase `"crosscad-ir/1.2"`).
  - Always emit explicit `"extrude_direction_basis": "sketch_frame"` and orthonormal `sketch.frame`
    for new Layer 1 exports (never leak topology indices `edge_index`/`edge_indices`/`face_index`
    or zero-anchors).
  - For `surface_cut`, use canonical `side: "positive" | "negative"` (SW live calibration:
    `flip = (side == "positive")`).
  - For `var_fillet`, follow Option A (`edges` required; never use Layer 1 `radii`; choose strictly
    either `control_points` or `start_radius`+`end_radius`).

## forward — Forward authoring (intent → IR, no original part)

Read this FIRST when writing a Feature Graph from DESIGN INTENT (the forward door,
`submit_feature_graph`) rather than from an analysis artifact. The `mapping_*` sections assume
an ORIGINAL part whose reader output you copy verbatim (C7 readback); forward authoring has no
original — these rules replace the readback discipline there. C1–C5 still apply.

- **Vocabulary + grammar come from the schema** (the `schema://feature-graph` resource — the
  capability registry; what is not in it cannot be built). Grammar essentials: `extrude` /
  `revolve` / `rib` / `sheet_metal` / `sketched_bend` consume the ACTIVE sketch —
  each must IMMEDIATELY follow its (profile) sketch node. `sweep` (profile & path), `loft`
  profiles, pattern seeds (`feature`) and mirror `features` reference EARLIER nodes by id — never by
  name (the compiler substitutes runtime names; `sweep` passes explicit `profile_sketch` aligned
  with CrossCAD-IR `ADJACENT_SKETCH_CONSUMERS`). Units METERS, angles RADIANS; nodes build in
  array order.
- **Sketch profiles close by SHARED ENDPOINTS — 3-tier constraint strategy:** Consecutive primitives sharing identical endpoint coordinates close the contour. Arcs need `dir` (+1 CCW / −1 CW). OMIT `frame` for forward sketches on a datum/offset support (it is reverse-replay data). Choose constraints by intent — never rely on low-level `AutoInference`, which can snap tilted lines or cause over-definition:
  1. **Forward mechanical parts (RECOMMENDED default for new designs — semantic design intent via `apply_sketch_intent`):** Assign `eid` (`"e1"`, `"e2"`, …) to each 2D profile primitive and declare engineering `constraints[]` (`horizontal`, `vertical`, `coincident`, `tangent`, `concentric`, `equal_length`, `equal_radius`, `parallel`, `perpendicular`, `symmetric`, `midpoint`, `collinear`, `point_on`) and key driving `dimensions[]` (`length`, `diameter`, `radius`, `distance`, `horizontal_distance`, `vertical_distance`, `angle`) using `refs` (including `{"eid": "@origin", "point": "center"}`), with `"sketch_mode": "hybrid"`. The compiler automatically runs the `1e-6 m` per-item rollback sandbox (`apply_sketch_intent`) **even when top-level `sketch_mode` remains `"frozen"`**, yielding clean, editable driving dimensions with zero silent geometry drift. Minimal self-consistent example (origin-centered circular flange sketch):
     ```json
     {
       "id": "n1",
       "type": "sketch",
       "ref": {"datum": "front"},
       "frame": {"origin": [0.0, 0.0, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
       "sketch_mode": "hybrid",
       "profile": [
         {"eid": "e1", "kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.02}
       ],
       "constraints": [
         {"type": "coincident", "refs": [{"eid": "e1", "point": "center"}, {"eid": "@origin", "point": "center"}]}
       ],
       "dimensions": [
         {"type": "diameter", "value": 0.02, "unit": "m", "refs": [{"eid": "e1", "point": "whole"}], "driving": true}
       ]
     }
     ```
  2. **Simple prismatic fallback:** When no explicit `constraints[]` / `dimensions[]` are authored on a simple closed profile, pass `submit_feature_graph(..., sketch_mode="fully_defined")` to invoke SolidWorks native `FullyDefineSketch` (relations + driving dimensions).
  3. **Splines / freeform / open-path / reverse replay:** Keep `sketch_mode="frozen"` (pure exact coordinates; do NOT add extra solver passes). Note: low-level tools (`create_sketch` / `add_sketch_entities`) intentionally NEVER add constraints implicitly — call `add_sketch_constraint` / `add_dimension` explicitly only when needed.
- **Design anchors from the geometry you are CREATING.** An edge/face anchor's `near` must be
  the target's coordinate IN THE STATE the node executes (after all earlier nodes). Compute it
  from your own intended dimensions — and know the TOOL DEFAULTS that decide where geometry
  lands: a base flange thickens to the sketch plane's −normal side by default
  (`reverse_thickness` flips, `symmetric_thickness` splits ±t/2); box/rectangle profiles are
  centred on the sketch origin; extrude runs toward +normal (`reversed` flips). A missed
  anchor fails LOUD with the nearest distance — read it, correct the coordinate ONCE (the miss
  distance usually names the mistake, e.g. exactly one sheet thickness), never iterate blindly.
- **Build direction from the datum.** A boss/extrude on a canonical datum builds toward the
  datum's +normal — Front→+Z, Top→+Y, Right→+X — unless `reversed`. Material stacks along
  +normal: a feature built ON TOP of that boss sits at +normal, and a CUT into the material runs
  −normal (into the solid) — pick the cut sign from this, never by guessing. An `EXTRUSION_FAILED`
  (or a cut that removes nothing) is almost always the WRONG SIGN — flip the direction ONCE and
  resubmit; do not re-guess the geometry or iterate blindly (the loud failure IS the sign
  correction). Fixes the recurring top-hole-drilled-the-wrong-way bug.
- **Prefer the forward-friendly forms:** `edge_flange` with `length` (not frame+profile —
  those exist for verbatim replay); `material {name, library?}` at graph level; a GRID as a
  pattern OF a pattern (a `linear_pattern` seeding on an earlier `linear_pattern` — the tool
  has no second direction).
- **Know what IS and is NOT expressible** (state gaps honestly, don't improvise a lookalike):
  - **Supported (`v0.5.0`–`v0.5.4`):** `extrude` (boss/cut, `up_to_next`, `through_all_both`, `draft_angle`, `depth2`, `region_indices`, `merge_result`), `revolve` (boss/cut, `axis` or external `axis_ref`, `revolve_type`, `angle2`, `merge_result`), `sweep` (boss/cut, `circular_diameter`, `guide_curves`, `thin`), `shell` (`remove_faces` accepts face indices OR geometric face anchors `{near, kind?, radius?}`), `linear_pattern`/`circular_pattern` (feature seeds OR multi-body `bodies` at `Mark=256`), `fillet` (`propagate_tangent: false` disables tangent-chain propagation), sheet metal (`base_flange`, `edge_flange`, `hem`, `sketch_bend`), and nested subassemblies (`subassembly_graph` / `subassembly_artifact`).
  - **Large-part & safety features:** use `analyze_model(offset, limit)` on 500+ face parts; pass `checkpoint_path` + `resume=True` on long graphs; pass `discard_on_failure=True` with `fresh_document=True` to auto-discard failed partial documents; inspect `measured_frame` (`axis_flipped=true!`) in sketch warnings when `frame` is omitted.
  - **Not yet in IR (report as `VOCABULARY_GAP`, C5):** `loft` is boss-only; `linear_pattern` is single-direction (+`flip`); no dome/wrap/hole-wizard/thread nodes in IR.
- **Self-verify without an original:** before submitting, COMPUTE the expected outcome from
  intent — volume by hand (πr²·L for a swept tube, π·a·b·h for an elliptic prism,
  plate−n·holes for patterns), face/edge counts, CG shifts for asymmetric removals. After
  COMPLETED, read `analyze_model(mass_properties + geometry)` and compare — a match within
  rounding is the forward equivalent of the round-trip verdict. Splines are the exception:
  through-point recreation is visually equivalent, never exact — check bounds, not equality.
- **Failure model:** CAD ops are not transactional — a failed run leaves partial geometry
  unless `discard_on_failure=True` is passed with `fresh_document=True` (recommended for batch
  runs). Otherwise fix the graph and resubmit with `fresh_document=true` rather than patching
  the partial document.

## mapping — Core mapping steps (recipe → IR)

1. Walk `recipe.features` in order; classify each against the CURRENT covered vocabulary —
   **the schema IS the registry**: read the node types from `feature-graph.schema.json`
   (the `schema://feature-graph` resource). Part vocabulary (0.8.0-mechdog-draft): `box`,
   `sketch`+`extrude` boss/cut (ends blind / through_all / up_to_surface / up_to_body [boss only] / mid_plane),
   `hole`-on-face, `fillet`, `chamfer`, `revolve`, `sweep`, `rib`, `loft`, `linear_pattern`,
   `circular_pattern`, `mirror`, `sheet_metal`, `sketched_bend`, `edge_flange` (custom-profile
   or simple length mode); profiles rectangle/circle/line/arc/ellipse/spline + construction;
   sketch supports = datums front/top/right with a signed `offset` OR a `ref.face` anchor; an
   optional graph-level `material {name, library?}` (part graphs only). ASSEMBLY documents use
   the separate `component`/`mate` sub-vocabulary (see `mapping_assembly`).
2. For each mappable feature emit the IR node per C1–C4; resolve its sketch plane from the
   recipe's `plane {ref, offset}` → `ref {datum, offset}` (the compiler creates the offset plane
   itself and threads its RUNTIME name — never guess a plane name). A plane the reference model
   can't express (angled/face-bound beyond the `ref.face` anchor) is a `RESOLVER_GAP`, not an
   excuse to guess.
3. First unmappable feature ⇒ stop mapping (partial graphs are worthless for round-trip);
   record `VOCABULARY_GAP` / `RESOLVER_GAP` with the exact missing types/selectors.
4. If all features mapped: attach `_params` (C3), set `schema_version`/`units`, and hand the
   graph to verification. Set `ir.verification.status='unverified'` until the round-trip runs.

## mapping_part — Part-vocabulary rules

- **ALWAYS record each sketch's `frame`.** `analyze_model(sketch)` reports
  `plane.frame {origin, xdir, ydir}` (the sketch→model axes). Copy it verbatim onto the IR
  sketch node. `{ref, offset}` alone is LOSSY — it drops the support's normal sign and the
  in-plane axis orientation, so a sketch on a −Y-normal face is the MIRROR of one on a +Y-normal
  plane at the same height. The compiler compares the recorded frame against the frame
  `create_sketch` MEASURES on the rebuild and transforms every coordinate.
- **Path profiles carry EXACT coordinates.** When a sketch is not a single rectangle/circle,
  read its full geometry with `analyze_model(analysis_type='sketch', name=…)` and emit one
  primitive per segment, in segment order, coordinates verbatim (6 decimals): `line
  {x1,y1,x2,y2}`, `arc {cx,cy,x1,y1,x2,y2,dir}` (the reader's `dir` is REQUIRED —
  centre+start+end alone describe two arcs), `circle {diameter, cx, cy}`. Copy each segment's
  `construction: true` flag. Do NOT add constraints or dimensions — identical shared endpoints
  close the contour and the lifted `_params` (C3) carry the design intent.
- **Extrude direction: trust the recipe's `reversed` flag verbatim.** The reader normalizes
  `reversed` against the canonical plane axis, which is exactly the rebuild's frame:
  `reversed: true` in the recipe ⇒ `"reversed": true` on the IR extrude node, nothing else.
- **`end: 'up_to_surface'` needs a face anchor** (`up_to.face.near` + optional `hint`): a point
  ON the terminating face's plane, taken from the ORIGINAL part's `analyze_model(faces)`
  representative point of that face. The resolver matches by plane containment on the rebuilt
  geometry (coplanar faces are interchangeable for an up-to).
- **`end: 'up_to_body'` needs `body_index`** from the ORIGINAL's `analyze_model(bodies)` and is
  BOSS-only. Use it when the feature spans multiple target faces; up_to_surface extends ONE face
  and is not equivalent. The rebuild selects SOLIDBODY at mark=1 with UseFeatScope=false. If the
  target is on the opposite sketch-normal side, flip `reversed` once and verify the body readback.
- **`shell` is supported.** Copy thickness/outward and use `remove_faces` indices from the
  pre-shell `analyze_model(faces)` read. Face indices are replay-exact but edit-fragile; verify
  topology and volume after rebuilding. Multi-thickness shell and geometric face filters remain gaps.
- **`extrude` and `revolve` support thin-wall creation.** Set `thin: true`, `thin_thickness` in
  meters and `thin_type: one_direction|opposite_direction|mid_plane|two_direction`; two_direction
  additionally requires `thin_thickness2`. Mid-plane thickness is TOTAL. Boss/cut forms are covered;
  sheet-metal thin cut is rejected because Normal Cut is not exposed by the thin APIs. R09 live regression
  verifies normalized thin-parameter readback and IR validation/lowering for seven isolated parts. R10
  verifies save_analysis's deterministic mapping, fresh rebuild and geometry comparison for all seven.
- **The automatic mapper also covers ordinary single-direction revolves.** A part enters the deterministic
  slice when it contains any revolve or thin feature. It accepts canonical-datum sketch -> consumer chains,
  ordinary blind / through_all / mid_plane extrudes, and ordinary or thin revolve boss/cut chains; the axis
  comes from the UNIQUE construction line. R11 verifies four ordinary-revolve parts: full and 180-degree
  bosses, extrude base + revolve cut, and revolve boss + revolve cut. Mid-plane/two-direction/reversed
  revolves fail closed because the current replay path is single-direction only. Ordinary extrude-only
  parts keep ir=null. Any other geometric feature/reference also fails closed with graph=null; general
  complete-tree automatic mapping remains outside this slice.
- **`revolve` supports `operation: boss|cut`.** Copy the source operation and exact axis/angle;
  cut lowers to FeatureRevolve2.IsCut. The reader's `revolve_type` describes revolution direction, not
  thin-wall direction. Do not infer thin parameters from volume alone.
- **`fillet` edge anchors reference the PRE-fillet geometry** — in the finished part the
  filleted edges no longer exist (the fillet consumed them). Identify them by topology delta
  (one edge = +1 face/+3 edges/+2 vertices; fillet-face area ≈ (π/2)·r·L pins the edge length)
  and take each anchor `near` from the pre-fillet state's `analyze_model(edges)` midpoint
  (a partial rebuild of the nodes so far, or geometric inference; `analyze_model(feature_map)`
  reports each feature's consumed edges directly). Always write a `hint` describing the edge
  semantically — the compiler ignores it, but it feeds the future semantic reference model.
- **Anchors are replay-exact, edit-fragile.** They survive a fresh-doc rebuild bit-for-bit but
  break on ANY upstream change. A parametric variant workflow must re-derive anchors — do not
  reuse a graph's anchors after editing `_params` upstream of them.
- **`sweep` grammar (0.9.0):** node order is path sketch, …, PROFILE sketch, sweep — the profile
  sketch must IMMEDIATELY precede the sweep (it is consumed as the active sketch, extrude's
  grammar); `path` references the EARLIER path-sketch node by id (the compiler substitutes its
  runtime name). The path is an open line/arc chain that starts ON the profile's plane; boss
  only (the tool surface has no sweep cut).
- **`linear_pattern` (0.9.0):** `{feature, direction: x|y|z, spacing, count, flip?}` — the seed
  is an earlier feature-producing node by id; `flip` patterns toward the NEGATIVE axis. SINGLE
  direction per node: compose a grid as a pattern OF a pattern (a `linear_pattern` is itself a
  valid seed). REVERSE-reading gap (recorded): `analyze_model(features)` lifts only an
  LPattern's `d1_instances` + `d1_spacing_si` — direction/flip are not readable yet; a reverse
  mapping of a linear pattern needs a geometric direction inference until the reader grows.
- **`ellipse` / `spline` profile primitives (0.9.0):** copy the reader's segments verbatim —
  ellipse `{cx,cy, x1,y1 (major-axis point), x2,y2 (minor-axis point)}`, spline
  `{points: [x1,y1,x2,y2,…]}` (flat through-points). HONEST spline caveat: recreation from
  through-points is visually equivalent, not bit-identical (SW stores control points +
  tangency) — expect volume/area within tolerance, never byte-exact.
- **Graph-level `material` (0.9.0):** `{name, library?}` at the TOP of the graph (not a node —
  material is document state), applied by the compiler AFTER the last node; part graphs only.
  REVERSE-reading gap (recorded): the reader does not lift the applied material yet — take it
  from the artifact/user when known, else omit.

## mapping_sheet_metal — Sheet-metal rules

- **`sheet_metal` (base flange): copy the ORIGINAL Base-Flange's flags VERBATIM (C7).**
  `analyze_model(features)` reports a `base_flange` block —
  `{thickness, bend_radius, k_factor, reverse_thickness?, symmetric_thickness?}`. Map them 1:1
  onto the node. Do NOT derive thickness or its direction from face positions/bbox: topology
  counts and visible face planes are thickness-direction-blind, and the flags define the
  intrinsic sheet orientation every downstream bend folds against.
- **`sketched_bend`: the fixed anchor comes from the original's own pick.** The reader reports
  `sketched_bend {angle (rad), radius?, position, flip?, fixed_pick [u,v,0], …}`. `fixed_pick`
  is in the BEND SKETCH's 2D space — map it to model space through that sketch's `frame`:
  `p3d = origin + u·xdir + v·ydir` → the node's `fixed.near`. Copy `angle` / `radius` (omit when
  absent = sheet default) / `position` (omit when `centerline`) / `flip` verbatim. One sketch
  with N bend lines = ONE node. Write a `hint` naming the region that stays put. The fixed FACE
  is stored pre-bend and may span all regions — the POINT alone selects which region stays
  fixed, which is why this anchor passes through as a coordinate, never an index.
- **`mirror`: seeds by node id, plane canonical.** The reader's `mirror {plane, features}` gives
  the mirrored feature names — reference the IR nodes that created them (`nodes: [...]`); the
  compiler substitutes runtime names. `plane` maps to the canonical datum. SolidWorks refuses to
  mirror a bare sketched bend — mirrors reference flanges/cuts; if a mirror's seeds aren't
  expressible yet, that is the `VOCABULARY_GAP`, not the mirror.
- **Non-axis sketch supports use the `ref.face` anchor:** a sketch on a bent/flange face (its
  plane is no canonical datum ± offset) gets `ref {face: {near, hint?}}` — a point ON that face
  from the ORIGINAL's `analyze_model(faces)`; the frame rule still applies and handles the
  orientation.
- **Anchor `near` points must be INTERIOR ground truth, never boundary constructions.** A
  segment midpoint or edge point can lie EXACTLY on a second face's plane and resolve AMBIGUOUS.
  For a bend sketch's face anchor use the bend's own `fixed_pick` mapped through the sketch
  frame — the stored pick is interior and unique by construction (C7).
- **`edge_flange` (custom profile): a SELF-CONTAINED node** (no separate sketch node — the
  flange API only accepts a profile sketch IT generated, so the compiler generates/clears/
  redraws it). From the reader's `edge_flange` block: `edge.near` = `edges[0].mid` (the compiler
  resolves it to an edge INDEX — a raw coordinate pick can miss a real edge); `angle` / `radius`
  (omit = sheet default) / `position` verbatim (C7); `frame` + `profile` = the flange's
  `profile_sketch` read fully via `analyze_model(sketch, name=…)` — `frame` is REQUIRED (the
  rebuild's generated profile sketch has an unpredictable frame; the frame transform maps the
  original coordinates into it).
- **`edge_flange` SIMPLE LENGTH mode (0.9.0 — the FORWARD form):** give `length` INSTEAD of
  frame+profile for a plain full-edge-width flange ("20 mm flange on this edge at 90°") — one
  tool call, edge resolved by index from `edge.near`. Length mode accepts only edge + angle +
  length (position = material_inside, radius = sheet default, no flip — use the custom-profile
  mode for those). REVERSE mappings keep using frame+profile (verbatim replay, C7); length mode
  exists because a forward generator cannot know the generated sketch's frame in advance.

## mapping_assembly — Assembly rules (component + mate)

The input is an ASSEMBLY artifact (`document_type: "assembly"`): `recipe.components` (tree
order, full transforms), `recipe.mates` (creation order, enum types, per-entity params),
`recipe.mass_properties`, and `relationships.part_files` (source path + sha256 per referenced
part). The output graph contains ONLY `component` and `mate` nodes — part and assembly
vocabularies never mix (a component references its part FILE; part IRs are verified
separately).

- **Grammar: components first (tree order), then mates (creation order).** Both orders are law
  (C1 extends). Node ids `n1..nN` in that order (C2).
- **`component` node — copy the reader VERBATIM (C7):** `source.path` = the reader's component
  path, `source.hash` from `relationships.part_files`; `config` when reported; `fixed` exactly
  as read; `transform` = ALL 13 numbers (3×3 rotation + translation meters + scale). By default
  `transform` uses row-major rotation (matching `analyze_assembly(components)`); if your source
  matrix is column-major (e.g. `Transform2.ArrayData`), set `rotation_order: "column_major"` so
  the compiler transposes it automatically. Near-orthogonal 4-decimal matrices are auto-orthonormalized
  via Gram-Schmidt in the execution layer. The transform is the authoritative placement for a fixed
  component and the initial placement + verification ground truth for a floating one (mates do
  the constraining; inserting at the final transform keeps the solve trivial).
  - **Nested subassemblies (`children > 0`, `is_subassembly: true`):** supported since `v0.5.1`–`v0.5.3`.
    Use `save_analysis(recursive=True)` / `analyze_assembly(include_children=True, offset/limit)` to
    inspect subassembly trees, and emit either `source: {path: "<existing .SLDASM>"}` or recursive
    `subassembly_graph` / `subassembly_artifact` (+ optional `save_as`). Repeated identical
    subassemblies are automatically deduplicated by content hash and built once bottom-up.
  - **Suppressed components** remain a recorded `VOCABULARY_GAP` — stop (C5).
- **`mate` node — type/alignment/value verbatim from the ENUMS (C7), except `coincident`/`concentric` alignment:** the reader maps
  `swMateType_e`/`swMateAlign_e` to canonical strings (locale-proof); NEVER derive type from resulting positions, and never touch display names. **Warning (`SW-M1`):** `analyze_assembly(mates).alignment` on `coincident`/`concentric` is a readback sign convention influenced by face/cylinder axis orientation — feeding `aligned`/`anti_aligned` verbatim into `AddMate5` on pre-placed assemblies can flip components to another solver branch! Always use **`alignment: "closest"`** for `coincident`/`concentric` when components are inserted at target transforms (keep explicit `alignment`/`flip` on `distance`/`angle`). Note: SolidWorks `MateBeltDim` (mate type 10) is reported as `type: "gear"` with `derived_from: "belt"`. `value` for distance
  (meters) / angle (radians) mates comes from the mate's own dimension (SI). A mate type outside
  the covered slice (coincident / concentric / perpendicular / parallel / tangent / distance /
  angle / lock / width / gear) is a `VOCABULARY_GAP`, stop (C5). Assembly-level `belt_chain`
  features are also supported via the `belt_chain` node type (with optional `preserve_pose: true`).
  - **Component & assembly default datum planes (v0.8.4 A1/A2):** when a mate references a component's
    default Front/Top/Right Plane, use `anchor: {kind: "datum_plane", datum: "front"|"top"|"right"}`
    (no `near` needed). When a mate references the top-level assembly's own default datum plane, set
    `component: "@assembly"` with `anchor: {kind: "datum_plane", datum: "front"|"top"|"right"}`
    (note: assembly-owned sketch entities or arbitrary assembly-level faces are not yet supported on
    `@assembly` — record as a `VOCABULARY_GAP` if encountered).
  - **In-context assembly features (known gap):** if a mate references a face (e.g. a hole created in
    the assembly context) that exists on the source assembly occurrence (`analyze_assembly(faces)`)
    but NOT on the standalone `.SLDPRT`, record it as an in-context `VOCABULARY_GAP` rather than
    fabricating a mismatched anchor.
  - **Nested subassembly child entities (v0.8.4 A3):** when a top-level mate references a child inside
    a subassembly occurrence (e.g. `scissor assem 1-1/ELBOW-1`), set `component: "<subasm_node_id>/<child_name>"`
    (e.g. `"n7/ELBOW-1"`). The compiler substitutes `<subasm_node_id>` with the runtime subassembly Name2
    and resolves the anchor on that nested child component.
- **Mate side anchors come from the mate's own stored EntityParams** (the reader's `params`:
  `[px, py, pz, dx, dy, dz, r1, r2]` — location + direction + radius, ASSEMBLY space, final
  positions). Map them COMPONENT-LOCAL through the inverse of that side's component transform
  (`p_loc = ((p − t) · X, (p − t) · Y, (p − t) · Z)`, columns from the transform; direction the
  same without the translation) — local anchors are transform-invariant. Then:
  - `kind: "circle"` (circular EDGE mate, e.g. coincident/concentric on a circular edge — v0.8.4 A5):
    ALWAYS use `kind: "circle"` (NOT `"cylinder"`). `near` may be EITHER the edge's parametric `mid`
    from `analyze_assembly(edges)` OR the circle's local center `[px, py, pz]` from `EntityParams`
    (with optional `radius: r1` and `dir: axis` for disambiguation).
  - `kind: "cylinder"` (`r1 > 0` cylindrical FACE fit): `dir` = the local axis, `radius` =
    r1 verbatim, `near` = **proj(component origin → the local axis line) + r·u** with u a
    deterministic perpendicular. NEVER use the stored point directly: the params' axis point
    lies ANYWHERE on the infinite axis.
  - `kind: "plane"` (`r1 == 0` planar FACE): `near` = the local point, `dir` = the local
    normal. `dir` is REQUIRED: a stored point can lie on TWO distinct planes of the same
    component; the normal disambiguates deterministically.
  - `kind: "line"` / `"swept_surface"` (v0.8.4 A4): for straight edges (including line-line angle mates),
    use `kind: "line"` with `near` + optional `dir`; for swept/freeform faces, use `kind: "swept_surface"`
    with `near` = local point on the surface.
  The compiler resolves each anchor to a face/edge INDEX on that component
  (`analyze_assembly(faces|edges, component)`, component-local coords) — index-first selection,
  never coordinate picks.
- **Distance-mate SIDE (`flip`) is not readable from the mate object, and the mate API FORCES a
  side regardless of the current position.** Derive it from the stored final-configuration
  params: **`flip = dot(p1 − p0, n0) < 0`** (entity 0 and 1 in reader order, assembly space).
- **Under-constrained assemblies are honest, not errors:** real mechanisms have free DOFs.
  The round-trip still verifies because components are inserted at their recorded transforms
  and consistent mates do not move them. Record looseness in the artifact notes, never invent
  extra mates.
- **Analyze the assembly ONCE, not per step (added 0.16.1).** Read the structure a SINGLE time —
  `analyze_assembly(components)` + `(mates)` — to build the whole component+mate node list; do NOT
  re-call `analyze_assembly` after each insert/mate to re-check positions. Each call re-walks the
  ENTIRE component tree and reads every `Transform2` (a full COM pass — the dominant cost on a large
  assembly, and the reason a mated build feels as slow as modelling a part). Build the complete
  graph, then VERIFY ONCE at the end via `compare_assemblies`. Positions are mate-derived + the
  recorded transforms; there is nothing to re-read between steps.

## verification — "The LLM proposes, the round-trip decides"

Per PART (never per batch):

1. Rebuild the graph in a FRESH document — via `rebuild_from_ir` (the graph type picks the
   document: part graphs → a new part, assembly graphs → a new assembly).
2. Objectively diff rebuilt vs original — via `compare_parts` (parts) / `compare_assemblies`
   (assemblies).
3. **`verified` (PART) =** either:
   - **Strict (`PASS` / `PASS_STRICT_EXTENDED`)**: topology EXACT (bodies, faces, edges, vertices counts ALL equal)
     **AND** |volume Δ| ≤ 1% **AND** |surface-area Δ| ≤ 1%; or
   - **Zero-area sliver equivalent (`PASS_GEOMETRY_EQUIV_ZERO_AREA`)**: via `compare_parts(..., ignore_zero_area_faces=True)`
     when ALL unmatched faces have `|area| < 1e-10 m²` (`zero_area_sliver_only=true`, `unmatched_area_ratio=0.00%`)
     **AND** |volume Δ| ≤ 1% **AND** |surface-area Δ| ≤ 1% (plus remaining non-topology six-criteria gates under `strict_extended`,
     where inertia gates use density-normalized `I/ρ` when document densities differ and report `density_mismatch=true(...)` separately).
     Record `ir.verification.detail.verified_by = 'PASS_GEOMETRY_EQUIV_ZERO_AREA'`, `zero_area_sliver_only = true`,
     and `zero_area_sliver_count = N`. Default `compare_parts` (`ignore_zero_area_faces=False`) remains strict `FAIL`
     on differing topology counts.
   **`verified` (ASSEMBLY) =** component set EXACT (source + config + instance counts) **AND**
   every component transform within tolerance (position ≤ 1 µm, rotation ≤ 1e-6) **AND** mate
   count + type multiset match **AND** |ΔV| ≤ 1% AND |ΔA| ≤ 1%.
4. Anything less that still built: `failed` with `detail.reason='MISMATCH'` + the measured
   deltas. Could not build / could not map: `failed` with `BUILD_FAILED` / `VOCABULARY_GAP` /
   `RESOLVER_GAP` and specifics.
5. Write the whole outcome into `ir.verification`. **Only `verified` IR may ever be used for
   rebuilds, variants, or pattern matching.**

Reverse (drawing → part) reconstruction has been SPLIT OUT (2026-07-27): the SLDDRW-based
discipline is FROZEN as the SLDDRW TEST edition, the repo file
`cad-planner/slddrw-testing-recipe-usage.md` — deliberately NOT served on the MCP surface
(ADR-069). The DXF/DWG reverse path is the main line and is being rebuilt; do not apply the
frozen rules to a DXF job.

## reverse — Drawing (DXF/DWG) → part reconstruction

**What the payload MEANS is documented on `analyze_drawing` itself** — the fields, the edge classes,
the loop/`seq` encoding, the ellipse records, the two answer shapes. That description reaches you
whether or not you ever call this tool, which is exactly why it lives there. **This section is the
DECISIONS**: what to do with those numbers, and which mistakes are silent. One home each; nothing is
said twice.

The input is a **2D DXF** (a DWG is converted first — lossless, but ADDITIVE: it duplicates
section-view geometry, which the reader dedups). Read the answer's shape first: `DIRECT_BUILDABLE`
means every decision was forced by the drawing and it is already lowered, so check the summary and
build. `NOT_DIRECT | <reason>` means a decision was left open, the reason names which, and the rest
of this section is how you close it.

**R1 — The numbers are TRUE mm already. Never scale a second time.** The reader applied `DIMLFAC`,
per view, before you saw anything. Multiplying again silently builds a half- or double-size part and
every downstream check still "passes". Where a view carries its own `scale_factor` (a detail or
section drawn at a different ratio from the sheet), SAY which factor produced a number before you
quote it.

**R2 — The edge CLASS is data, never appearance.** A feature drawn with VISIBLE lines is on the face
that view shows; the same feature drawn HIDDEN is on the far side. This one test places a pocket on
the correct face (R6) — never plausibility.

**R2b — A loop is a fact; an open chain is a question.** A closed loop may be built on. An open chain
is a real segment belonging to no contour — a bend line, a centre line, or a silhouette fragment the
chainer stopped at a T-junction. It is never an invitation to close the loop yourself (R17).

**R2c — An ellipse is a MEASUREMENT of the third dimension.** A circle on a plane tilted by θ
projects to an ellipse whose MAJOR axis is the true radius, with `ry/rx = cos θ`. Read the tilt off
it, then CROSS-CHECK against an angular dimension: two independent measurements agreeing is the
strongest statement a drawing can make about a tilt, and it is free.

A short fitted run pins its parameters badly even at a good residual — the residual proves the curve
passes through the points, not that the parameters are determined. And the IR has NO primitive for a
PARTIAL ellipse: a FULL one lowers to `ellipse`; an ellipse ARC must cross as a sampled spline or be
declared a gap (R17). Never round one to a circular arc — it changes the geometry with no error
anywhere.

**R3 — The TITLE BLOCK is a parameter TABLE, not junk.** Read `frame_notes` as a table: a label and
its value share an x, one row apart. On a real industrial block that is where LENGTH, WIDTH,
THICKNESS, MATERIAL, the standard, the DESCRIPTION, the SCALE, the PROJECTION METHOD and the WEIGHT
live. On a break view the title-block length is the ONLY length there is (R19). Three riders:

- A field whose value is IDENTICAL across DIFFERENT parts is template boilerplate, not part data — a
  check dimension repeating `257 ±0.1` on five unrelated drawings is not a feature.
- Do not trust a title-block LABEL over geometry where the two overlap: a template prints "A3" on a
  210×297 (A4) sheet.
- A constraint stated in a note OVERRIDES a naive read of the geometry. "Only bended sheet geometry
  is valid" means the flat pattern is not the authority; do not build the blank as if the bent
  dimensions were advisory.

**Read `sheet.not_read` before concluding anything is absent.** A HATCH is usually a section fill and
costs nothing, but a named block you cannot account for (a rolling-direction symbol, say) is evidence
that EXISTS on the sheet and did not reach you. Say so rather than reporting a clean read.

**R4 — Alignment gives the axis; the PROJECTION STANDARD gives the sign.** The reader grades the
pairs and, where they pin every view's axes, solves the view graph over ANONYMOUS axes. What no field
decides is the NAME: which axis is depth and which view is "front" is the convention's SIGN, read
from config (`projection`), never guessed:

- **first_angle (ISO/European — the configured default):** the view BELOW the front view is the TOP
  view, and the object's **BACK** is the edge ADJACENT to the front view (that view's top edge).
- **third_angle (ASME/American):** the mirror of the above.

A wrong sign builds VALID geometry with no error — only a comparison catches it. State the front/back
(and left/right) assignment EXPLICITLY before placing any depth-axis feature.

**R5 — The base profile comes from ONE view; the other views only place things along the third
axis.** Build the outline — chamfers and corner radii included as sketch primitives, since a profile
corner of a prism is geometrically identical to an edge feature — from the view that shows it,
extrude it by the depth an adjacent view gives, then position the remaining features. In-plane
coordinates carry no convention risk; only the extrusion axis does (R4). Transcribe the outline from
the loop's own `seq`, in the order given, and use the loop's exact `area` for R13 instead of
recomputing it.

**R6 — Which FACE a pocket or groove sits on is decided by R2, not by plausibility.** Placing a
channel on the opposite face produced identical topology, volume AND area — the error surfaced only
as a CG shift and a flipped face normal. Depth-axis placement is the highest-risk decision on this
path.

**R6b — Knowing which view shows which face is only HALF the decision: bind it to the IR's own BUILD
DIRECTION, explicitly, before the first extrude node.** The IR extrudes toward the datum's POSITIVE
normal by default (Front→+Z, Top→+Y, Right→+X). A boss on `front` therefore grows toward the
direction the front view is looked at FROM — so with the default the sketch plane is the part's
**BACK** face, not its front, and every depth you then take from the drawing's front datum lands
mirrored. State the binding in one sentence and then hold to it:

- *"the drawing's FRONT face is my sketch plane"* ⇒ set **`reversed: true`** on the base extrude,
  after which every subsequent depth is measured from that plane with the drawing's own sign. This is
  usually the cheaper choice, because it is the datum the drawing dimensions from.
- *"my sketch plane is the BACK face"* ⇒ leave the default and SUBTRACT every drawing depth from the
  part's thickness.

Either is legal. Leaving it IMPLICIT is what produced a mirrored first build — and it passed
topology, volume AND area (R14 is why: none of the three can see a reflection). Two riders:

- **A BASE FLANGE's default runs the OTHER WAY.** `sheet_metal` thickens to the sketch plane's
  **−normal** side unless `reverse_thickness` (`symmetric_thickness` splits ±t/2). So the same
  binding question has the opposite default from `extrude` — do not carry one habit into the other. A
  wrong side also puts every downstream bend-sketch plane off the sheet, so it fails later and less
  clearly.
- `mid_plane` is symmetric by construction and immune; `reversed` is ignored there.

Verify it, do not trust it: after the base feature, read one face or edge back
(`analyze_model(faces|edges, near=…)`) and check that the coordinate matches the dimension that fixed
it. That single readback is the whole guard (R14).

**R7 — A section view is read along its cut line's axis.** The `cut_line` primitives name where the
section was taken; the section view's horizontal axis is then the depth axis. Decide which SIDE of
the section is the front by cross-checking a feature already placed by R2/R6, then read every depth
from that datum. Two independent views must agree — a hole reading 40-from-front in the section and
20-from-back in the top view is the same point.

**R8 — Undimensioned twins and centred features are conventions, not gaps.** A feature carrying no
position dimension across an axis is CENTRED on that axis, or repeats a dimension given for its
symmetric partner. Say which reading you used.

**R9 — A Ø equal to another Ø + 2R is that round's RIM, not an orphan circle.** A concentric Ø15 and
Ø19 with 19 = 15 + 2×2, plus R2 arcs running from the top face into the bore in the section, is ONE
blind Ø15 hole with an R2 fillet at its MOUTH. Consume the whole concentric group or declare an
explicit gap.

### Sheet metal

**R10 — The READER does the bend pairing; read the result, do not re-derive it.** A matched note
brings its bend line and that line's edge class. Two things to act on:

- `in_loop: true` on a bend line is a WARNING, not a detail: a bend line belongs to no closed
  contour, so a true there means the match landed on outline geometry — say so.
- `unpaired` means the reader refused to guess and listed why. That bend is NOT built. Resolve it
  from the drawing or declare it a gap (R15) — never split the difference. A wrong bend cannot be
  nudged afterwards (there is no sketch-entity move/delete tool); repairing one costs deleting the
  feature and re-creating it.

**R11 — Build sheet metal as FLAT BLANK + sketched bends.** One `sheet_metal` node (thickness from
the thickness view or from a bare text note like "2 mm"; `bend_radius` and `k_factor` from the notes
and config), then one `sketched_bend` node per DIRECTION group — a single sketch may hold several
bend lines, and they share one angle/radius/flip. Order the groups so each bend sketch still lies on
FLAT material: fold the OUTER bends first when an inner region must stay planar for a later sketch.
The `sketched_bend` `fixed` point must sit on material that stays put for EVERY bend — the blank's
own centroid, when it is clear of the bend lines and outside every cutout. (When the reader answers
DIRECT_BUILDABLE it has already done all of this.)

**R12 — Bent-state dimensioning converts to the flat by closed-form bend arithmetic.** When the
drawing dimensions the FORMED part (outer-to-outer) instead of the blank, each flat segment is
`outer_dim − Σ OSSB + Σ BA/2` over the bends bounding it, with `BA = θ·(R + K·t)` and
`OSSB = (R + t)·tan(θ/2)`; K comes from config (0.5 = the SolidWorks default). If a flat-pattern view
is ALSO present, measure it and cross-check — a mismatch means the K-factor assumption is wrong; FLAG
it, never silently re-derive.

### Self-verification — there is NO original part

A real drawing-only job has nothing to compare against: the part you are producing IS the
deliverable, and nobody re-models a part they already have. Verify from the DRAWING and from computed
expectations only. (A benchmark or test prompt may hand you a reference part and ask for an objective
diff — that instruction comes from the TASK, never from this recipe.)

**R13 — Compute the expected result BEFORE building, then read it back.** Derive the volume from the
drawing's own dimensions (profile area × depth, minus each pocket/hole, minus the chamfer and fillet
corners; for sheet metal, blank area × thickness). After the build read
`analyze_model(mass_properties + geometry)` and compare. A match within rounding is the strongest
verdict available without an original, and a mismatch localises the error immediately because you
know which term you added last.

**R14 — Volume, area and topology cannot see a MIRROR.** A depth feature placed on the wrong face, or
at the mirrored coordinate, leaves all three identical. So for EVERY feature whose position came from
a SECOND view, read the built geometry back (`analyze_model(edges | faces, near=…)` for a hole's
axis, a groove's floor plane) and compare that coordinate against the dimension that fixed it. Do
this BEFORE declaring success: it is the only check that catches a sign error, because a sign error
fails silently.

**R15 — Close the ledger.** Every dimension and every primitive in the analysis must end in exactly
one state: consumed by a named feature, an explicit duplicate/silhouette of one, or a written gap.
Say explicitly what you did NOT build and why. Silence about a dropped feature is the worst outcome —
worse than an honest gap.

A SKIPPED bend is the sharpest case. Bending does not change the blank's volume, so a missing bend
leaves volume, area AND topology untouched — R13 and R14 both pass on a part that is simply not
folded. The skip report is the only signal there will ever be. Build it by hand (`create_sketch` on
the flat face → `add_sketch_entity(line)` → `sheet_metal_feature('sketched_bend')`) or state it.

**R16 — A NOT_DIRECT verdict is not a failure and not something to argue with.** It says the drawing
does not force the answer — which is exactly when a human-grade read is what the job needs. Apply
R1–R15 and build with `submit_feature_graph`.

**Never compare two analyses by their VERSION LABEL.** An artifact is a cache keyed by
`source.sha256`, and the version string is only as honest as the discipline that bumped it — one
label has already named two different readers, and a stale artifact then reads exactly like a
regression in the current one. When two analyses disagree, establish IN THIS ORDER: (1) are the
`source.sha256` values equal — if not, they are different FILES and there is nothing to explain;
(2) do they carry the same FIELD SET — a missing field dates the reader more reliably than the label
does; only then (3) argue about the values. And note that the same part can legitimately produce two
different sources: a direct `.DXF` export and a `.DWG`→DXF conversion are NOT the same sheet.

**R17 — An unresolved contour is a GAP, never a guess.** Chaining is strict and stops at any junction
of three or more, which closes flat patterns completely and leaves fragments in ORTHO views. When the
outline you need is in pieces, say which pieces you have and what you could not close. Do NOT invent
the missing segment: a wrong contour builds VALID geometry with no error — the same silent-failure
class as R14's mirror. If the outline you need is open, it was never actually resolved; get it from
the dimensions, or declare the gap. The same applies to an ellipse ARC (R2c).

**A Tier B boundary is a reading, not a guess — but CHECK it before you build on it.** It appears
only where Tier A found nothing, so it can never contradict a Tier A answer, and the direct-build
path ignores it by design: it reaches you through the analysis precisely so that you can corroborate
it. Its area and bbox are exactly the kind of thing a stated length or width confirms in one line.

### Reading a real production drawing

**R18 — On a `printed_mismatch`, the number is a JUDGEMENT, not a reading.** The reader has already
arbitrated between the string the CAD system drew and the stored measurement, and where it could not
decide it leaves the flag set.

- On a **linear** dimension the flag means the scale, the arc match or the per-view factor is wrong.
  Read it — it is free.
- On an **angle** it means the value is a judgement: corroborate it against the geometry or an
  ellipse ratio (R2c) before you build on it. A mechanical drawing does not dimension a reflex angle,
  so a value above 180° is the explement of the one you want.
- Where `kind_from: "printed"` appears, the entity's own type was overruled by the drawn symbol.
  Believing the entity instead would put a 60 mm LENGTH where a 60 mm HOLE belongs — a silent
  R2/R6-class error. The relabel is value-neutral: a length measured across a circle already IS the
  diameter.
- Where `measures` sits beside a mismatch, distrust the LINK the reader made, not the value.
  Concentric arcs share a centre, so geometry alone cannot say which one a radial dimension meant.

**R19 — A BREAK (interrupted) view gives you the PROFILE, never the LENGTH.** A very long part is
drawn shortened, with the middle cut out. The signature is mechanical, all of it computable from what
the reader emits: the outline does not close although every primitive is `visible`; the silhouette
edges appear as COLLINEAR PAIRS with a gap; the gap is spanned by primitives that OVERHANG the
silhouette on BOTH sides (nothing real overhangs its own outline); and they come as a MATCHED PAIR,
one set per broken end. When you see it:

- Take the cross-section/profile from the drawn body. Its extent along the break axis is VOID.
- The length comes from an ANNOTATION — a dimension or the title block. If nothing states it, that is
  a gap (R17 applied to the length axis), never a derivation.
- A dimension placed ON the broken geometry may itself be the DRAWN extent, not the part: cross-check
  it against the title-block length before trusting it, and let R20 arbitrate.
- Classify the break lines explicitly in the R15 ledger. They are furniture, not contour.

**R20 — If the title block states a WEIGHT, it must come out.** Compute it from your reading before
building: volume × density. It is an independent check on the WHOLE interpretation at once — it
caught a break view's true length (338 gives 0.464 kg, the drawn 125 gives 0.172) and it confirms
material-REMOVING detail too, because the stated weight includes it. Do NOT go looking for a weight
that is not there — many drawings have none. Use it when it exists.

**R21 — Sheet metal is decided by DECLARATION first, thickness second.** If the title block says so
(`Blech`, `plate`, and their equivalents), build it as sheet metal. If it does not, a part of
**thickness ≤ 20 mm** that is otherwise a single extrude is sheet metal too — building it as a base
flange is more useful downstream (flat pattern, bends, manufacturing intent) than a plain boss. Above
20 mm there is no rule: decide, and say which way you decided and why.

**R22 — With no UP/DOWN note, bend DIRECTION comes from the projection, not from the line's class.**
`bend_class_map` (visible=UP, hidden=DOWN) is a SolidWorks flat-pattern convention and only applies
to a flat pattern SolidWorks generated — a real drawing draws bend lines as plain continuous lines
and may mark them with a hand leader instead. Read the direction from the FORMED view via R4: find
the edge view of the formed part, apply the projection standard to learn which side of it is the near
face, and see which way the bend centre lies. Then, because the compiler's own fold convention is a
BUILD choice and not something the drawing says: build once, READ THE FOLD BACK (R14), and set `flip`
if it came out mirrored. The magnitude being right and only the sign wrong is the expected first
result.

**R23 — On sheet metal, BENDS come before chamfers and fillets.** SolidWorks cannot fold through a
chamfer: a sketched bend crossing a chamfered edge returns null with no useful message. Order the
graph blank → base flange → every bend → only then the edge treatments. Selecting the edges
afterwards costs more (each long edge is split by every bend it crosses, so one weld preparation
became 16 edges instead of 4) — pay it. If the edge treatment is easier to express on the flat, that
is not a reason: it will not build.
## coverage — Coverage reporting

Every batch/folder run ends with one summary:
`parts_total / verified_without_ai / verified_with_ai / unverified / failed`, plus a ranked
list of missing vocabulary from the `failed` details.

## acceptance_sop — SOLIDWORKS 原生参数化逆向、重建与 CrossCAD-IR 交付规范

调用 `MCP_Solidworks_Mechdog` 对目标 `.SLDPRT` / `.SLDASM` 执行原生参数化逆向、重建、验收与跨端交换包导出。

> **发现模式提示（`MECHDOG_MCP_DISCOVERY=search`）**：若当前客户端未直接暴露 `get_recipe` 工具，请直接读取 `recipe://usage/acceptance_sop` 资源，或经 `mechdog_call_tool(tool_name="get_recipe", arguments_json='{"section":"acceptance_sop"}')` 读取本规范。

### 任务开关（执行前固定，严禁看到结果后修改）
- `tier`: `default`（默认档） | `strict`（严格档）——未指定时用 `default`
- `replay_clean`: `false`（默认） | `true`（正式归档/交付前在干净目录从零重放）
- `allow_com_fallback`: `false`（默认仅用 MCP 原生工具） | `true`（工具确无对应能力时允许受控官方 COM 补齐并附可复现脚本）

### 一、不可突破的 6 条过程红线
1. **原件绝对只读**：不得覆盖或修改原始 `.SLDPRT`/`.SLDASM`；切换配置、解除轻化、改参测试一律在副本进行。
2. **必须原生特征重建**：严禁使用哑实体拷体、导入体、整件 STEP/BREP、复制源草图对象或篡改质量属性替代特征级重建。
3. **保持窗口可见刷新**：建模与重建期间保持 SolidWorks 窗口可见，不得关闭图形更新或特征树刷新。
4. **零默认豁免**：文字（含凸字/凹字/雕刻字）、螺纹（装饰螺纹恢复语义，实体牙型恢复几何）、圆角/倒角、小特征、曲面与阵列均须与源文件一致，不得自行省略；工具不支持时如实报 `GAP` / `UNVERIFIED`，不得私自缩减范围。
5. **装配体结构与配合铁律（仅 `.SLDASM`）**：
   - 递归盘点顶层、子装配、零件、虚拟件、配置与抑制/轻化/隐藏状态（轻化≠抑制，隐藏≠忽略，缺件记缺口）；
   - 自底向上独立重建零件与子装配，不得合并成单个多实体零件；
   - **严禁将组件全部 `fixed` 冒充配合通过**：所有原有效非抑制配合须恢复并无错求解，保留原设计运动自由度；局部零件失败不得升级为整机通过。
6. **严禁事后放宽与造假**：原样保留工具原始回执与状态（`PASS`/`FAIL`/`UNKNOWN`/`GAP`），不得看到比较结果后降档、放宽公差或手改报告。

### 二、几何、质量属性与拓扑验收（两档锁定）
- 同一坐标系、同一配置、统一 SI 单位比较（禁止最佳拟合掩盖位姿错误）；原件与重建件材料/密度须一致，缺失时在副本统一密度并显式声明未验证材质。
- **默认档（`default`）**：体积 / 表面积 / 主惯量 / `Ixx,Iyy,Izz` / 逐实体体积相对差 `<= 1%`；世界空间真紧致 `bbox_abs <= 0.1 mm`；`cg_dist <= 0.1 mm`；惯性积同时满足绝对差 `<= 1e-4 kg·m²` 且相对 `max(|Ixx|,|Iyy|,|Izz|) <= 1%`。
- **严格档（`strict`）**：上述相对差全部收紧至 `<= 0.01%`（`1e-4`）；`bbox_abs <= 0.01 mm`；`cg_dist <= 0.01 mm`；实体与面/边/顶点拓扑及面类型分布严格一致。
- **拓扑与特例处理**：若仅因接缝或分面不同导致拓扑数不等，原样保留拓扑差异并单列说明，不得改写成“拓扑严格通过”（不强制跑高风险双向实体布尔差集）；纯曲面/开放片体标注体积与实体惯性 `N/A` 并核验面积、边界环、自由边与曲面偏差。
- **装配位姿**：逐实例世界坐标平移/旋转误差与整机质量/真紧致包围盒联合验收（小型关键件不按整机大尺度放宽）。
- 本任务 `default` / `strict` 与 `CrossCAD-IR` 的 `core_strict` 独立判定，不得混充。

### 三、三项必做闭环（含强绑 CrossCAD-IR Layer 1 导出）
1. **可编辑性验证**：
   - **单零件**：在重建副本上修改每类关键原生特征的代表尺寸→重建→核验预期局部变化、下游引用及草图约束/手性→恢复原值→重建→再比较。
   - **装配体**：独立零件数 `<= 20` 时全量验证；大装配（`> 20` 个独立零件）**必抽检 10 个关键件**（覆盖底座/主结构/连杆/执行件/关键接口件）执行上述改参回弹，并验证**关键驱动配合**（在副本中检查可用行程或代表姿态）。
2. **持久化重载验证（`final_reload`，零妥协）**：
   - 将重建成果保存到交付路径，**关闭全部文档并从交付路径重新打开**，检查零重建错误、零断链/错误外部引用、配置与自由度正常后，执行最终几何/位姿/配合比较，记录重载后文件 SHA-256 与实测指标。
   - 当 `replay_clean=true` 时，另在干净输出目录用已交付 IR/脚本从零重放（重建过程不读取原件实体/草图）。
3. **强绑 `CrossCAD-IR` Layer 1 导出与离线门禁（必做）**：
   - 完整保留本机 **Layer 0** 工件（严禁为迎合 Layer 1 删除本机必需特征）；
   - **必须同时导出**按当前 `server_info.crosscad` 锁定的最新 Profile（优先 `1.4`）生成的 **Layer 1 `.ir.json` 与 `crosscad-package/1` 交换包**（含世界空间真紧致 `baseline.json` 与 LF SHA-256，禁用拓扑下标与伪造零锚点）；
   - 必须通过 `crosscad_ir` 离线校验（含 `validate` 与 `verify_export(..., strict_intent=True)`，0 错误 0 未解决缺口）；若确有协议能力缺口导致无法完整导出，输出明确缺口清单与注明范围的诊断包，绝不冒充完整可交换成果。只跑离线校验时如实报告离线级别，不推断目标端实机通过。

### 四、交付目录与分项结论
- 输出至工作空间下独立目录 `final_files_<模型名>/`（与原件隔离，**通过与未通过/有限成果明确分目录**；装配复制到干净目录后须从顶层直接打开，零源目录/开发机绝对路径依赖）。
- 交付 5 项核心产物：
  1. 重建 `.SLDPRT` / `.SLDASM`（含全部依赖件与子装配）；
  2. 完整 Layer 0 分析与 IR 工件 + `CrossCAD-IR` Layer 1 交换包（或缺口清单）；
  3. 重放入口与（如启用）受控 COM 补齐脚本；
  4. `.mechdog/` 原始分析、比较与 `final_reload` 回执；
  5. 1 份简明中文 Markdown 验收报告：**分项结论**（本机几何与拓扑 / 可编辑性 / `final_reload` / `CrossCAD-IR` Layer 1 离线校验 / 缺口清单）+ 环境与版本锁定 + 锁档与逐项误差表 + 全部交付文件 SHA-256 清单。
