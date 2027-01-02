"""Structural (plan-time) validation of a Feature Graph IR — v0.5 subset.

Validates STRUCTURE only (registered types, required params present, node references resolvable,
units correct, anchors well-formed) — NOT geometry. Geometric validity (does the top face exist,
does an anchor resolve to exactly one edge) is the compiler/resolver/execution's job at
compile/exec time (ADR-004). If this returns errors, the compiler performs ZERO execution calls.

v0.5 covered vocabulary (grown from the 1-1 bracket's recorded VOCABULARY_GAP, IR-ADR-007):
  box, sketch (profiles rectangle/circle/line/arc, construction flag, datum + signed offset,
  or — v0.5.5 — a face anchor for non-axis-aligned support), extrude (boss|cut; end
  blind/through_all/up_to_surface with a face anchor), hole-on-face (selector 'top', position
  'center', depth 'through_all'), fillet (radius + edge anchors), chamfer (distance_angle |
  distance_distance + edge anchors), loft (multi-profile boss over >= 2 sketch nodes), revolve,
  rib, circular_pattern, sheet_metal (base flange), sketched_bend, mirror (v0.5.5 — grown for
  4-1's sheet-metal enclosure), edge_flange (custom profile, v0.5.6 — 4-1's last gap).
v0.7 forward-vocabulary session (IR-ADR-017 — full part-tool-surface coverage, the
grow-from-real-parts mantra deliberately overridden once): sweep (profile = the immediately
preceding sketch, path = an earlier sketch node by id), linear_pattern (canonical axis x|y|z +
flip; single direction — the tool's D2 is unwired in C#), ellipse/spline profile primitives,
graph-level `material` (part graphs only, applied after the last node), edge_flange SIMPLE
length mode (length XOR frame+profile).
Anything outside the covered set is rejected here with an explicit 'unsupported' message —
never silently ignored (recipe.md C5).
"""

import math

DATUMS = frozenset(("front", "top", "right"))
# Assembly sub-vocabulary (v0.6.0 — Phase B, ADR-047): component + mate. An assembly graph is
# components first (tree order) then mates (creation order); part and assembly node types never
# mix in one graph (a component references its part FILE — part IRs are not embedded).
ASSEMBLY_NODE_TYPES = frozenset(("component", "component_pattern", "mate", "belt_chain"))
MATE_TYPES = frozenset(("coincident", "concentric", "perpendicular", "parallel", "tangent",
                        "distance", "angle", "gear", "width", "lock", "screw"))
MATE_ALIGNMENTS = frozenset(("aligned", "anti_aligned", "closest"))
# Anchor kinds mirror the reader's swMateEntity2ReferenceType_e names verbatim (C7). The kind
# decides WHERE the resolver searches: face kinds vs edge kinds.
ANCHOR_KINDS_FACE = frozenset(("plane", "cylinder", "cone", "sphere", "datum_plane", "swept_surface", "set", "origin"))
ANCHOR_KINDS_EDGE = frozenset(("line", "circle"))
ANCHOR_KINDS = ANCHOR_KINDS_FACE | ANCHOR_KINDS_EDGE
NODE_TYPES = frozenset(("box", "base_brep", "sketch", "sketch_3d", "helix", "projected_curve", "intersection_curve",
                        "extrude", "revolve", "sweep", "rib", "hole", "fillet",
                        "chamfer", "shell", "loft", "linear_pattern", "circular_pattern", "curve_pattern", "sheet_metal",
                        "sketched_bend", "mirror", "edge_flange", "hem",
                        "surface_extrude", "surface_revolve", "surface_sweep", "surface_loft", "surface_planar",
                        "surface_offset", "surface_extend", "surface_fill", "surface_boundary", "ruled_surface",
                        "knit_surface", "thicken", "mirror_body", "combine", "trim_surface", "move_copy_body",
                        "delete_face", "surface_cut", "split_line", "move_face", "var_fillet", "dome", "delete_body",
                        "split_body", "untrim_surface", "draft", "scale", "cosmetic_thread")) \
    | ASSEMBLY_NODE_TYPES
PROFILE_KINDS = frozenset(("rectangle", "circle", "line", "arc", "arc_3point", "ellipse", "spline", "slot", "slot_arc", "point"))
SKETCH_3D_PROFILE_KINDS = frozenset(("line", "spline", "arc_3point", "point"))
HELIX_DEFINED_BY = frozenset(("pitch_and_revolution", "height_and_revolution", "height_and_pitch"))
LOFT_TANGENCY_TYPES = frozenset(("none", "normal_to_profile", "default", "direction_vector", "tangent", "g1", "curvature", "g2"))
THICKEN_SIDES = frozenset(("side1", "side2", "both"))
COMBINE_TYPES = frozenset(("add", "subtract", "common"))
HEM_TYPES = frozenset(("closed", "open", "tear_drop", "rolled"))
EDGE_FLANGE_LENGTH_TYPES = frozenset(("outer_virtual_sharp", "inner_virtual_sharp", "tangent_bend"))
TRIM_MODES = frozenset(("keep", "remove"))
# Optional boolean flags any profile primitive may carry (mirrors analyze_model's per-segment flag).
PROFILE_FLAGS = frozenset(("construction",))
FACE_SELECTORS = frozenset(("top",))          # v0.5: only 'top'
POSITIONS = frozenset(("center",))            # v0.5: only 'center'
THROUGH_DEPTHS = frozenset(("through_all", "through"))
EXTRUDE_ENDS = frozenset(("blind", "through_all", "up_to_surface", "offset_from_surface", "up_to_body", "mid_plane", "up_to_next", "through_all_both"))
EXTRUDE_ENDS_DIR2 = frozenset(("blind", "through_all", "up_to_next", "up_to_surface", "offset_from_surface", "up_to_body"))
THIN_TYPES = frozenset(("one_direction", "opposite_direction", "mid_plane", "two_direction"))
# Canonical model axes for linear_pattern's direction (the tool selects the default plane whose
# normal is that axis; 'flip' patterns toward the negative axis).
PATTERN_DIRECTIONS = frozenset(("x", "y", "z"))
BODY_PRODUCERS = frozenset(("box", "base_brep", "extrude", "revolve", "sweep", "move_copy_body", "split_body"))  # node types whose body a 'hole' may reference
SURFACE_PRODUCERS = frozenset(("surface_extrude", "surface_revolve", "surface_sweep", "surface_loft", "surface_planar",
                               "surface_offset", "surface_extend", "surface_fill", "surface_boundary", "ruled_surface",
                               "knit_surface", "mirror_body", "trim_surface", "move_copy_body", "untrim_surface",
                               "fillet", "var_fillet", "delete_face", "split_line", "split_body"))
# Node types that CREATE a named feature — valid seeds for a linear/circular/curve pattern / mirror
# (the compiler substitutes the seed's runtime-created feature name). Patterns themselves are
# producers too: a grid composes as a pattern OF a pattern (the D2-less linear tool).
FEATURE_PRODUCERS = frozenset(("box", "base_brep", "extrude", "revolve", "sweep", "rib", "hole", "fillet", "chamfer",
                               "shell", "loft", "linear_pattern", "circular_pattern", "curve_pattern", "sheet_metal",
                               "sketched_bend", "mirror", "edge_flange", "hem", "belt_chain", "component_pattern",
                               "projected_curve", "intersection_curve",
                               "surface_extrude", "surface_revolve", "surface_sweep", "surface_loft", "surface_planar",
                               "surface_offset", "surface_extend", "surface_fill", "surface_boundary", "ruled_surface",
                               "knit_surface", "thicken", "mirror_body", "combine", "trim_surface", "move_copy_body",
                               "delete_face", "surface_cut", "split_line", "move_face", "var_fillet", "dome", "delete_body",
                               "split_body", "untrim_surface", "draft", "scale", "cosmetic_thread"))
CHAMFER_TYPES = frozenset(("distance_angle", "distance_distance"))
BEND_POSITIONS = frozenset(("centerline", "material_inside", "material_outside", "bend_outside"))
# Edge flange adds 'bend_sharp' (swFlangePositionTypes_e 5) to the shared position set.
EDGE_FLANGE_POSITIONS = BEND_POSITIONS | frozenset(("bend_sharp",))


def _is_pos_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_point3(v):
    return isinstance(v, list) and len(v) == 3 and all(_is_number(c) for c in v)


def _is_face_anchor(v):
    if not isinstance(v, dict):
        return False
    has_near = _is_point3(v.get("near"))
    index = v.get("face_index")
    has_index = isinstance(index, int) and not isinstance(index, bool) and index >= 0
    # Exactly one explicit, well-formed selector. Do not silently prefer one when both exist.
    return has_near != has_index and ("near" in v) == has_near and ("face_index" in v) == has_index


FILLET_POLICIES = frozenset({"legacy", "strict", "verified"})
_EDGE_CONDITION_KEYS = frozenset({
    "kind", "axis", "min_length", "max_length", "near", "max_distance",
    "center", "center_tol", "radius", "radius_tol", "face_index", "face", "loop",
})
_EDGE_CONDITION_KINDS = frozenset({"line", "circle", "arc", "other"})
_EDGE_CONDITION_LOOPS = frozenset({"outer", "inner", "all"})


def _validate_edge_selection(node, label, errors):
    """Validate fillet/chamfer edge selection: exactly one of 'edges', 'edge_indices', 'edge_conditions', or 'select_all_edges=True'."""
    has_edges = node.get("edges") is not None
    has_eidx = node.get("edge_indices") is not None
    has_cond = node.get("edge_conditions") is not None
    sel_all = node.get("select_all_edges")
    if sel_all is not None and not isinstance(sel_all, bool):
        errors.append("%s: 'select_all_edges' must be a boolean." % label)
    has_all = sel_all is True
    modes = sum(1 for x in (has_edges, has_eidx, has_cond, has_all) if x)
    if modes == 0:
        errors.append("%s: specify exactly one of 'edges', 'edge_indices', 'edge_conditions', or 'select_all_edges: true'." % label)
        return
    if modes > 1:
        errors.append("%s: 'edges', 'edge_indices', 'edge_conditions', and 'select_all_edges' are mutually exclusive." % label)
        return
    if has_eidx:
        eidx = node.get("edge_indices")
        if not isinstance(eidx, list) or len(eidx) == 0 or not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in eidx):
            errors.append("%s: 'edge_indices' must be a non-empty array of non-negative integers." % label)
        return
    if has_edges:
        edges = node.get("edges")
        if not isinstance(edges, list) or len(edges) == 0:
            errors.append("%s: 'edges' must be a non-empty array of edge anchors ({near:[x,y,z], hint?})." % label)
            return
        for j, e in enumerate(edges):
            if isinstance(e, dict) and e.get("anchor_unresolved") is True:
                errors.append(
                    "%s.edges[%d]: ANCHOR_UNRESOLVED — %s."
                    % (label, j, e.get("reason") or "edge anchor unresolved")
                )
                continue
            if not isinstance(e, dict) or not _is_point3(e.get("near")):
                errors.append("%s.edges[%d]: 'near' must be a 3D point [x, y, z] in meters." % (label, j))
            else:
                if e.get("length") is not None and not _is_pos_number(e.get("length")):
                    errors.append("%s.edges[%d]: 'length' must be a positive number (meters)." % (label, j))
                if e.get("radius") is not None and not _is_pos_number(e.get("radius")):
                    errors.append("%s.edges[%d]: 'radius' must be a positive number (meters)." % (label, j))
                if e.get("snap_tol") is not None and not _is_pos_number(e.get("snap_tol")):
                    errors.append("%s.edges[%d]: 'snap_tol' must be a positive number (meters)." % (label, j))
                if e.get("kind") is not None and (not isinstance(e.get("kind"), str) or not e.get("kind").strip()):
                    errors.append("%s.edges[%d]: 'kind' must be a non-empty string." % (label, j))
                if e.get("full_loop") is not None and not isinstance(e.get("full_loop"), bool):
                    errors.append("%s.edges[%d]: 'full_loop' must be a boolean." % (label, j))
                if e.get("adjacent_normals") is not None:
                    an = e.get("adjacent_normals")
                    if not (isinstance(an, list) and 1 <= len(an) <= 2 and all(_is_point3(v) for v in an)):
                        errors.append("%s.edges[%d]: 'adjacent_normals' must be 1-2 unit 3D vectors." % (label, j))
    elif has_cond:
        cond = node.get("edge_conditions")
        if not isinstance(cond, dict) or len(cond) == 0:
            errors.append("%s: 'edge_conditions' must be a non-empty object." % label)
            return
        for ck in cond:
            if ck not in _EDGE_CONDITION_KEYS:
                errors.append("%s.edge_conditions: unsupported key %r." % (label, ck))
        if cond.get("kind") is not None and str(cond["kind"]).lower() not in _EDGE_CONDITION_KINDS:
            errors.append("%s.edge_conditions.kind: must be one of %s." % (label, sorted(_EDGE_CONDITION_KINDS)))
        for vk in ("axis", "near", "center"):
            if cond.get(vk) is not None and not _is_point3(cond[vk]):
                errors.append("%s.edge_conditions.%s: must be a 3D vector [x, y, z]." % (label, vk))
        if (cond.get("near") is not None) != (cond.get("max_distance") is not None):
            errors.append("%s.edge_conditions: 'near' and 'max_distance' must be provided together." % label)
        for nk in ("min_length", "max_length", "max_distance", "center_tol", "radius", "radius_tol"):
            if cond.get(nk) is not None and (not _is_number(cond[nk]) or float(cond[nk]) < 0):
                errors.append("%s.edge_conditions.%s: must be a non-negative number." % (label, nk))
        has_fi = cond.get("face_index") is not None
        has_fa = cond.get("face") is not None
        if has_fi and has_fa:
            errors.append("%s.edge_conditions: 'face_index' and 'face' are mutually exclusive." % label)
        if has_fi and (not isinstance(cond["face_index"], int) or isinstance(cond["face_index"], bool) or cond["face_index"] < 0):
            errors.append("%s.edge_conditions.face_index: must be a non-negative integer." % label)
        if has_fa and not _is_face_anchor(cond["face"]):
            errors.append("%s.edge_conditions.face: must be a valid face anchor ({near:[x,y,z]} or {face_index:N})." % label)
        if cond.get("loop") is not None:
            if not (has_fi or has_fa):
                errors.append("%s.edge_conditions.loop: requires 'face_index' or 'face'." % label)
            if str(cond["loop"]).lower() not in _EDGE_CONDITION_LOOPS:
                errors.append("%s.edge_conditions.loop: must be one of %s." % (label, sorted(_EDGE_CONDITION_LOOPS)))


SUPPORTED_EXTERNAL_SCHEMAS = frozenset((
    "0.8.0-mechdog-draft",
    "1.0.0",
    "crosscad-ir/1.0",
    "crosscad-ir/1.1",
    "crosscad-ir/1.2",
    "crosscad-ir/1.3",
    "crosscad-ir/1.4",
    "crosscad-ir/1.5",
))
THREAD_PLACEMENTS = frozenset(("external", "internal"))
THREAD_HANDEDNESS = frozenset(("right", "left"))
SKETCH_ATTACH_KINDS = frozenset(("curve_normal", "point_on_curve"))
ATTACH_CURVE_PRODUCERS = frozenset(("sketch", "sketch_3d", "helix"))
SKETCH_MODES = frozenset(("frozen", "auto_dimension", "fully_defined", "hybrid", "design_intent", "geometry_first", "profile_only"))


def apply_ir_patch(graph, patch_obj, part_key=""):
    """Apply a declarative revision patch ledger onto a deep copy of *graph*.

    Patch schema (single-part):
        {
          "description": "...",
          "graph": {"prefer_plane": true, ...},
          "nodes": {
            "n4": {"end": "through_all_both", "_reason": "..."},
            "n13": {"depth2": 2.4675}
          }
        }
    Or multi-part package form:
        {"parts": {"exc_chassis_frame": { ...single-part patch... }, ...}}

    Returns (patched_graph, applied_entries). Never mutates input objects.
    """
    import copy

    if not isinstance(graph, dict):
        raise ValueError("INVALID_PATCH: graph must be a JSON object")
    if not isinstance(patch_obj, dict):
        raise ValueError("INVALID_PATCH: patch must be a JSON object")

    out = copy.deepcopy(graph)
    eff_patch = patch_obj
    if isinstance(patch_obj.get("parts"), dict):
        lookup_key = str(part_key or graph.get("part_key") or graph.get("name") or "").strip()
        if lookup_key.lower().endswith(".ir"):
            lookup_key = lookup_key[:-3]
        parts_ci = {str(k).strip().casefold(): v for k, v in patch_obj["parts"].items()}
        eff_patch = parts_ci.get(lookup_key.casefold())
        if eff_patch is None:
            return out, []
        if not isinstance(eff_patch, dict):
            raise ValueError("INVALID_PATCH: patch entry for part '%s' must be a JSON object" % lookup_key)

    desc = str(eff_patch.get("description") or patch_obj.get("description") or "").strip()
    applied = []

    graph_ov = eff_patch.get("graph")
    if graph_ov is not None:
        if not isinstance(graph_ov, dict):
            raise ValueError("INVALID_PATCH: patch.graph must be a JSON object")
        for gk, gv in graph_ov.items():
            old_v = out.get(gk)
            if gv is None:
                out.pop(gk, None)
            else:
                out[gk] = copy.deepcopy(gv)
            applied.append({
                "target": "graph",
                "node_id": None,
                "field": gk,
                "old_value": old_v,
                "new_value": copy.deepcopy(gv),
                "reason": desc,
            })

    nodes_ov = eff_patch.get("nodes")
    if nodes_ov is not None:
        if not isinstance(nodes_ov, dict):
            raise ValueError("INVALID_PATCH: patch.nodes must be a JSON object")
        nodes_by_id = {
            n.get("id"): n
            for n in (out.get("nodes") or [])
            if isinstance(n, dict) and n.get("id")
        }
        for nid, fields in nodes_ov.items():
            if nid not in nodes_by_id:
                raise ValueError("PATCH_NODE_NOT_FOUND: node '%s' not found in graph" % nid)
            if not isinstance(fields, dict):
                raise ValueError("INVALID_PATCH: patch.nodes['%s'] must be a JSON object" % nid)
            node = nodes_by_id[nid]
            node_reason = str(fields.get("_reason") or desc).strip()
            for fk, fv in fields.items():
                if fk == "_reason":
                    continue
                old_v = node.get(fk)
                if fv is None:
                    node.pop(fk, None)
                else:
                    node[fk] = copy.deepcopy(fv)
                applied.append({
                    "target": "node",
                    "node_id": nid,
                    "field": fk,
                    "old_value": old_v,
                    "new_value": copy.deepcopy(fv),
                    "reason": node_reason,
                })

    if applied:
        prev = list(out.get("_applied_patches") or [])
        out["_applied_patches"] = prev + applied
    return out, applied

REMOVED_EXTERNAL_SCHEMAS = frozenset((
    "creo-ir/1.0",
))

# Historical internal Layer-0 draft schema strings retained for backward compatibility with
# older SW tests and saved .analysis.json / .ir.json artifacts (never exported as Layer 1).
_LEGACY_NATIVE_SCHEMAS = frozenset((
    "0.0.1-draft-ir-exp",
    "0.1",
    "0.17.2",
    "0.5.0-draft",
    "0.5.1-draft",
    "0.5.2-draft",
    "0.5.3-draft",
    "0.5.4-draft",
    "0.5.5-draft",
    "0.5.6-draft",
    "0.6.0-draft",
    "0.7.0-draft",
    "0.7.1-draft",
    "0.8.0",
    "0.9.0-mechdog-draft",
    "1.0",
    "1.0.0-mechdog",
))

EXTRUDE_DIRECTION_BASES = frozenset(("canonical_datum", "sketch_frame"))
_CROSSCAD_V11_ONLY_NODES = frozenset(("surface_revolve", "surface_sweep", "surface_offset", "surface_fill"))
_CROSSCAD_V12_ONLY_NODES = frozenset(("surface_cut", "var_fillet"))
_CROSSCAD_V15_ONLY_NODES = frozenset(("base_brep",))


def is_crosscad_ir_schema(sv):
    """Return True for CrossCAD-IR Layer 1 schema versions (e.g. 'crosscad-ir/1.0|1.1|1.2')."""
    return isinstance(sv, str) and sv.startswith("crosscad-ir/")


def normalize_crosscad_ir(graph):
    """S4 (v0.17.0) + SW-02 (v0.29.0): Lightweight adapter accepting crosscad-ir/1.0, 1.1, 1.2
    (or native SW IR) and normalizing cross-CAD conventions into SW pycompiler's canonical dict
    without requiring any .analysis.json metadata.

    Normalizations performed (pure, non-destructive copy):
    - Accepts crosscad-ir/1.0, 1.1, 1.2 and native SW schemas
    - Defaults units='meters' and document_type='part' for crosscad-ir/*
    - Layer 1 box omitting ref/ref.datum defaults to 'front' (+Z); native SW keeps 'top' (+Y)
    - Layer 1 sketch omitting ref but supplying frame promotes ref.plane = frame
    - Layer 1 component placement='fixed'|'float' maps to boolean fixed when absent
    - Converts sketch circle `radius` -> `diameter = 2 * radius` when `diameter` is absent
    - Preserves `extrude_direction_basis`, `source_cad`, `extensions`, `extensions_used`,
      `extensions_required` and does NOT strip forbidden v1.2 fields before validate()
    - In frozen mode (or external crosscad-ir/1.0 without parametric flags), bypasses raw
      sketch `dimensions` / `constraints` unless explicitly opted in per node or graph
    """
    if not isinstance(graph, dict):
        return graph
    import copy
    out = copy.deepcopy(graph)
    raw_sv = out.get("schema_version")
    is_crosscad = isinstance(raw_sv, str) and raw_sv.startswith("crosscad-ir/")
    if is_crosscad:
        out.setdefault("units", "meters")
        out.setdefault("document_type", "part")
        # SW reverse graphs already encode directions against canonical datums.
        if (
            not out.get("auto_generated")
            and "compensate_flipped_face_normal" not in out
            and out.get("extrude_direction_basis") != "canonical_datum"
        ):
            out.setdefault("sketch_normal_reference", "ir_frame")
        if not out.get("auto_generated"):
            out.setdefault("fillet_policy", "verified")
    bypass_frozen = (
        (out.get("schema_version") == "crosscad-ir/1.0" or out.get("sketch_mode") == "frozen")
        and not out.get("fully_define_sketches")
        and not out.get("auto_dimension_sketches")
        and not out.get("preserve_sketch_constraints")
    )
    bypassed = []
    sketches_by_id = {
        n.get("id"): n
        for n in (out.get("nodes") or [])
        if isinstance(n, dict) and n.get("type") == "sketch" and n.get("id")
    }
    _CANON_SK_BASIS = {
        "front": ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        "top": ((1.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0)),
        "right": ((0.0, 0.0, -1.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0)),
    }

    def _cross3(a, b):
        return (
            a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0],
        )

    def _dot3(a, b):
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    def _unit3(v):
        ln = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
        if ln <= 1e-12:
            return None
        return (v[0] / ln, v[1] / ln, v[2] / ln)

    def _sketch_basis_and_tangent(sk_node):
        if not isinstance(sk_node, dict):
            return None, None
        xdir = ydir = ndir = None
        fr = sk_node.get("frame")
        if isinstance(fr, dict) and isinstance(fr.get("xdir"), list) and isinstance(fr.get("ydir"), list):
            if len(fr["xdir"]) >= 3 and len(fr["ydir"]) >= 3:
                xu = _unit3([float(fr["xdir"][i]) for i in range(3)])
                yu = _unit3([float(fr["ydir"][i]) for i in range(3)])
                if xu and yu:
                    xdir, ydir = xu, yu
                    ndir = _unit3(_cross3(xu, yu))
        if ndir is None:
            ref = sk_node.get("ref")
            dk = str(ref.get("datum") or "").strip().lower() if isinstance(ref, dict) else ""
            if dk in _CANON_SK_BASIS:
                xdir, ydir, ndir = _CANON_SK_BASIS[dk]
        tang = None
        prof = sk_node.get("profile")
        if xdir and ydir and isinstance(prof, list):
            for prim in prof:
                if isinstance(prim, dict) and prim.get("kind") == "line":
                    dx2 = float(prim.get("x2", 0.0)) - float(prim.get("x1", 0.0))
                    dy2 = float(prim.get("y2", 0.0)) - float(prim.get("y1", 0.0))
                    tw = (
                        dx2 * xdir[0] + dy2 * ydir[0],
                        dx2 * xdir[1] + dy2 * ydir[1],
                        dx2 * xdir[2] + dy2 * ydir[2],
                    )
                    tang = _unit3(tw)
                    if tang:
                        break
        return ndir, tang
    for node in out.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        ntype = node.get("type")
        if is_crosscad and ntype == "box":
            ref = node.get("ref")
            if ref is None:
                node["ref"] = {"datum": "front"}
            elif (isinstance(ref, dict) and ref.get("datum") is None
                  and ref.get("face") is None and ref.get("plane") is None):
                new_ref = dict(ref)
                new_ref["datum"] = "front"
                node["ref"] = new_ref
        if is_crosscad and ntype == "sketch" and node.get("ref") is None:
            fr = node.get("frame")
            if isinstance(fr, dict) and all(k in fr for k in ("origin", "xdir", "ydir")):
                node["ref"] = {"plane": copy.deepcopy(fr)}
        if is_crosscad and ntype == "sketch" and isinstance(node.get("ref"), dict):
            rp = node["ref"].get("plane")
            if isinstance(rp, dict) and "normal" in rp and not ("xdir" in rp and "ydir" in rp):
                fr = node.get("frame")
                if isinstance(fr, dict) and all(k in fr for k in ("origin", "xdir", "ydir")):
                    node["ref"] = dict(node["ref"])
                    node["ref"]["plane"] = copy.deepcopy(fr)
                elif isinstance(rp.get("origin"), list) and isinstance(rp.get("normal"), list) and len(rp["normal"]) >= 3:
                    nu = _unit3([float(rp["normal"][i]) for i in range(3)])
                    if nu:
                        ref_v = (0.0, 0.0, 1.0) if abs(nu[2]) < 0.9 else (1.0, 0.0, 0.0)
                        xu = _unit3(_cross3(ref_v, nu))
                        yu = _unit3(_cross3(nu, xu)) if xu else None
                        if xu and yu:
                            node["ref"] = dict(node["ref"])
                            node["ref"]["plane"] = {
                                "origin": list(rp["origin"]),
                                "xdir": list(xu),
                                "ydir": list(yu),
                            }
        if is_crosscad and ntype == "component" and "fixed" not in node:
            pl = node.get("placement")
            if pl in ("fixed", "float"):
                node["fixed"] = (pl == "fixed")
        if is_crosscad and ntype == "draft":
            # P2-B Profile 1.3 RFC pre-calibration (SW2024 SP4 32.4.0 verified):
            # - neutral_plane -> plane
            # - angle (radians) -> angle_deg (degrees)
            # - pull_direction vs canonical neutral normal -> reverse (reverse=False shrinks inward
            #   away from neutral along +n_neutral; reverse=True flares outward, err ~ 1e-16).
            if not node.get("plane") and node.get("neutral_plane") is not None:
                np_val = node.get("neutral_plane")
                if isinstance(np_val, str) and np_val.strip():
                    node["plane"] = np_val.strip()
                elif isinstance(np_val, dict) and isinstance(np_val.get("datum"), str) and np_val["datum"].strip():
                    node["plane"] = np_val["datum"].strip()
            if node.get("angle_deg") is None and _is_number(node.get("angle")):
                node["angle_deg"] = math.degrees(float(node["angle"]))
            if "reverse" not in node and isinstance(node.get("pull_direction"), list) and len(node["pull_direction"]) == 3:
                _pdir = node["pull_direction"]
                if all(_is_number(c) for c in _pdir):
                    _CANON_N = {"front": (0.0, 0.0, 1.0), "top": (0.0, 1.0, 0.0), "right": (1.0, 0.0, 0.0)}
                    _pk = str(node.get("plane") or "").strip().lower()
                    if _pk in _CANON_N:
                        _nn = _CANON_N[_pk]
                        _dot = float(_pdir[0]) * _nn[0] + float(_pdir[1]) * _nn[1] + float(_pdir[2]) * _nn[2]
                        if abs(_dot) > 1e-9:
                            node["reverse"] = (_dot < 0.0)
        if is_crosscad and ntype == "rib":
            if "two_sided" not in node and isinstance(node.get("symmetric"), bool):
                node["two_sided"] = node["symmetric"]
            if "is_norm_to_sketch" not in node and node.get("direction") in ("normal_to_sketch", "parallel_to_sketch"):
                node["is_norm_to_sketch"] = (node["direction"] == "normal_to_sketch")
            if "is_norm_to_sketch" not in node and node.get("mode") != "from_side":
                node["is_norm_to_sketch"] = True
            if "reverse_material_dir" not in node and isinstance(node.get("flip_material"), bool):
                node["reverse_material_dir"] = node["flip_material"]
            tside = node.get("thickness_side")
            if tside in ("both", "side1", "side2"):
                if "two_sided" not in node:
                    node["two_sided"] = (tside == "both")
            # Profile 1.3 explicit world vectors: material_direction & thickness_direction.
            # Per RFC-001 SW sign-off, thickness_direction ALWAYS points directly to the
            # thickened side regardless of whether thickness_side is 'side1' or 'side2'.
            sk_node = sketches_by_id.get(node.get("sketch"))
            n_sk, t_w = _sketch_basis_and_tangent(sk_node)
            mat_d = node.get("material_direction")
            mat_u = (
                _unit3([float(mat_d[i]) for i in range(3)])
                if isinstance(mat_d, list) and len(mat_d) == 3 and all(_is_number(c) for c in mat_d)
                else None
            )
            thk_d = node.get("thickness_direction")
            thk_u = (
                _unit3([float(thk_d[i]) for i in range(3)])
                if isinstance(thk_d, list) and len(thk_d) == 3 and all(_is_number(c) for c in thk_d)
                else None
            )
            rib_dir = node.get("direction")
            if rib_dir == "normal_to_sketch":
                if mat_u and n_sk and "reverse_material_dir" not in node:
                    node["reverse_material_dir"] = (_dot3(mat_u, n_sk) > 0.0)
                if tside in ("side1", "side2") and thk_u and n_sk and t_w and "reverse_thickness_dir" not in node:
                    def_thk = _unit3(_cross3(n_sk, t_w))
                    if def_thk:
                        node["reverse_thickness_dir"] = (_dot3(thk_u, def_thk) < 0.0)
            elif rib_dir == "parallel_to_sketch":
                if mat_u and n_sk and t_w and "reverse_material_dir" not in node:
                    def_mat = _unit3(_cross3(n_sk, t_w))
                    if def_mat:
                        node["reverse_material_dir"] = (_dot3(mat_u, def_mat) < 0.0)
            if tside == "side1" and "reverse_thickness_dir" not in node:
                node["reverse_thickness_dir"] = False
            elif tside == "side2" and "reverse_thickness_dir" not in node:
                node["reverse_thickness_dir"] = True
        if (
            is_crosscad
            and ntype == "sheet_metal"
            and out.get("extrude_direction_basis") == "sketch_frame"
            and "reverse_thickness" not in node
            and node.get("symmetric_thickness") is not True
        ):
            # SolidWorks CreateDefinition(swFmBaseFlange) defaults to -sketch_normal;
            # CrossCAD sketch_frame base flanges thicken along +sketch_normal (e.g. z in [0, t]).
            node["reverse_thickness"] = True
        if is_crosscad and ntype == "edge_flange":
            if node.get("position") is None and isinstance(node.get("bend_position"), str) and node["bend_position"].strip():
                node["position"] = node["bend_position"].strip()
            if node.get("radius") is None and _is_number(node.get("bend_radius")):
                node["radius"] = float(node["bend_radius"])
        if ntype == "sketch":
            if isinstance(node.get("profile"), list):
                for prim in node["profile"]:
                    if isinstance(prim, dict) and prim.get("kind") == "circle":
                        if prim.get("diameter") is None and isinstance(prim.get("radius"), (int, float)):
                            prim["diameter"] = float(prim["radius"]) * 2.0
            if bypass_frozen and not (
                node.get("fully_define") is True
                or node.get("auto_dimension") is True
                or node.get("apply_constraints") is True
                or node.get("sketch_mode") in ("hybrid", "design_intent")
            ):
                dims = node.get("dimensions")
                consts = node.get("constraints")
                if dims or consts:
                    bypassed.append({
                        "node_id": node.get("id"),
                        "dimensions": len(dims) if isinstance(dims, list) else (1 if dims else 0),
                        "constraints": len(consts) if isinstance(consts, list) else (1 if consts else 0),
                    })
                    node.pop("dimensions", None)
                    node.pop("constraints", None)
    if bypassed:
        existing = list(out.get("_bypassed_sketch_constraints") or [])
        out["_bypassed_sketch_constraints"] = existing + bypassed
    if is_crosscad:
        # Promote single-sided CrossCAD `mate(mate_type='lock')` grounding into component.fixed = True.
        comp_by_id = {
            n.get("id"): n for n in (out.get("nodes") or [])
            if isinstance(n, dict) and n.get("type") == "component" and n.get("id")
        }
        for n in out.get("nodes") or []:
            if not isinstance(n, dict) or n.get("type") != "mate":
                continue
            sides = n.get("sides")
            if n.get("mate_type") == "lock" and isinstance(sides, list) and len(sides) == 1 and isinstance(sides[0], dict):
                s0 = sides[0]
                cid = s0.get("component")
                if cid in comp_by_id and (s0.get("kind") == "component" or s0.get("anchor") is None):
                    comp_by_id[cid]["fixed"] = True
            # CrossCAD-IR PR #40: infer canonical SW datum ('front'/'top'/'right') for origin
            # datum_plane anchors expressed via unit normal `dir` instead of explicit `datum`.
            if isinstance(sides, list):
                for s in sides:
                    if not isinstance(s, dict):
                        continue
                    anc = s.get("anchor")
                    if (
                        isinstance(anc, dict)
                        and anc.get("kind") == "datum_plane"
                        and anc.get("datum") not in DATUMS
                    ):
                        near = anc.get("near")
                        dvec = anc.get("dir")
                        if (
                            isinstance(near, list) and len(near) >= 3
                            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in near[:3])
                            and max(abs(float(v)) for v in near[:3]) <= 1e-6
                            and isinstance(dvec, list) and len(dvec) >= 3
                            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in dvec[:3])
                        ):
                            dx, dy, dz = float(dvec[0]), float(dvec[1]), float(dvec[2])
                            nlen = math.sqrt(dx * dx + dy * dy + dz * dz)
                            if nlen > 1e-9:
                                ux, uy, uz = abs(dx) / nlen, abs(dy) / nlen, abs(dz) / nlen
                                if uz >= 0.999:
                                    anc["datum"] = "front"
                                elif uy >= 0.999:
                                    anc["datum"] = "top"
                                elif ux >= 0.999:
                                    anc["datum"] = "right"
    return out


_CROSSCAD_CONTINUITY_KEYS = (
    "continuity",
    "start_continuity",
    "end_continuity",
    "boundary_continuity",
    "tangency",
    "start_tangency",
    "end_tangency",
)
_TRIVIAL_CONTINUITY_VALUES = frozenset({"", "none", "free", "g0", "position"})


def _requests_uncalibrated_continuity(val):
    if val is None or val is False:
        return False
    if val is True:
        return True
    if isinstance(val, str):
        return val.strip().lower() not in _TRIVIAL_CONTINUITY_VALUES
    if isinstance(val, list):
        return any(_requests_uncalibrated_continuity(x) for x in val)
    if isinstance(val, dict):
        return any(_requests_uncalibrated_continuity(v) for v in val.values())
    return True


def validate(graph, *, require_sketch_frame=False, doc_registry=None):
    """Return a list of human-readable error strings ([] == structurally valid)."""
    if not isinstance(graph, dict):
        return ["graph must be a JSON object."]
    raw_sv = graph.get("schema_version")
    errors = []

    # SW-01: Enforce schema_version whitelist (fail-closed for unknown/removed external schemas).
    if raw_sv is not None:
        if not isinstance(raw_sv, str) or not raw_sv.strip():
            errors.append(
                "UNSUPPORTED_SCHEMA_VERSION: %r (supported: %s)."
                % (raw_sv, sorted(SUPPORTED_EXTERNAL_SCHEMAS))
            )
        elif raw_sv in REMOVED_EXTERNAL_SCHEMAS:
            errors.append(
                "IR_SCHEMA_VERSION_REMOVED: schema_version %r has been removed (supported: %s)."
                % (raw_sv, sorted(SUPPORTED_EXTERNAL_SCHEMAS))
            )
        elif raw_sv not in (SUPPORTED_EXTERNAL_SCHEMAS | _LEGACY_NATIVE_SCHEMAS):
            errors.append(
                "UNSUPPORTED_SCHEMA_VERSION: %r (supported: %s)."
                % (raw_sv, sorted(SUPPORTED_EXTERNAL_SCHEMAS))
            )

    is_crosscad_raw = isinstance(raw_sv, str) and raw_sv.startswith("crosscad-ir/")
    is_crosscad_v13 = raw_sv in ("crosscad-ir/1.3", "crosscad-ir/1.4", "crosscad-ir/1.5")
    is_crosscad_v15 = raw_sv == "crosscad-ir/1.5"
    # Validate raw CrossCAD-IR surface guardrails before normalization masks invalid inputs.
    if is_crosscad_raw and isinstance(graph.get("nodes"), list):
        for _ri, _rn in enumerate(graph["nodes"]):
            if not isinstance(_rn, dict):
                continue
            _rt = _rn.get("type")
            _rlbl = "nodes[%d] (%s '%s')" % (_ri, _rt, _rn.get("id"))
            if _rt == "surface_offset" and "reverse" in _rn:
                _rev_alias = _rn.get("reverse")
                if not isinstance(_rev_alias, bool):
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — surface_offset.reverse must be a boolean (got %r)."
                        % (_rlbl, _rev_alias)
                    )
                elif "reversed" in _rn and isinstance(_rn.get("reversed"), bool) and _rn["reversed"] != _rev_alias:
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Conflicting surface_offset direction keys: "
                        "reversed=%r disagrees with legacy reverse=%r."
                        % (_rlbl, _rn["reversed"], _rev_alias)
                    )
                elif is_crosscad_v13:
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Profile 1.3/1.4 surface_offset forbids legacy 'reverse'; "
                        "use canonical 'reversed'."
                        % _rlbl
                    )
            elif _rt in ("loft", "surface_loft", "surface_fill"):
                for _ck in _CROSSCAD_CONTINUITY_KEYS:
                    if _ck in _rn and _requests_uncalibrated_continuity(_rn[_ck]):
                        errors.append(
                            "%s: GAP_EXT_PRECONDITION_FAILED — Layer 1 '%s.%s' requests uncalibrated cross-CAD "
                            "G1/G2 continuity (%r); fail-closed rather than silently downgrading."
                            % (_rlbl, _rt, _ck, _rn[_ck])
                        )
    # Validate Profile 1.3 strict node rules on RAW fields before normalization masks invalid inputs.
    if is_crosscad_v13 and isinstance(graph.get("nodes"), list):
        for _ri, _rn in enumerate(graph["nodes"]):
            if not isinstance(_rn, dict):
                continue
            _rt = _rn.get("type")
            _rlbl = "nodes[%d] (%s '%s')" % (_ri, _rt, _rn.get("id"))
            if _rt == "draft":
                _ang = _rn.get("angle")
                if not _is_number(_ang) or float(_ang) <= 0.0 or float(_ang) >= math.pi / 2.0:
                    errors.append("%s: Profile 1.3 draft requires 0 < 'angle' < pi/2 radians (got %r)." % (_rlbl, _ang))
                _pd = _rn.get("pull_direction")
                if not (isinstance(_pd, list) and len(_pd) == 3 and all(_is_number(c) for c in _pd)):
                    errors.append("%s: Profile 1.3 draft requires 3-element unit vector 'pull_direction'." % _rlbl)
                else:
                    _pln = math.sqrt(sum(float(c) * float(c) for c in _pd))
                    if abs(_pln - 1.0) > 1e-6:
                        errors.append("%s: Profile 1.3 draft 'pull_direction' must be a unit vector (norm=%.6g)." % (_rlbl, _pln))
            elif _rt == "rib":
                _rdir = _rn.get("direction")
                if _rdir not in ("normal_to_sketch", "parallel_to_sketch"):
                    errors.append("%s: Profile 1.3 rib requires 'direction' in ('normal_to_sketch', 'parallel_to_sketch') (got %r)." % (_rlbl, _rdir))
                if _rdir == "normal_to_sketch" and _rn.get("thickness_side") in ("side1", "side2"):
                    _td = _rn.get("thickness_direction")
                    if not (isinstance(_td, list) and len(_td) == 3 and all(_is_number(c) for c in _td)):
                        errors.append("%s: Profile 1.3 rib(normal_to_sketch) single-sided requires unit vector 'thickness_direction'." % _rlbl)
                if _rdir == "parallel_to_sketch":
                    _md = _rn.get("material_direction")
                    if not (isinstance(_md, list) and len(_md) == 3 and all(_is_number(c) for c in _md)):
                        errors.append("%s: Profile 1.3 rib(parallel_to_sketch) requires unit vector 'material_direction'." % _rlbl)
            elif _rt == "surface_offset":
                if _rn.get("closed") is True:
                    errors.append("%s: Profile 1.3 surface_offset forbids 'closed': true (must be open sheet body, closed=false)." % _rlbl)
            elif _rt == "revolve":
                if _rn.get("operation") not in ("boss", "cut"):
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Profile 1.3 revolve requires explicit 'operation' in ('boss', 'cut') (got %r)."
                        % (_rlbl, _rn.get("operation"))
                    )
            elif _rt in ("fillet", "chamfer"):
                for _fk in ("face_index", "edge_index", "edge_indices", "edge_conditions", "select_all_edges"):
                    if _rn.get(_fk) is not None:
                        errors.append(
                            "%s: TOPOLOGY_INDEX_IN_EXCHANGE — Profile 1.3 %s forbids topology key '%s' (use geometric anchors only)."
                            % (_rlbl, _rt, _fk)
                        )
            elif _rt == "surface_revolve":
                _ax = _rn.get("axis")
                if not isinstance(_ax, dict) or not all(_is_number(_ax.get(k)) for k in ("x1", "y1", "x2", "y2")):
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Profile 1.3 surface_revolve requires explicit 2D 'axis' {x1, y1, x2, y2}."
                        % _rlbl
                    )
                elif not all(math.isfinite(float(_ax[k])) for k in ("x1", "y1", "x2", "y2")):
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Profile 1.3 surface_revolve 'axis' coordinates must be finite numbers."
                        % _rlbl
                    )
                elif math.hypot(float(_ax["x2"]) - float(_ax["x1"]), float(_ax["y2"]) - float(_ax["y1"])) <= 1e-12:
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Profile 1.3 surface_revolve 'axis' start and end coincide."
                        % _rlbl
                    )

    graph = normalize_crosscad_ir(graph)
    is_crosscad = isinstance(raw_sv, str) and raw_sv.startswith("crosscad-ir/")
    is_crosscad_v12 = raw_sv in ("crosscad-ir/1.2", "crosscad-ir/1.3", "crosscad-ir/1.4", "crosscad-ir/1.5")

    if graph.get("units") != "meters":
        errors.append("units must be 'meters' (got %r)." % graph.get("units"))
    if graph.get("prefer_plane") is not None and not isinstance(graph.get("prefer_plane"), bool):
        errors.append("graph.prefer_plane must be a boolean when present.")

    # SW-03: Validate extrude_direction_basis enum (required in crosscad-ir/1.2).
    edb = graph.get("extrude_direction_basis")
    if edb is not None and edb not in EXTRUDE_DIRECTION_BASES:
        errors.append(
            "graph.extrude_direction_basis must be one of %s (got %r)."
            % (sorted(EXTRUDE_DIRECTION_BASES), edb)
        )
    if is_crosscad_v12 and edb is None:
        errors.append(
            "MISSING_EXTRUDE_DIRECTION_BASIS: crosscad-ir/1.2 requires explicit "
            "extrude_direction_basis ('canonical_datum' or 'sketch_frame')."
        )

    # SW-02: Validate extensions_used / extensions_required declarations.
    ext_used = graph.get("extensions_used")
    ext_req = graph.get("extensions_required")
    if ext_used is not None:
        if not isinstance(ext_used, list) or not all(isinstance(x, str) and x.strip() for x in ext_used):
            errors.append("graph.extensions_used must be an array of non-empty namespace strings.")
            ext_used = None
    if ext_req is not None:
        if not isinstance(ext_req, list) or not all(isinstance(x, str) and x.strip() for x in ext_req):
            errors.append("graph.extensions_required must be an array of non-empty namespace strings.")
            ext_req = None
        else:
            for ns in ext_req:
                if ns != "solidworks":
                    errors.append(
                        "EXTENSION_REQUIRED_UNSUPPORTED: extension namespace %r is required "
                        "but unsupported by SolidWorks." % ns
                    )
    declared_ext_ns = set(ext_used or []) | set(ext_req or [])
    if is_crosscad_v12 and isinstance(graph.get("extensions"), dict):
        for ns in graph["extensions"]:
            if ns not in declared_ext_ns:
                errors.append(
                    "UNDECLARED_EXTENSION: extension namespace %r used without listing in "
                    "extensions_used/extensions_required." % ns
                )

    if graph.get("sketch_normal_reference", "legacy") not in ("legacy", "ir_frame"):
        errors.append("graph.sketch_normal_reference must be 'legacy' or 'ir_frame'.")

    if graph.get("sketch_mode") is not None and graph.get("sketch_mode") not in SKETCH_MODES:
        errors.append("graph.sketch_mode must be one of %s." % sorted(SKETCH_MODES))

    if graph.get("fillet_policy", "legacy") not in FILLET_POLICIES:
        errors.append("graph.fillet_policy must be one of %s." % sorted(FILLET_POLICIES))

    strict_frame = bool(
        require_sketch_frame
        or graph.get("require_sketch_frame") is True
        or str(graph.get("source_mode") or "").strip().lower() == "reverse"
    )
    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or len(nodes) == 0:
        errors.append("graph.nodes must be a non-empty array.")
        return errors  # nothing more to check without nodes

    # Part vs assembly vocabularies never mix in one graph: an assembly's parts are separate
    # FILES (verified by their own V1 loop, ADR-047b), never inline sub-graphs.
    kinds = set()
    for node in nodes:
        if isinstance(node, dict) and node.get("type") in NODE_TYPES:
            kinds.add("assembly" if node.get("type") in ASSEMBLY_NODE_TYPES else "part")
    if len(kinds) > 1:
        errors.append("graph mixes part-vocabulary and assembly-vocabulary nodes — an assembly "
                      "IR references part FILES (component.source), it never embeds part nodes.")

    # Graph-level material (v0.7.0, density-only extension in v0.34+): document state, PART only.
    material = graph.get("material")
    if material is not None:
        if not isinstance(material, dict):
            errors.append("graph.material must be an object with 'name' and/or positive 'density_kg_m3'.")
        else:
            mat_name = material.get("name")
            mat_dens = material.get("density_kg_m3")
            has_name = isinstance(mat_name, str) and bool(mat_name.strip())
            has_dens = mat_dens is not None and _is_pos_number(mat_dens)
            if mat_name is not None and not isinstance(mat_name, str):
                errors.append("graph.material.name must be a string when present.")
            if mat_dens is not None and not _is_pos_number(mat_dens):
                errors.append("graph.material.density_kg_m3 must be a positive number (kg/m^3) when present.")
            if not has_name and not has_dens:
                errors.append("graph.material must provide 'name' (non-empty string) and/or positive 'density_kg_m3'.")
            if material.get("library") is not None and not isinstance(material.get("library"), str):
                errors.append("graph.material.library must be a string when present.")
        if "assembly" in kinds:
            errors.append("graph.material is PART-only — set_part_material requires a part "
                          "document, not an assembly.")

    seen = {}  # id -> type (in declaration order)
    ext_refs = graph.get("external_refs")
    if ext_refs is not None:
        if not isinstance(ext_refs, dict):
            errors.append("graph.external_refs must be a JSON object mapping node_id -> type or {type, feature_name?}.")
        else:
            for ext_id, ext_val in ext_refs.items():
                if not isinstance(ext_id, str) or not ext_id:
                    errors.append("graph.external_refs keys must be non-empty node_id strings.")
                    continue
                if isinstance(ext_val, str):
                    ext_type = ext_val
                elif isinstance(ext_val, dict):
                    ext_type = ext_val.get("type")
                else:
                    ext_type = None
                if ext_type not in NODE_TYPES:
                    errors.append("graph.external_refs['%s']: invalid type %r." % (ext_id, ext_type))
                else:
                    seen[ext_id] = ext_type
    seen_mate = False
    for pos, node in enumerate(nodes):
        where = "nodes[%d]" % pos
        if not isinstance(node, dict):
            errors.append("%s must be an object." % where)
            continue

        nid = node.get("id")
        if not isinstance(nid, str) or not nid:
            errors.append("%s.id is required (non-empty string)." % where)
            nid = None
        elif nid in seen:
            errors.append("%s.id '%s' is duplicated." % (where, nid))

        ntype = node.get("type")
        if ntype not in NODE_TYPES:
            errors.append("%s.type '%s' is not a registered v0.5 type %s."
                          % (where, ntype, sorted(NODE_TYPES)))
            if nid:
                seen[nid] = ntype
            continue

        label = "%s (%s '%s')" % (where, ntype, nid)

        # SW-02: Profile version node gating & node-level undeclared extension check.
        if raw_sv == "crosscad-ir/1.0" and ntype in (_CROSSCAD_V11_ONLY_NODES | _CROSSCAD_V12_ONLY_NODES | _CROSSCAD_V15_ONLY_NODES):
            errors.append(
                "%s: UNSUPPORTED_NODE_IN_PROFILE — '%s' requires crosscad-ir/1.1+ (got %s)."
                % (label, ntype, raw_sv)
            )
        elif raw_sv == "crosscad-ir/1.1" and ntype in (_CROSSCAD_V12_ONLY_NODES | _CROSSCAD_V15_ONLY_NODES):
            errors.append(
                "%s: UNSUPPORTED_NODE_IN_PROFILE — '%s' requires crosscad-ir/1.2 (got %s)."
                % (label, ntype, raw_sv)
            )
        elif raw_sv in ("crosscad-ir/1.2", "crosscad-ir/1.3", "crosscad-ir/1.4") and ntype in _CROSSCAD_V15_ONLY_NODES:
            errors.append(
                "%s: UNSUPPORTED_NODE_IN_PROFILE — '%s' requires crosscad-ir/1.5 (got %s)."
                % (label, ntype, raw_sv)
            )
        if is_crosscad_v12 and isinstance(node.get("extensions"), dict):
            for ns in node["extensions"]:
                if ns not in declared_ext_ns:
                    errors.append(
                        "%s: UNDECLARED_EXTENSION: extension namespace %r used without listing in "
                        "extensions_used/extensions_required." % (label, ns)
                    )

        if ntype == "base_brep":
            if pos != 0:
                errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep must appear at nodes[0]." % label)
            if graph.get("transfer_tier") != "hybrid_brep":
                errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep requires root transfer_tier='hybrid_brep'." % label)
            sf = node.get("step_file")
            if not isinstance(sf, str) or not sf.strip():
                errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep requires non-empty 'step_file'." % label)
            else:
                sf_norm = sf.replace("\\", "/").strip()
                if sf_norm.startswith("/") or ":" in sf_norm or ".." in sf_norm.split("/"):
                    errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep.step_file must be a safe relative path (got %r)." % (label, sf))
                elif not sf_norm.lower().endswith((".step", ".stp")):
                    errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep.step_file must end with .step/.stp (got %r)." % (label, sf))
            sha = node.get("step_sha256")
            if not (isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdefABCDEF" for c in sha)):
                errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep.step_sha256 must be a 64-char hex digest." % label)
            if node.get("step_units") not in ("meters", "millimeters"):
                errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep.step_units must be 'meters' or 'millimeters'." % label)
            bc = node.get("body_count")
            if bc is not None and (not isinstance(bc, int) or isinstance(bc, bool) or bc < 1):
                errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep.body_count must be integer >= 1." % label)
            fa = node.get("frame_anchor")
            if fa is not None and (not isinstance(fa, dict) or not all(_is_point3(fa.get(k)) for k in ("origin", "xdir", "ydir"))):
                errors.append("%s: CROSSCAD_PROFILE_INVALID — base_brep.frame_anchor must be {origin, xdir, ydir}." % label)

        elif ntype == "box":
            _check_datum(node, label, errors)
            for k in ("width", "depth", "height"):
                if not _is_pos_number(node.get(k)):
                    errors.append("%s: '%s' must be a positive number (meters)." % (label, k))

        elif ntype == "sketch":
            _check_datum(node, label, errors)
            profile = node.get("profile")
            if not isinstance(profile, list) or len(profile) == 0:
                errors.append("%s: 'profile' must be a non-empty array of primitives." % label)
            else:
                for j, prim in enumerate(profile):
                    _check_profile_prim(prim, "%s.profile[%d]" % (label, j), errors)
            frame = node.get("frame")
            if frame is None and isinstance(node.get("ref"), dict):
                frame = node["ref"].get("frame")
            if strict_frame and frame is None:
                errors.append(
                    "%s: MISSING_SKETCH_FRAME — reverse/strict mode requires sketch.frame "
                    "{origin, xdir, ydir} from analyze_model(sketch).plane.frame to prevent mirrored/flipped geometry."
                    % label
                )
            if frame is not None:
                if (not isinstance(frame, dict)
                        or not all(_is_point3(frame.get(k)) for k in ("origin", "xdir", "ydir"))):
                    errors.append("%s: 'frame' must be {origin:[x,y,z], xdir:[x,y,z], ydir:[x,y,z]} "
                                  "— the ORIGINAL sketch's frame from analyze_model(sketch)." % label)
                elif is_crosscad_v15 and isinstance(node.get("ref"), dict) and node["ref"].get("datum") in DATUMS:
                    _datum_normals = {
                        "front": (0.0, 0.0, 1.0),
                        "top": (0.0, 1.0, 0.0),
                        "right": (1.0, 0.0, 0.0),
                    }
                    _xd, _yd = frame["xdir"], frame["ydir"]
                    _nx = float(_xd[1]) * float(_yd[2]) - float(_xd[2]) * float(_yd[1])
                    _ny = float(_xd[2]) * float(_yd[0]) - float(_xd[0]) * float(_yd[2])
                    _nz = float(_xd[0]) * float(_yd[1]) - float(_xd[1]) * float(_yd[0])
                    _nm = math.sqrt(_nx * _nx + _ny * _ny + _nz * _nz)
                    if _nm > 1e-12:
                        _ux, _uy, _uz = _nx / _nm, _ny / _nm, _nz / _nm
                        _dx, _dy, _dz = _datum_normals[node["ref"]["datum"]]
                        _cx = _uy * _dz - _uz * _dy
                        _cy = _uz * _dx - _ux * _dz
                        _cz = _ux * _dy - _uy * _dx
                        if math.sqrt(_cx * _cx + _cy * _cy + _cz * _cz) > 1e-4:
                            errors.append(
                                "%s: CROSSCAD_PROFILE_INVALID — tilted sketch plane cannot fold onto ref.datum='%s'."
                                % (label, node["ref"]["datum"])
                            )
            # RFC-003 (Profile 1.4.0) P0-A5-2: associative sketch.ref.attach
            ref_obj = node.get("ref")
            attach = ref_obj.get("attach") if isinstance(ref_obj, dict) else None
            if attach is not None:
                if not isinstance(attach, dict):
                    errors.append("%s: ref.attach must be an object." % label)
                else:
                    akind = attach.get("kind")
                    if akind not in SKETCH_ATTACH_KINDS:
                        errors.append("%s: ref.attach.kind must be one of %s (got %r)."
                                      % (label, sorted(SKETCH_ATTACH_KINDS), akind))
                    acurve = attach.get("curve")
                    if not isinstance(acurve, str) or not acurve:
                        errors.append("%s: ref.attach.curve (earlier sketch/sketch_3d/helix id) is required." % label)
                    elif seen.get(acurve) not in ATTACH_CURVE_PRODUCERS:
                        errors.append("%s: ref.attach.curve '%s' must reference an earlier sketch, sketch_3d, or helix node."
                                      % (label, acurve))
                    aat = attach.get("at")
                    at_ok = (aat in ("start", "end")) or (_is_number(aat) and 0.0 <= float(aat) <= 1.0)
                    if not at_ok:
                        errors.append("%s: ref.attach.at must be 'start', 'end', or a number in [0.0, 1.0] (got %r)."
                                      % (label, aat))
                    noff = attach.get("normal_offset")
                    if noff is not None:
                        if not _is_number(noff):
                            errors.append("%s: ref.attach.normal_offset must be a finite number (meters)." % label)
                        elif akind == "curve_normal" and abs(float(noff)) > 1e-12:
                            errors.append("%s: ref.attach.normal_offset is only valid for kind='point_on_curve'." % label)

        elif ntype == "extrude":
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of a sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                # An extrude consumes the ACTIVE sketch, so it must immediately follow its sketch.
                errors.append("%s: an extrude must immediately follow its sketch node '%s'." % (label, sk))
            op = node.get("operation")
            if op not in ("boss", "cut"):
                errors.append("%s: 'operation' must be 'boss' or 'cut' (got %r)." % (label, op))
            if node.get("reversed") is not None and not isinstance(node.get("reversed"), bool):
                errors.append("%s: 'reversed' must be a boolean (the recipe's flipped-direction flag)." % label)
            if node.get("region_indices") is not None:
                ri = node.get("region_indices")
                if isinstance(ri, str):
                    if ri.strip().lower() != "all":
                        errors.append("%s: 'region_indices' string must be 'all' (got %r)." % (label, ri))
                elif isinstance(ri, list) and len(ri) > 0 and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in ri):
                    pass
                else:
                    errors.append("%s: 'region_indices' must be 'all' or a non-empty array of non-negative integers." % label)
            if node.get("region_anchors") is not None:
                ra = node.get("region_anchors")
                if not isinstance(ra, list) or len(ra) == 0:
                    errors.append("%s: 'region_anchors' must be a non-empty array of region anchor objects." % label)
                else:
                    for ai, aobj in enumerate(ra):
                        if not isinstance(aobj, dict):
                            errors.append("%s.region_anchors[%d]: must be an object." % (label, ai))
                            continue
                        ctr = aobj.get("center") or aobj.get("near")
                        ip = aobj.get("interior_point") if aobj.get("interior_point") is not None else aobj.get("point_2d")
                        ctr_ok = isinstance(ctr, list) and len(ctr) == 3 and all(_is_number(x) for x in ctr)
                        ip_ok = isinstance(ip, list) and len(ip) == 2 and all(_is_number(x) for x in ip)
                        if not (ctr_ok or ip_ok):
                            errors.append("%s.region_anchors[%d]: requires legacy 3D 'center' [x,y,z] (m, model space) or 'interior_point'/'point_2d' [u,v] (m, sketch_local space)." % (label, ai))
                        if ip is not None and not ip_ok:
                            errors.append("%s.region_anchors[%d]: 'interior_point'/'point_2d' must be [u, v] finite numbers in meters (sketch_local)." % (label, ai))
                        for _ep_key in ("exclude_points", "excluded_points"):
                            if _ep_key in aobj:
                                ep_list = aobj.get(_ep_key)
                                if not isinstance(ep_list, list):
                                    errors.append("%s.region_anchors[%d]: '%s' must be an array of [u, v] points (meters)." % (label, ai, _ep_key))
                                else:
                                    for ei, ep in enumerate(ep_list):
                                        if not (isinstance(ep, list) and len(ep) == 2 and all(_is_number(x) for x in ep)):
                                            errors.append("%s.region_anchors[%d].%s[%d]: must be [u, v] finite numbers (meters)." % (label, ai, _ep_key, ei))
                        if "expected_area_m2" in aobj and not _is_pos_number(aobj.get("expected_area_m2")):
                            errors.append("%s.region_anchors[%d]: 'expected_area_m2' must be > 0." % (label, ai))
                        if "excluded_regions" in aobj:
                            er_list = aobj.get("excluded_regions")
                            if not isinstance(er_list, list):
                                errors.append("%s.region_anchors[%d]: 'excluded_regions' must be an array of region objects or [u, v] points." % (label, ai))
                            else:
                                for ei, er in enumerate(er_list):
                                    if isinstance(er, dict):
                                        er_pt = er.get("point_2d") if er.get("point_2d") is not None else er.get("interior_point")
                                        if not (isinstance(er_pt, list) and len(er_pt) == 2 and all(_is_number(x) for x in er_pt)):
                                            errors.append("%s.region_anchors[%d].excluded_regions[%d]: requires 'point_2d' or 'interior_point' [u, v] (meters)." % (label, ai, ei))
                                    elif not (isinstance(er, list) and len(er) == 2 and all(_is_number(x) for x in er)):
                                        errors.append("%s.region_anchors[%d].excluded_regions[%d]: must be [u, v] or object with 'point_2d'/'interior_point'." % (label, ai, ei))
                        if "min_clearance" in aobj and not _is_pos_number(aobj.get("min_clearance")):
                            errors.append("%s.region_anchors[%d]: 'min_clearance' must be > 0 (meters)." % (label, ai))
                        if "loops" in aobj and (not isinstance(aobj["loops"], list) or not aobj["loops"]):
                            errors.append("%s.region_anchors[%d]: 'loops' must be a non-empty ordered array (outer loop first, then hole loops)." % (label, ai))
            if node.get("offset_reverse") is not None and not isinstance(node.get("offset_reverse"), bool):
                errors.append("%s: 'offset_reverse' must be a boolean." % label)
            if node.get("translate_surface") is not None and not isinstance(node.get("translate_surface"), bool):
                errors.append("%s: 'translate_surface' must be a boolean." % label)
            if node.get("from_offset") is not None and not _is_pos_number(node.get("from_offset")):
                errors.append("%s: 'from_offset' must be a positive number (meters)." % label)
            if node.get("from_offset_reverse") is not None and not isinstance(node.get("from_offset_reverse"), bool):
                errors.append("%s: 'from_offset_reverse' must be a boolean." % label)
            if node.get("flip_side_to_cut") is not None:
                if not isinstance(node.get("flip_side_to_cut"), bool):
                    errors.append("%s: 'flip_side_to_cut' must be a boolean." % label)
                elif node.get("flip_side_to_cut") is True and op != "cut":
                    errors.append("%s: 'flip_side_to_cut' is only valid when operation='cut'." % label)
            draft_angle = node.get("draft_angle")
            if draft_angle is not None:
                if not (_is_number(draft_angle) and 0.0 <= draft_angle < (math.pi / 2.0)):
                    errors.append("%s: 'draft_angle' must be in [0, pi/2) radians." % label)
            if node.get("draft_outward") is not None:
                if not isinstance(node.get("draft_outward"), bool):
                    errors.append("%s: 'draft_outward' must be a boolean." % label)
                elif node.get("draft_outward") is True and not (_is_number(draft_angle) and draft_angle > 0.0):
                    errors.append("%s: 'draft_outward=true' requires 'draft_angle' > 0." % label)
            elif is_crosscad_v15 and _is_number(draft_angle) and draft_angle > 0.0:
                errors.append("%s: CROSSCAD_PROFILE_INVALID — Profile 1.5 extrude with draft_angle > 0 requires explicit boolean 'draft_outward'." % label)
            depth2 = node.get("depth2")
            end2 = node.get("end2")
            if end2 is not None:
                if end2 not in EXTRUDE_ENDS_DIR2:
                    errors.append("%s: 'end2' %r unsupported (only %s)." % (label, end2, sorted(EXTRUDE_ENDS_DIR2)))
                elif node.get("end") in ("mid_plane", "through_all_both"):
                    errors.append("%s: 'end2' conflicts with symmetric/bidirectional end='%s'." % (label, node.get("end")))
                elif end2 == "blind" and depth2 is None:
                    errors.append("%s: end2='blind' requires positive 'depth2' (meters)." % label)
                elif depth2 is not None and end2 in ("through_all", "up_to_next"):
                    errors.append("%s: 'depth2' conflicts with end2='%s'." % (label, end2))
            if depth2 is not None:
                if not _is_pos_number(depth2):
                    errors.append("%s: 'depth2' must be a positive number (meters)." % label)
                elif node.get("end") in ("mid_plane", "through_all_both"):
                    errors.append("%s: 'depth2' conflicts with end='%s'." % (label, node.get("end")))
            wdir = node.get("world_direction")
            if wdir is not None:
                if not _is_point3(wdir) or (wdir[0] * wdir[0] + wdir[1] * wdir[1] + wdir[2] * wdir[2]) <= 1e-12:
                    errors.append("%s: 'world_direction' must be a non-zero 3D vector [dx, dy, dz]." % label)
            _check_extrude_end(node, op, label, errors)
            _check_thin(node, label, errors)

        elif ntype == "hole":
            if not _is_pos_number(node.get("diameter")):
                errors.append("%s: 'diameter' must be a positive number (meters)." % label)
            has_point = node.get("point") is not None
            has_points = node.get("points") is not None
            has_on = node.get("on") is not None
            if has_point and has_points:
                errors.append("%s: 'point' and 'points' are mutually exclusive." % label)
            elif has_point or has_points:
                # v0.9.10: Mode C — 3D point/points + axis hole (RFC-003 P1-A1 adds multi-point hole.points[])
                pts_to_check = []
                if has_point:
                    if not _is_point3(node.get("point")):
                        errors.append("%s: 'point' must be a 3D coordinate [x, y, z] (meters)." % label)
                    else:
                        pts_to_check = [node["point"]]
                else:
                    pts_raw = node.get("points")
                    if not isinstance(pts_raw, list) or len(pts_raw) == 0:
                        errors.append("%s: 'points' must be a non-empty array of [x, y, z] coordinates (meters)." % label)
                    else:
                        all_ok = True
                        for pi, pt in enumerate(pts_raw):
                            if not _is_point3(pt):
                                errors.append("%s.points[%d]: must be a 3D coordinate [x, y, z] (meters)." % (label, pi))
                                all_ok = False
                        if all_ok:
                            pts_to_check = pts_raw
                ax = node.get("axis")
                ax_ok = _is_point3(ax) and (ax[0] * ax[0] + ax[1] * ax[1] + ax[2] * ax[2]) > 0
                if not ax_ok:
                    errors.append("%s: 'axis' must be a non-zero 3D vector [ax, ay, az]." % label)
                elif len(pts_to_check) >= 2:
                    alen = math.sqrt(ax[0] * ax[0] + ax[1] * ax[1] + ax[2] * ax[2])
                    au = (ax[0] / alen, ax[1] / alen, ax[2] / alen)
                    p0 = pts_to_check[0]
                    for pi, pt in enumerate(pts_to_check[1:], start=1):
                        off = (pt[0] - p0[0]) * au[0] + (pt[1] - p0[1]) * au[1] + (pt[2] - p0[2]) * au[2]
                        if abs(off) > 1e-5:
                            errors.append(
                                "%s.points[%d]: not coplanar orthogonal to axis (offset=%.6g m > 1e-5 m)."
                                % (label, pi, abs(off))
                            )
                thr = node.get("through")
                if thr is not None and not isinstance(thr, bool):
                    errors.append("%s: 'through' must be a boolean." % label)
                if thr is not True and not _is_pos_number(node.get("depth")):
                    errors.append("%s: 3D hole requires 'through: true' or positive 'depth' (meters)." % label)
            elif has_on:
                # v0.9.8/v0.9.10: Mode B — 2D planar hole on datum/offset or face anchor
                on = node.get("on")
                if not isinstance(on, dict):
                    errors.append("%s: 'on' must be a datum/face reference object." % label)
                else:
                    if on.get("face") is not None:
                        if not _is_face_anchor(on.get("face")):
                            errors.append("%s: on.face must be a valid face anchor." % label)
                    elif on.get("datum") not in DATUMS:
                        errors.append("%s: on.datum must be one of %s (got %r)." % (label, sorted(DATUMS), on.get("datum")))
                ctr = node.get("center")
                if not (isinstance(ctr, list) and len(ctr) == 2 and all(_is_number(v) for v in ctr)):
                    errors.append("%s: 'center' must be [cx, cy] (meters)." % label)
                thr = node.get("through")
                if thr is not None and not isinstance(thr, bool):
                    errors.append("%s: 'through' must be a boolean." % label)
                if thr is not True and not _is_pos_number(node.get("depth")):
                    errors.append("%s: planar hole requires 'through: true' or positive 'depth' (meters)." % label)
            else:
                # Mode A (legacy v0.5): ref.node_face + depth='through_all'
                ref = node.get("ref") or {}
                nf = ref.get("node_face") or {}
                tgt = nf.get("node")
                if not isinstance(tgt, str) or not tgt:
                    errors.append("%s: ref.node_face.node (an earlier node id) is required." % label)
                elif seen.get(tgt) not in BODY_PRODUCERS:
                    errors.append("%s: ref.node_face.node '%s' must reference an earlier box/extrude node." % (label, tgt))
                if nf.get("selector") not in FACE_SELECTORS:
                    errors.append("%s: ref.node_face.selector %r unsupported in v0.5 (only %s)."
                                  % (label, nf.get("selector"), sorted(FACE_SELECTORS)))
                if ref.get("position") not in POSITIONS:
                    errors.append("%s: ref.position %r unsupported in v0.5 (only %s)."
                                  % (label, ref.get("position"), sorted(POSITIONS)))
                depth = node.get("depth")
                if depth not in THROUGH_DEPTHS:
                    errors.append("%s: 'depth' must be 'through_all' in v0.5 (got %r)." % (label, depth))
            # RFC-003 (Profile 1.4.0) P0-A2: optional inline hole.thread (geometry-neutral metadata)
            ht = node.get("thread")
            if ht is not None:
                tlabel = "%s.thread" % label
                if not isinstance(ht, dict):
                    errors.append("%s: must be an object." % tlabel)
                else:
                    des = ht.get("designation")
                    if not isinstance(des, str) or not des.strip():
                        errors.append("%s.designation: must be a non-empty string." % tlabel)
                    maj = ht.get("major_diameter")
                    if not _is_pos_number(maj):
                        errors.append("%s.major_diameter: must be a positive number (meters)." % tlabel)
                    elif _is_pos_number(node.get("diameter")) and float(maj) <= float(node["diameter"]):
                        errors.append("%s.major_diameter: must exceed hole.diameter (%.6g <= %.6g)."
                                      % (tlabel, float(maj), float(node["diameter"])))
                    if not _is_pos_number(ht.get("pitch")):
                        errors.append("%s.pitch: must be a positive number (meters)." % tlabel)
                    t_depth = ht.get("depth")
                    t_thr = ht.get("through_thread")
                    if t_thr is not None and not isinstance(t_thr, bool):
                        errors.append("%s.through_thread: must be a boolean." % tlabel)
                    has_td = t_depth is not None
                    is_tthr = t_thr is True
                    if has_td == is_tthr:
                        errors.append("%s: specify exactly one of positive 'depth' or 'through_thread: true'." % tlabel)
                    elif has_td:
                        if not _is_pos_number(t_depth):
                            errors.append("%s.depth: must be a positive number (meters)." % tlabel)
                        elif node.get("through") is not True and _is_pos_number(node.get("depth")):
                            if float(t_depth) > float(node["depth"]) + 1e-12:
                                errors.append("%s.depth: must be <= hole.depth (%.6g > %.6g)."
                                              % (tlabel, float(t_depth), float(node["depth"])))
                    elif is_tthr:
                        hole_is_through = (node.get("through") is True) or (node.get("depth") in THROUGH_DEPTHS)
                        if not hole_is_through:
                            errors.append("%s.through_thread: only valid when hole is through." % tlabel)
                    if ht.get("standard") is not None and not isinstance(ht.get("standard"), str):
                        errors.append("%s.standard: must be a string." % tlabel)
                    if ht.get("handedness") is not None and ht.get("handedness") not in THREAD_HANDEDNESS:
                        errors.append("%s.handedness: must be 'right' or 'left'." % tlabel)

        elif ntype == "cosmetic_thread":
            # RFC-003 (Profile 1.4.0) P0-A2: 40th node — geometry-neutral cosmetic thread metadata (dV=0, dA=0)
            pl = node.get("placement")
            if pl not in THREAD_PLACEMENTS:
                errors.append("%s: 'placement' must be 'external' or 'internal' (got %r)." % (label, pl))
            face = node.get("face")
            if not _is_face_anchor(face):
                errors.append("%s: 'face' must be a valid cylinder face anchor ({near:[x,y,z], kind:'cylinder'} or {face_index:N})." % label)
            elif isinstance(face, dict) and face.get("kind") is not None and face.get("kind") != "cylinder":
                errors.append("%s: 'face.kind' must be 'cylinder' (got %r)." % (label, face.get("kind")))
            elif isinstance(face, dict) and face.get("near") == [0, 0, 0] and not face.get("radius"):
                errors.append("%s: 'face.near' cannot be fake [0,0,0] anchor without radius." % label)
            sface = node.get("start_face")
            if sface is not None:
                if not _is_face_anchor(sface):
                    errors.append("%s: 'start_face' must be a valid plane face anchor." % label)
                elif isinstance(sface, dict) and sface.get("kind") is not None and sface.get("kind") != "plane":
                    errors.append("%s: 'start_face.kind' must be 'plane' (got %r)." % (label, sface.get("kind")))
            des = node.get("designation")
            if not isinstance(des, str) or not des.strip():
                errors.append("%s: 'designation' must be a non-empty string." % label)
            maj = node.get("major_diameter")
            if not _is_pos_number(maj):
                errors.append("%s: 'major_diameter' must be a positive number (meters)." % label)
            mnr = node.get("minor_diameter")
            if mnr is not None:
                if not _is_pos_number(mnr):
                    errors.append("%s: 'minor_diameter' must be a positive number (meters)." % label)
                elif _is_pos_number(maj) and float(mnr) >= float(maj):
                    errors.append("%s: 'minor_diameter' must be strictly less than 'major_diameter'." % label)
            if not _is_pos_number(node.get("pitch")):
                errors.append("%s: 'pitch' must be a positive number (meters)." % label)
            has_d = node.get("depth") is not None
            thr = node.get("through")
            if thr is not None and not isinstance(thr, bool):
                errors.append("%s: 'through' must be a boolean." % label)
            is_thr = thr is True
            if has_d == is_thr:
                errors.append("%s: specify exactly one of positive 'depth' or 'through: true'." % label)
            elif has_d and not _is_pos_number(node.get("depth")):
                errors.append("%s: 'depth' must be a positive number (meters)." % label)
            elif has_d and sface is None:
                errors.append("%s: blind cosmetic_thread ('depth') requires 'start_face' (kind='plane')." % label)
            if node.get("standard") is not None and not isinstance(node.get("standard"), str):
                errors.append("%s: 'standard' must be a string." % label)
            if node.get("handedness") is not None and node.get("handedness") not in THREAD_HANDEDNESS:
                errors.append("%s: 'handedness' must be 'right' or 'left'." % label)

        elif ntype == "revolve":
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of a sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                # Like extrude: a revolve consumes the ACTIVE sketch (the axis segment is
                # coordinate-selected, which only works while the sketch is open).
                errors.append("%s: a revolve must immediately follow its sketch node '%s'." % (label, sk))
            axis = node.get("axis")
            axis_ref = node.get("axis_ref")
            if axis is not None and axis_ref is not None:
                errors.append("%s: 'axis' and 'axis_ref' are mutually exclusive." % label)
            elif axis_ref is not None:
                if isinstance(axis_ref, str):
                    if not axis_ref.strip():
                        errors.append("%s: 'axis_ref' string must be non-empty (e.g. 'Axis1' or 'X'/'Y'/'Z')." % label)
                elif isinstance(axis_ref, dict):
                    datums = axis_ref.get("datums")
                    if (not isinstance(datums, list) or len(datums) != 2
                            or not all(d in DATUMS for d in datums) or datums[0] == datums[1]):
                        errors.append("%s: 'axis_ref.datums' must be 2 distinct datums from %s." % (label, sorted(DATUMS)))
                else:
                    errors.append("%s: 'axis_ref' must be an axis name string, 'X'/'Y'/'Z', or {datums:[d1,d2]}." % label)
            else:
                if not isinstance(axis, dict) or not all(_is_number(axis.get(k)) for k in ("x1", "y1", "x2", "y2")):
                    errors.append("%s: 'axis' must be {x1, y1, x2, y2} — the axis SEGMENT's exact 2D "
                                  "sketch coords (or pass 'axis_ref' for an external reference axis)." % label)
                elif axis.get("x1") == axis.get("x2") and axis.get("y1") == axis.get("y2"):
                    errors.append("%s: axis start and end coincide — not a segment." % label)
            if node.get("merge_result") is not None and not isinstance(node.get("merge_result"), bool):
                errors.append("%s: 'merge_result' must be a boolean." % label)
            operation = node.get("operation", "boss")
            if operation not in ("boss", "cut"):
                errors.append("%s: revolve 'operation' must be 'boss' or 'cut' (got %r)." % (label, operation))
            angle = node.get("angle")
            if angle is not None and not _is_pos_number(angle):
                errors.append("%s: 'angle' must be a positive number (RADIANS; omit for a full 360°)." % label)
            if node.get("reversed") is not None and not isinstance(node.get("reversed"), bool):
                errors.append("%s: 'reversed' must be a boolean." % label)
            rev_type = node.get("revolve_type")
            if rev_type is not None and rev_type not in ("one_direction", "mid_plane", "two_direction"):
                errors.append("%s: 'revolve_type' must be 'one_direction', 'mid_plane', or 'two_direction' (got %r)."
                              % (label, rev_type))
            if rev_type == "two_direction" and not _is_pos_number(node.get("angle2")):
                errors.append("%s: revolve_type='two_direction' requires positive 'angle2' (radians)." % label)
            _check_thin(node, label, errors)

        elif ntype == "rib":
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of a sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                errors.append("%s: a rib must immediately follow its sketch node '%s'." % (label, sk))
            if not _is_pos_number(node.get("thickness")):
                errors.append("%s: 'thickness' must be a positive number (meters)." % label)
            for k in ("two_sided", "reverse_thickness_dir", "reverse_material_dir", "is_norm_to_sketch"):
                if node.get(k) is not None and not isinstance(node.get(k), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, k))

        elif ntype == "sketch_3d":
            profile = node.get("profile")
            if not isinstance(profile, list) or len(profile) == 0:
                errors.append("%s: 'profile' must be a non-empty array of 3D primitives." % label)
            else:
                for pi, prim in enumerate(profile):
                    plab = "%s.profile[%d]" % (label, pi)
                    if not isinstance(prim, dict):
                        errors.append("%s: must be an object." % plab)
                        continue
                    pkind = prim.get("kind")
                    if pkind not in SKETCH_3D_PROFILE_KINDS:
                        errors.append("%s: unsupported 3D primitive kind %r (supported: %s)."
                                      % (plab, pkind, sorted(SKETCH_3D_PROFILE_KINDS)))
                        continue
                    if prim.get("construction") is not None and not isinstance(prim.get("construction"), bool):
                        errors.append("%s: 'construction' must be a boolean." % plab)
                    if pkind == "line":
                        for k in ("x1", "y1", "z1", "x2", "y2", "z2"):
                            if not _is_number(prim.get(k)):
                                errors.append("%s: line '%s' must be a number." % (plab, k))
                    elif pkind == "spline":
                        pts = prim.get("points")
                        if not isinstance(pts, list) or len(pts) < 6 or len(pts) % 3 != 0 or not all(_is_number(v) for v in pts):
                            errors.append("%s: 3D spline 'points' must be a flat list [x1,y1,z1,...] of >= 2 3D points (multiple of 3)." % plab)
                    elif pkind == "arc_3point":
                        for k in ("x1", "y1", "z1", "x2", "y2", "z2", "xm", "ym", "zm"):
                            if not _is_number(prim.get(k)):
                                errors.append("%s: arc_3point '%s' must be a number." % (plab, k))
                    elif pkind == "point":
                        for k in ("x", "y", "z"):
                            if not _is_number(prim.get(k)):
                                errors.append("%s: point '%s' must be a number." % (plab, k))

        elif ntype == "helix":
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of the immediately preceding circle sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                errors.append("%s: a helix must immediately follow its base circle sketch node '%s'." % (label, sk))
            dby = node.get("defined_by", "pitch_and_revolution")
            if dby not in HELIX_DEFINED_BY:
                errors.append("%s: unsupported defined_by %r (supported: %s)." % (label, dby, sorted(HELIX_DEFINED_BY)))
            else:
                if dby in ("pitch_and_revolution", "height_and_pitch") and not _is_pos_number(node.get("pitch")):
                    errors.append("%s: 'pitch' must be a positive number (meters) for %s." % (label, dby))
                if dby in ("pitch_and_revolution", "height_and_revolution") and not _is_pos_number(node.get("revolutions")):
                    errors.append("%s: 'revolutions' must be a positive number for %s." % (label, dby))
                if dby in ("height_and_revolution", "height_and_pitch") and not _is_pos_number(node.get("height")):
                    errors.append("%s: 'height' must be a positive number (meters) for %s." % (label, dby))
            if node.get("start_angle") is not None and not _is_number(node.get("start_angle")):
                errors.append("%s: 'start_angle' must be a number (radians)." % label)
            if node.get("taper_angle") is not None and (not _is_number(node.get("taper_angle")) or node.get("taper_angle") < 0):
                errors.append("%s: 'taper_angle' must be a non-negative number (radians)." % label)
            for k in ("clockwise", "reverse", "taper_outward"):
                if node.get(k) is not None and not isinstance(node.get(k), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, k))

        elif ntype == "sweep":
            # Swept boss (v0.7.0 + Stage S2): either standard PROFILE sketch (immediately preceding)
            # OR native circular_diameter > 0 (no profile sketch). Path may be an earlier sketch,
            # sketch_3d, or helix node; optional guide_curves reference earlier sketch / sketch_3d.
            sk = node.get("sketch")
            circ_d = node.get("circular_diameter")
            prev = nodes[pos - 1] if pos > 0 else None
            if circ_d is not None:
                if not _is_pos_number(circ_d):
                    errors.append("%s: 'circular_diameter' must be a positive number (meters)." % label)
                if sk is not None:
                    errors.append("%s: 'sketch' and 'circular_diameter' are mutually exclusive." % label)
            else:
                if not isinstance(sk, str) or not sk:
                    errors.append("%s: 'sketch' (id of the PROFILE sketch node) is required when circular_diameter is omitted." % label)
                elif seen.get(sk) != "sketch":
                    errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            path = node.get("path")
            if not isinstance(path, str) or not path:
                errors.append("%s: 'path' (id of an EARLIER sketch, sketch_3d, helix, projected_curve, or intersection_curve node) is required." % label)
            elif seen.get(path) not in ("sketch", "sketch_3d", "helix", "projected_curve", "intersection_curve"):
                errors.append("%s: 'path' must reference an earlier sketch, sketch_3d, helix, projected_curve, or intersection_curve node (got '%s')." % (label, path))
            elif sk is not None and path == sk:
                errors.append("%s: 'path' and 'sketch' (profile) must be two DIFFERENT nodes." % label)
            if node.get("operation") is not None and node.get("operation") not in ("boss", "cut"):
                errors.append("%s: sweep 'operation' must be 'boss' or 'cut' (got %r)." % (label, node.get("operation")))
            guides = node.get("guide_curves")
            if guides is not None:
                if not isinstance(guides, list) or len(guides) == 0:
                    errors.append("%s: 'guide_curves' must be a non-empty array of earlier sketch/sketch_3d node ids." % label)
                else:
                    for gid in guides:
                        if not isinstance(gid, str) or seen.get(gid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                            errors.append("%s: guide curve '%s' must reference an earlier sketch, sketch_3d, projected_curve, or intersection_curve node." % (label, gid))
            if node.get("merge_result") is not None and not isinstance(node.get("merge_result"), bool):
                errors.append("%s: 'merge_result' must be a boolean." % label)
            if node.get("twist_ctrl") is not None and node.get("twist_ctrl") not in (
                "none", "follow_path", "keep_normal_constant", "along_path",
                "constant_twist", "constant_twist_along_path",
                "normal_constant_twist", "normal_constant_twist_along_path",
            ):
                errors.append("%s: invalid 'twist_ctrl' %r." % (label, node.get("twist_ctrl")))
            if node.get("twist_angle") is not None and not _is_number(node.get("twist_angle")):
                errors.append("%s: 'twist_angle' must be a number (radians)." % label)
            if node.get("twist_turns") is not None and not _is_number(node.get("twist_turns")):
                errors.append("%s: 'twist_turns' must be a number (revolutions)." % label)
            if node.get("via_boss_then_subtract") is not None:
                if not isinstance(node.get("via_boss_then_subtract"), bool):
                    errors.append("%s: 'via_boss_then_subtract' must be a boolean." % label)
                elif node.get("via_boss_then_subtract") is True and node.get("operation") != "cut":
                    errors.append("%s: 'via_boss_then_subtract': true requires operation='cut'." % label)
            ntp = node.get("near_tangent_policy")
            if ntp is not None and ntp not in ("guard", "snap", "allow"):
                errors.append("%s: 'near_tangent_policy' must be one of ('guard', 'snap', 'allow') (got %r)." % (label, ntp))
            if node.get("near_tangent_eps") is not None and not _is_pos_number(node.get("near_tangent_eps")):
                errors.append("%s: 'near_tangent_eps' must be a positive number (meters)." % label)
            _check_thin(node, label, errors)

        elif ntype == "linear_pattern":
            # Linear pattern (v0.7.0): canonical axis direction + flip; SINGLE direction by
            # design (the tool's documented count2/spacing2 second direction is unwired in C# —
            # a grid composes as a pattern OF a pattern instead).
            tgt = node.get("feature")
            seeds = node.get("features")
            bodies = node.get("bodies")
            seed_modes = sum(1 for x in (tgt, seeds, bodies) if x is not None)
            if seed_modes > 1:
                errors.append("%s: 'feature', 'features', and 'bodies' are mutually exclusive." % label)
            elif bodies is not None:
                if not isinstance(bodies, list) or not bodies:
                    errors.append("%s: 'bodies' must be a non-empty array of body indices (>=0) or body names." % label)
                else:
                    for bi, b in enumerate(bodies):
                        ok_b = (isinstance(b, int) and not isinstance(b, bool) and b >= 0) or (isinstance(b, str) and bool(b.strip()))
                        if not ok_b:
                            errors.append("%s.bodies[%d]: must be an integer >= 0 or non-empty body name." % (label, bi))
            elif seeds is not None:
                if not isinstance(seeds, list) or not seeds:
                    errors.append("%s: 'features' must be a non-empty array of earlier feature-node ids." % label)
                else:
                    for seed in seeds:
                        if not isinstance(seed, str) or not seed:
                            errors.append("%s: every entry in 'features' must be a node id." % label)
                        elif seen.get(seed) not in FEATURE_PRODUCERS:
                            errors.append("%s: seed '%s' must reference an earlier feature-producing node."
                                          % (label, seed))
            elif not isinstance(tgt, str) or not tgt:
                errors.append("%s: 'feature' (one seed), 'features' (multiple seeds), or 'bodies' is required." % label)
            elif seen.get(tgt) not in FEATURE_PRODUCERS:
                errors.append("%s: 'feature' must reference an earlier %s node (got '%s')."
                              % (label, "/".join(sorted(FEATURE_PRODUCERS)), tgt))
            if node.get("direction") not in PATTERN_DIRECTIONS:
                errors.append("%s: 'direction' must be one of %s (got %r)."
                              % (label, sorted(PATTERN_DIRECTIONS), node.get("direction")))
            if not _is_pos_number(node.get("spacing")):
                errors.append("%s: 'spacing' must be a positive number (meters between instances)." % label)
            count = node.get("count")
            if not (isinstance(count, int) and not isinstance(count, bool) and count >= 2):
                errors.append("%s: 'count' must be an integer >= 2 (total instances incl. the seed)." % label)
            if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                errors.append("%s: 'flip' must be a boolean (pattern toward the negative axis)." % label)

        elif ntype == "circular_pattern":
            tgt = node.get("feature")
            seeds = node.get("features")
            bodies = node.get("bodies")
            seed_modes = sum(1 for x in (tgt, seeds, bodies) if x is not None)
            if seed_modes > 1:
                errors.append("%s: 'feature', 'features', and 'bodies' are mutually exclusive." % label)
            elif bodies is not None:
                if not isinstance(bodies, list) or not bodies:
                    errors.append("%s: 'bodies' must be a non-empty array of body indices (>=0) or body names." % label)
                else:
                    for bi, b in enumerate(bodies):
                        ok_b = (isinstance(b, int) and not isinstance(b, bool) and b >= 0) or (isinstance(b, str) and bool(b.strip()))
                        if not ok_b:
                            errors.append("%s.bodies[%d]: must be an integer >= 0 or non-empty body name." % (label, bi))
            elif seeds is not None:
                if not isinstance(seeds, list) or not seeds:
                    errors.append("%s: 'features' must be a non-empty array of earlier feature-node ids." % label)
                else:
                    for seed in seeds:
                        if not isinstance(seed, str) or not seed:
                            errors.append("%s: every entry in 'features' must be a node id." % label)
                        elif seen.get(seed) not in FEATURE_PRODUCERS:
                            errors.append("%s: seed '%s' must reference an earlier feature-producing node."
                                          % (label, seed))
            elif not isinstance(tgt, str) or not tgt:
                errors.append("%s: 'feature' (one seed) or 'features' (multiple seeds) is required." % label)
            elif seen.get(tgt) not in FEATURE_PRODUCERS:
                errors.append("%s: 'feature' must reference an earlier %s node (got '%s')."
                              % (label, "/".join(sorted(FEATURE_PRODUCERS)), tgt))
            if node.get("geometry_pattern") is not None and not isinstance(node.get("geometry_pattern"), bool):
                errors.append("%s: 'geometry_pattern' must be a boolean." % label)
            if node.get("knit_surfaces") is not None and not isinstance(node.get("knit_surfaces"), bool):
                errors.append("%s: 'knit_surfaces' must be a boolean." % label)
            axis = node.get("axis")
            datums = axis.get("datums") if isinstance(axis, dict) else None
            if (not isinstance(datums, list) or len(datums) != 2
                    or any(d not in DATUMS for d in datums) or datums[0] == datums[1]):
                errors.append("%s: axis.datums must be two DISTINCT canonical datums out of %s."
                              % (label, sorted(DATUMS)))
            count = node.get("count")
            if not (isinstance(count, int) and not isinstance(count, bool) and count >= 2):
                errors.append("%s: 'count' must be an integer >= 2 (total instances incl. the seed)." % label)
            angle = node.get("angle_deg")
            if not _is_pos_number(angle) or angle > 360:
                errors.append("%s: 'angle_deg' must be a number in (0, 360]." % label)
            eq = node.get("equal_spacing")
            if eq is not None and not isinstance(eq, bool):
                errors.append("%s: 'equal_spacing' must be a boolean." % label)

        elif ntype == "shell":
            if not _is_pos_number(node.get("thickness")):
                errors.append("%s: shell 'thickness' must be a positive number (meters)." % label)
            if node.get("outward") is not None and not isinstance(node.get("outward"), bool):
                errors.append("%s: shell 'outward' must be a boolean." % label)
            remove_faces = node.get("remove_faces")
            if remove_faces is not None:
                if not isinstance(remove_faces, list):
                    errors.append("%s: shell 'remove_faces' must be an array of face indices or face anchors." % label)
                else:
                    for rj, rf in enumerate(remove_faces):
                        if isinstance(rf, int) and not isinstance(rf, bool) and rf >= 0:
                            continue
                        if isinstance(rf, dict):
                            has_fi = isinstance(rf.get("face_index"), int) and not isinstance(rf.get("face_index"), bool) and rf.get("face_index") >= 0
                            has_near = _is_point3(rf.get("near"))
                            if has_fi != has_near:
                                continue
                        errors.append("%s.remove_faces[%d]: must be an integer >= 0 or a face anchor ({near:[x,y,z]} or {face_index:N})." % (label, rj))

        elif ntype == "fillet":
            if node.get("fillet_policy") is not None and node.get("fillet_policy") not in FILLET_POLICIES:
                errors.append("%s: 'fillet_policy' must be one of %s." % (label, sorted(FILLET_POLICIES)))
            if node.get("propagate_tangent") is not None and not isinstance(node.get("propagate_tangent"), bool):
                errors.append("%s: 'propagate_tangent' must be a boolean." % label)
            if node.get("keep_features") is not None and not isinstance(node.get("keep_features"), bool):
                errors.append("%s: 'keep_features' must be a boolean." % label)
            if node.get("mode") in ("full_round", "face"):
                is_face_mode = node.get("mode") == "face"
                if is_face_mode and not (isinstance(node.get("radius"), (int, float)) and not isinstance(node.get("radius"), bool) and node.get("radius") > 0):
                    errors.append("%s: face fillet requires positive 'radius'." % label)
                fsets = node.get("face_sets")
                valid_len = (len(fsets) in (1, 2)) if is_face_mode else (len(fsets) == 3)
                if not isinstance(fsets, list) or not valid_len:
                    errors.append("%s: %s fillet requires 'face_sets' with %s non-empty face-anchor arrays." % (
                        label, node.get("mode"), "1 or 2" if is_face_mode else "exactly 3"))
                else:
                    for si, fset in enumerate(fsets):
                        if not isinstance(fset, list) or not fset:
                            errors.append("%s.face_sets[%d]: must be a non-empty array of face anchors." % (label, si))
                        else:
                            for fi, fa in enumerate(fset):
                                if not _is_face_anchor(fa):
                                    errors.append("%s.face_sets[%d][%d]: must be a valid face anchor ({near:[x,y,z]} or {face_index:N})." % (label, si, fi))
            else:
                if not _is_pos_number(node.get("radius")):
                    errors.append("%s: 'radius' must be a positive number (meters)." % label)
                ct = node.get("conic_type")
                if ct is not None:
                    if not (isinstance(ct, int) and not isinstance(ct, bool) and 0 <= ct <= 3):
                        errors.append("%s: 'conic_type' must be an integer in 0..3 (got %r)." % (label, ct))
                cr = node.get("conic_rho")
                if cr is not None:
                    if not _is_number(cr):
                        errors.append("%s: 'conic_rho' must be a number (got %r)." % (label, cr))
                    elif ct == 1 and not (0.0 < float(cr) < 1.0):
                        errors.append("%s: 'conic_rho' must be strictly in (0, 1) when conic_type == 1 (got %r)." % (label, cr))
                    elif ct == 2 and float(cr) <= 0.0:
                        errors.append("%s: 'conic_rho' must be > 0 (meters) when conic_type == 2 (got %r)." % (label, cr))
                elif ct == 1:
                    errors.append("%s: 'conic_rho' in (0, 1) is required when conic_type == 1." % label)
                elif ct == 2:
                    errors.append("%s: 'conic_rho' > 0 is required when conic_type == 2." % label)
                _validate_edge_selection(node, label, errors)

        elif ntype == "chamfer":
            # Same hybrid edge anchors / edge_conditions / select_all_edges as fillet (IR-ADR-008 + v0.6.0).
            ctype = node.get("chamfer_type", "distance_angle")
            if ctype not in CHAMFER_TYPES:
                errors.append("%s: 'chamfer_type' must be one of %s (got %r)."
                              % (label, sorted(CHAMFER_TYPES), ctype))
            if not _is_pos_number(node.get("distance")):
                errors.append("%s: 'distance' (first-face setback D1) must be a positive number (meters)." % label)
            if ctype == "distance_distance":
                if not _is_pos_number(node.get("distance2")):
                    errors.append("%s: chamfer_type 'distance_distance' requires 'distance2' "
                                  "(second-face setback D2) as a positive number (meters)." % label)
            else:  # distance_angle
                angle = node.get("angle")
                if angle is not None and not _is_pos_number(angle):
                    errors.append("%s: 'angle' must be a positive number (RADIANS; omit for 45°)." % label)
            if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                errors.append("%s: 'flip' must be a boolean (distance_distance side swap)." % label)
            if node.get("propagate_tangent") is not None and not isinstance(node.get("propagate_tangent"), bool):
                errors.append("%s: 'propagate_tangent' must be a boolean." % label)
            if node.get("keep_features") is not None and not isinstance(node.get("keep_features"), bool):
                errors.append("%s: 'keep_features' must be a boolean." % label)
            _validate_edge_selection(node, label, errors)

        elif ntype == "sheet_metal":
            # Base flange: consumes the ACTIVE sketch, so it must immediately follow its sketch
            # (same grammar as extrude/revolve/rib).
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of a sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                errors.append("%s: a sheet_metal base flange must immediately follow its sketch node '%s'." % (label, sk))
            if not _is_pos_number(node.get("thickness")):
                errors.append("%s: 'thickness' must be a positive number (meters)." % label)
            if node.get("bend_radius") is not None and not _is_pos_number(node.get("bend_radius")):
                errors.append("%s: 'bend_radius' must be a positive number (meters) when present." % label)
            kf = node.get("k_factor")
            if kf is not None and not (_is_number(kf) and 0 < kf < 1):
                errors.append("%s: 'k_factor' must be a number in (0, 1) when present." % label)
            if node.get("reverse_thickness") is not None and not isinstance(node.get("reverse_thickness"), bool):
                errors.append("%s: 'reverse_thickness' must be a boolean." % label)
            if node.get("symmetric_thickness") is not None and not isinstance(node.get("symmetric_thickness"), bool):
                errors.append("%s: 'symmetric_thickness' must be a boolean." % label)
            if node.get("width") is not None and not _is_pos_number(node.get("width")):
                errors.append("%s: 'width' must be a positive number (meters) when present." % label)
            if node.get("mid_plane") is not None:
                if not isinstance(node.get("mid_plane"), bool):
                    errors.append("%s: 'mid_plane' must be a boolean." % label)
                elif node.get("mid_plane") is True and not _is_pos_number(node.get("width")):
                    errors.append("%s: 'mid_plane=true' requires 'width' > 0." % label)

        elif ntype == "sketched_bend":
            # Bend line(s) come from the ACTIVE sketch — must immediately follow its sketch.
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of the bend-line sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                errors.append("%s: a sketched_bend must immediately follow its sketch node '%s'." % (label, sk))
            angle = node.get("angle")
            if angle is not None and not _is_pos_number(angle):
                errors.append("%s: 'angle' must be a positive number (RADIANS; omit for 90°)." % label)
            if node.get("radius") is not None and not _is_pos_number(node.get("radius")):
                errors.append("%s: 'radius' must be a positive number (meters); OMIT it to use the "
                              "sheet's default bend radius." % label)
            posn = node.get("position")
            if posn is not None and posn not in BEND_POSITIONS:
                errors.append("%s: 'position' must be one of %s (got %r)."
                              % (label, sorted(BEND_POSITIONS), posn))
            if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                errors.append("%s: 'flip' must be a boolean." % label)
            fixed = node.get("fixed")
            if not isinstance(fixed, dict) or not _is_point3(fixed.get("near")):
                errors.append("%s: 'fixed' must be {near:[x,y,z], hint?} — a 3D point ON the sheet "
                              "face, on the SIDE that stays put (PRE-bend geometry)." % label)

        elif ntype == "edge_flange":
            # TWO MODES (v0.7.0 / v0.3.0): (A) custom profile — frame+profile given, the reverse-replay
            # three-phase flow; (B) simple LENGTH — `length` given instead, ONE tool call supporting
            # single `edge` or multi-edge `edges`, explicit `radius`, `position`, `length_type`, `gap`, `flip`.
            edge = node.get("edge")
            edges_list = node.get("edges")
            if edges_list is not None:
                if edge is not None:
                    errors.append("%s: specify either 'edge' or 'edges', not both." % label)
                elif not isinstance(edges_list, list) or len(edges_list) == 0:
                    errors.append("%s: 'edges' must be a non-empty array of {near:[x,y,z]} anchors." % label)
                else:
                    for ei, ea in enumerate(edges_list):
                        if not isinstance(ea, dict) or not _is_point3(ea.get("near")):
                            errors.append("%s.edges[%d]: must be {near:[x,y,z], hint?}." % (label, ei))
            elif not isinstance(edge, dict) or not _is_point3(edge.get("near")):
                errors.append("%s: 'edge' must be {near:[x,y,z], hint?} — a 3D point ON the attach "
                              "edge (the reader's edge `mid`)." % label)
            angle = node.get("angle")
            if angle is not None and not _is_pos_number(angle):
                errors.append("%s: 'angle' must be a positive number (RADIANS; omit for 90°)." % label)
            length = node.get("length")
            frame = node.get("frame")
            profile = node.get("profile")
            if length is not None:
                # MODE B — simple/multi-edge length flange (v0.3.0 full param parity).
                if not _is_pos_number(length):
                    errors.append("%s: 'length' must be a positive number (meters)." % label)
                if frame is not None or profile is not None:
                    errors.append("%s: 'length' (simple mode) and 'frame'/'profile' (custom-profile "
                                  "mode) are mutually exclusive." % label)
                if node.get("radius") is not None and not _is_pos_number(node.get("radius")):
                    errors.append("%s: 'radius' must be a positive number (meters)." % label)
                posn = node.get("position")
                if posn is not None and posn not in EDGE_FLANGE_POSITIONS:
                    errors.append("%s: 'position' must be one of %s (got %r)."
                                  % (label, sorted(EDGE_FLANGE_POSITIONS), posn))
                ltype = node.get("length_type")
                if ltype is not None and ltype not in EDGE_FLANGE_LENGTH_TYPES:
                    errors.append("%s: 'length_type' must be one of %s (got %r)."
                                  % (label, sorted(EDGE_FLANGE_LENGTH_TYPES), ltype))
                gap = node.get("gap")
                if gap is not None and (not _is_number(gap) or abs(gap) > 0.5):
                    errors.append("%s: 'gap' must be a finite number in meters (|gap| <= 0.5; negative allowed for overlap)." % label)
                if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                    errors.append("%s: 'flip' must be a boolean." % label)
                rtype = node.get("relief_type")
                if rtype is not None and rtype not in ("rectangular", "obround", "tear"):
                    errors.append("%s: 'relief_type' must be 'rectangular', 'obround', or 'tear' (got %r)." % (label, rtype))
                for rk in ("relief_ratio", "relief_width", "relief_depth"):
                    if node.get(rk) is not None and not _is_pos_number(node.get(rk)):
                        errors.append("%s: '%s' must be a positive number." % (label, rk))
                if node.get("use_default_relief") is not None and not isinstance(node.get("use_default_relief"), bool):
                    errors.append("%s: 'use_default_relief' must be a boolean." % label)
            else:
                # MODE A — custom profile (single edge: frame+profile, OR multi-edge: edges+profiles).
                profiles_list = node.get("profiles")
                if edges_list is not None:
                    if not isinstance(profiles_list, list) or len(profiles_list) != len(edges_list):
                        errors.append("%s: multi-edge custom profile requires 'profiles' array matching len(edges)." % label)
                    else:
                        for pi, pobj in enumerate(profiles_list):
                            if not isinstance(pobj, dict):
                                errors.append("%s.profiles[%d]: must be {frame, profile}." % (label, pi))
                                continue
                            pf = pobj.get("frame")
                            pp = pobj.get("profile")
                            if (not isinstance(pf, dict)
                                    or not all(_is_point3(pf.get(k)) for k in ("origin", "xdir", "ydir"))):
                                errors.append("%s.profiles[%d]: 'frame' is REQUIRED {origin, xdir, ydir}." % (label, pi))
                            if not isinstance(pp, list) or len(pp) == 0:
                                errors.append("%s.profiles[%d]: 'profile' must be a non-empty array of primitives." % (label, pi))
                            else:
                                for j, prim in enumerate(pp):
                                    _check_profile_prim(prim, "%s.profiles[%d].profile[%d]" % (label, pi, j), errors)
                else:
                    if (not isinstance(frame, dict)
                            or not all(_is_point3(frame.get(k)) for k in ("origin", "xdir", "ydir"))):
                        errors.append("%s: 'frame' is REQUIRED {origin, xdir, ydir} — the ORIGINAL profile "
                                      "sketch's frame; the generated sketch's frame is unpredictable, so "
                                      "the coordinate transform is mandatory (or give 'length' for the "
                                      "simple full-width flange)." % label)
                    if not isinstance(profile, list) or len(profile) == 0:
                        errors.append("%s: 'profile' must be a non-empty array of primitives (the ORIGINAL "
                                      "profile sketch's segments, original 2D coords)." % label)
                    else:
                        for j, prim in enumerate(profile):
                            _check_profile_prim(prim, "%s.profile[%d]" % (label, j), errors)
                if node.get("radius") is not None and not _is_pos_number(node.get("radius")):
                    errors.append("%s: 'radius' must be a positive number (meters); OMIT it to use the "
                                  "sheet's default bend radius." % label)
                posn = node.get("position")
                if posn is not None and posn not in EDGE_FLANGE_POSITIONS:
                    errors.append("%s: 'position' must be one of %s (got %r)."
                                  % (label, sorted(EDGE_FLANGE_POSITIONS), posn))
                gap = node.get("gap")
                if gap is not None and (not _is_number(gap) or abs(gap) > 0.5):
                    errors.append("%s: 'gap' must be a finite number in meters (|gap| <= 0.5; negative allowed for overlap)." % label)
                rtype = node.get("relief_type")
                if rtype is not None and rtype not in ("rectangular", "obround", "tear"):
                    errors.append("%s: 'relief_type' must be 'rectangular', 'obround', or 'tear' (got %r)." % (label, rtype))
                for rk in ("relief_ratio", "relief_width", "relief_depth"):
                    if node.get(rk) is not None and not _is_pos_number(node.get(rk)):
                        errors.append("%s: '%s' must be a positive number." % (label, rk))
                if node.get("use_default_relief") is not None and not isinstance(node.get("use_default_relief"), bool):
                    errors.append("%s: 'use_default_relief' must be a boolean." % label)
                if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                    errors.append("%s: 'flip' must be a boolean." % label)

        elif ntype == "hem":
            htype = node.get("hem_type", "closed")
            if htype not in HEM_TYPES:
                errors.append("%s: 'hem_type' must be one of %s (got %r)." % (label, sorted(HEM_TYPES), htype))
            edges_list = node.get("edges")
            if not isinstance(edges_list, list) or len(edges_list) == 0:
                errors.append("%s: 'edges' must be a non-empty array of {near:[x,y,z]} anchors." % label)
            else:
                for ei, ea in enumerate(edges_list):
                    if not isinstance(ea, dict) or not _is_point3(ea.get("near")):
                        errors.append("%s.edges[%d]: must be {near:[x,y,z], hint?}." % (label, ei))
            for pk in ("length", "gap", "angle", "radius"):
                if node.get(pk) is not None and not _is_pos_number(node.get(pk)):
                    errors.append("%s: '%s' must be a positive number." % (label, pk))
            if node.get("miter_gap") is not None and (not _is_number(node.get("miter_gap")) or node.get("miter_gap") < 0):
                errors.append("%s: 'miter_gap' must be a non-negative number (meters)." % label)
            posn = node.get("position")
            if posn is not None and posn not in ("material_inside", "bend_outside"):
                errors.append("%s: 'position' must be 'material_inside' or 'bend_outside' (got %r)." % (label, posn))
            if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                errors.append("%s: 'flip' must be a boolean." % label)

        elif ntype == "curve_pattern":
            curve = node.get("curve")
            if not isinstance(curve, str) or not curve or seen.get(curve) not in ("sketch", "sketch_3d", "helix"):
                errors.append("%s: 'curve' must reference an earlier sketch, sketch_3d, or helix node." % label)
            has_f = node.get("feature") is not None
            has_fs = node.get("features") is not None
            has_b = node.get("bodies") is not None
            if sum(1 for x in (has_f, has_fs, has_b) if x) != 1:
                errors.append("%s: specify exactly one of 'feature', 'features', or 'bodies'." % label)
            elif has_f:
                fid = node.get("feature")
                if not isinstance(fid, str) or seen.get(fid) not in FEATURE_PRODUCERS:
                    errors.append("%s: 'feature' must reference an earlier feature-producing node." % label)
            elif has_fs:
                flist = node.get("features")
                if not isinstance(flist, list) or len(flist) == 0:
                    errors.append("%s: 'features' must be a non-empty array of earlier feature-producing node ids." % label)
                else:
                    for fid in flist:
                        if not isinstance(fid, str) or seen.get(fid) not in FEATURE_PRODUCERS:
                            errors.append("%s: seed '%s' must reference an earlier feature-producing node." % (label, fid))
            else:
                blist = node.get("bodies")
                if not isinstance(blist, list) or len(blist) == 0 or not all(
                    (isinstance(b, int) and not isinstance(b, bool) and b >= 0) or (isinstance(b, str) and b.strip())
                    for b in blist
                ):
                    errors.append("%s: 'bodies' must be a non-empty array of 0-based solid body indices or body names." % label)
            cnt = node.get("count")
            if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt < 2:
                errors.append("%s: 'count' must be an integer >= 2." % label)
            if node.get("spacing") is not None and not _is_pos_number(node.get("spacing")):
                errors.append("%s: 'spacing' must be a positive number (meters)." % label)
            for bk in ("equal_spacing", "flip", "tangent_to_curve", "offset_curve", "geometry_pattern"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "mirror":
            plane = node.get("plane")
            datum = plane.get("datum") if isinstance(plane, dict) else None
            pface = plane.get("face") if isinstance(plane, dict) else None
            if pface is not None:
                if datum is not None:
                    errors.append("%s: plane.datum and plane.face are mutually exclusive." % label)
                if not _is_face_anchor(pface):
                    errors.append("%s: plane.face must be a valid face anchor ({near:[x,y,z]} or {face_index:N})." % label)
            elif datum not in DATUMS:
                errors.append("%s: plane.datum must be one of %s (or provide plane.face anchor; got %r)."
                              % (label, sorted(DATUMS), datum))
            elif plane.get("offset") is not None and not _is_number(plane.get("offset")):
                errors.append("%s: plane.offset must be a number (meters)." % label)
            if node.get("geometry_pattern") is not None and not isinstance(node.get("geometry_pattern"), bool):
                errors.append("%s: 'geometry_pattern' must be a boolean." % label)
            if node.get("knit_surfaces") is not None and not isinstance(node.get("knit_surfaces"), bool):
                errors.append("%s: 'knit_surfaces' must be a boolean." % label)
            feats = node.get("features")
            bodies = node.get("bodies")
            if bodies is not None:
                if feats is not None:
                    errors.append("%s: 'features' and 'bodies' are mutually exclusive." % label)
                if not isinstance(bodies, list) or not bodies:
                    errors.append("%s: 'bodies' must be a non-empty array of body indices (>=0) or body names." % label)
                else:
                    for bi, b in enumerate(bodies):
                        ok_b = (isinstance(b, int) and not isinstance(b, bool) and b >= 0) or (isinstance(b, str) and bool(b.strip()))
                        if not ok_b:
                            errors.append("%s.bodies[%d]: must be an integer >= 0 or non-empty body name." % (label, bi))
            elif not isinstance(feats, list) or len(feats) == 0:
                errors.append("%s: 'features' (or 'bodies') must be a non-empty array." % label)
            else:
                for fid in feats:
                    if not isinstance(fid, str) or not fid:
                        errors.append("%s: each mirrored feature must be a node id (non-empty string)." % label)
                    elif seen.get(fid) not in FEATURE_PRODUCERS:
                        errors.append("%s: feature '%s' must reference an earlier %s node."
                                      % (label, fid, "/".join(sorted(FEATURE_PRODUCERS))))

        elif ntype == "component":
            # Component occurrence: accepts EITHER:
            #   - source: {path: '<.SLDPRT or .SLDASM>', hash?: 'sha256:...'}
            #   - subassembly_graph: inline nested assembly Feature Graph IR (v0.5.1 Track B2)
            #   - subassembly_artifact: path to a subassembly *.analysis.json whose ir.graph is built recursively
            src = node.get("source")
            sub_graph = node.get("subassembly_graph")
            sub_art = node.get("subassembly_artifact")
            src_modes = sum(1 for x in (src, sub_graph, sub_art) if x is not None)
            if src_modes == 0:
                errors.append("%s: component requires one of 'source', 'subassembly_graph', or 'subassembly_artifact'." % label)
            elif src_modes > 1:
                errors.append("%s: 'source', 'subassembly_graph', and 'subassembly_artifact' are mutually exclusive." % label)
            elif src is not None:
                if not isinstance(src, dict):
                    errors.append("%s: 'source' must be {path: '<part or subassembly file>' | doc_key: '<document key>', hash?: 'sha256:...'}." % label)
                else:
                    has_path = isinstance(src.get("path"), str) and bool(src.get("path").strip())
                    has_doc_key = isinstance(src.get("doc_key"), str) and bool(src.get("doc_key").strip())
                    if not (has_path or has_doc_key):
                        errors.append("%s: 'source' must be {path: '<part or subassembly file>', hash?: 'sha256:...'} or {doc_key: '<envelope document key>'}." % label)
                    elif src.get("hash") is not None and not isinstance(src.get("hash"), str):
                        errors.append("%s: source.hash must be a string when present." % label)
                    if has_doc_key and doc_registry is not None and src.get("doc_key").strip() not in doc_registry:
                        errors.append(
                            "%s: DOC_KEY_UNRESOLVED — component source.doc_key '%s' not found in envelope document registry."
                            % (label, src.get("doc_key").strip())
                        )
            elif sub_graph is not None:
                if not isinstance(sub_graph, dict):
                    errors.append("%s: 'subassembly_graph' must be a Feature Graph IR object." % label)
                else:
                    sub_errs = validate(sub_graph, require_sketch_frame=require_sketch_frame)
                    for se in sub_errs:
                        errors.append("%s.subassembly_graph: %s" % (label, se))
            elif sub_art is not None:
                if not isinstance(sub_art, str) or not sub_art.strip():
                    errors.append("%s: 'subassembly_artifact' must be a non-empty file path string." % label)
            if node.get("save_as") is not None and (not isinstance(node.get("save_as"), str) or not node.get("save_as").strip()):
                errors.append("%s: 'save_as' must be a non-empty .SLDASM path string." % label)
            if node.get("children") is not None and (not isinstance(node.get("children"), int) or isinstance(node.get("children"), bool) or node.get("children") < 0):
                errors.append("%s: 'children' must be an integer >= 0." % label)
            tr = node.get("transform")
            if (not isinstance(tr, list) or len(tr) != 13
                    or not all(_is_number(v) for v in tr)):
                errors.append("%s: 'transform' must be 13 numbers (9 rotation row-major + "
                              "3 translation (meters) + scale) — the reader's exact layout." % label)
            if node.get("fixed") is not None and not isinstance(node.get("fixed"), bool):
                errors.append("%s: 'fixed' must be a boolean." % label)
            if node.get("placement") is not None and node.get("placement") not in ("fixed", "float"):
                errors.append("%s: 'placement' must be 'fixed' or 'float' (got %r)." % (label, node.get("placement")))
            if node.get("config") is not None and not isinstance(node.get("config"), str):
                errors.append("%s: 'config' must be a string (referenced configuration name)." % label)
            inst_name = node.get("instance_name")
            if inst_name is not None:
                if not isinstance(inst_name, str) or not inst_name.strip() or "/" in inst_name or "@" in inst_name:
                    errors.append("%s: 'instance_name' must be a non-empty string without '/' or '@'." % label)
            rot_order = node.get("rotation_order")
            if rot_order is not None and rot_order not in ("row_major", "column_major"):
                errors.append("%s: 'rotation_order' must be 'row_major' or 'column_major' (got %r)." % (label, rot_order))
            if seen_mate:
                errors.append("%s: components must come BEFORE all mates (components in tree "
                              "order, then mates in creation order)." % label)

        elif ntype == "component_pattern":
            ptype = node.get("pattern_type")
            if ptype not in ("linear", "circular"):
                errors.append("%s: component_pattern 'pattern_type' must be 'linear' or 'circular' (got %r)." % (label, ptype))
            comps = node.get("components")
            if not isinstance(comps, list) or len(comps) == 0:
                errors.append("%s: component_pattern 'components' must be a non-empty list of earlier component node IDs." % label)
            else:
                for ci, cid in enumerate(comps):
                    if not isinstance(cid, str) or seen.get(cid) != "component":
                        errors.append("%s.components[%d]: '%s' must reference an earlier component node." % (label, ci, cid))
            cnt = node.get("count")
            if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt < 2:
                errors.append("%s: component_pattern 'count' must be an integer >= 2." % label)
            if ptype == "linear":
                if not _is_pos_number(node.get("spacing")):
                    errors.append("%s: linear component_pattern requires positive 'spacing' (meters)." % label)
                if node.get("direction") is not None and not isinstance(node.get("direction"), str):
                    errors.append("%s: 'direction' must be a string." % label)
                if node.get("direction2") is not None and not isinstance(node.get("direction2"), str):
                    errors.append("%s: 'direction2' must be a string." % label)
                if node.get("spacing2") is not None and (not _is_number(node.get("spacing2")) or node.get("spacing2") < 0):
                    errors.append("%s: 'spacing2' must be a non-negative number." % label)
                cnt2 = node.get("count2")
                if cnt2 is not None and (not isinstance(cnt2, int) or isinstance(cnt2, bool) or cnt2 < 1):
                    errors.append("%s: 'count2' must be an integer >= 1." % label)
                if node.get("flip2") is not None and not isinstance(node.get("flip2"), bool):
                    errors.append("%s: 'flip2' must be a boolean." % label)
            elif ptype == "circular":
                if node.get("axis") is not None and not isinstance(node.get("axis"), str):
                    errors.append("%s: 'axis' must be a string." % label)
                if node.get("angle") is not None and (not _is_pos_number(node.get("angle")) or float(node.get("angle")) > 2.0 * math.pi + 1e-6):
                    errors.append("%s: 'angle' must be in (0, 2*pi] radians." % label)
                if node.get("spacing_deg") is not None and (not _is_pos_number(node.get("spacing_deg")) or float(node.get("spacing_deg")) > 360.0 + 1e-6):
                    errors.append("%s: 'spacing_deg' must be in (0, 360] degrees." % label)
                if node.get("equal_spacing") is not None and not isinstance(node.get("equal_spacing"), bool):
                    errors.append("%s: 'equal_spacing' must be a boolean." % label)
            if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                errors.append("%s: 'flip' must be a boolean." % label)
            skip_inst = node.get("skip_instances")
            if skip_inst is not None:
                if not isinstance(skip_inst, list) or not all(isinstance(s, int) and not isinstance(s, bool) and s >= 1 for s in skip_inst):
                    errors.append("%s: 'skip_instances' must be a list of integers >= 1." % label)

        elif ntype == "mate":
            seen_mate = True
            mt = node.get("mate_type")
            if mt not in MATE_TYPES:
                errors.append("%s: 'mate_type' must be one of %s (got %r)."
                              % (label, sorted(MATE_TYPES), mt))
            al = node.get("alignment")
            if al is not None and al not in MATE_ALIGNMENTS:
                errors.append("%s: 'alignment' must be one of %s (got %r)."
                              % (label, sorted(MATE_ALIGNMENTS), al))
            if mt in ("distance", "angle") and not _is_number(node.get("value")):
                errors.append("%s: mate_type '%s' requires 'value' (SI — meters / RADIANS, C4)."
                              % (label, mt))
            if mt == "screw":
                spitch = node.get("pitch")
                sval = node.get("value")
                if spitch is not None and not _is_pos_number(spitch):
                    errors.append("%s: screw 'pitch' must be a positive number (meters/revolution)." % label)
                elif spitch is None and (sval is None or not _is_pos_number(sval)):
                    errors.append("%s: mate_type 'screw' requires positive 'pitch' (meters/revolution) or positive 'value'." % label)
            if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                errors.append("%s: 'flip' must be a boolean." % label)
            if node.get("lock_rotation") is not None and not isinstance(node.get("lock_rotation"), bool):
                errors.append("%s: 'lock_rotation' must be a boolean." % label)
            if node.get("rebuild") is not None and not isinstance(node.get("rebuild"), bool):
                errors.append("%s: 'rebuild' must be a boolean." % label)
            if mt == "gear":
                for gk in ("gear_ratio_num", "gear_ratio_den"):
                    if node.get(gk) is not None and not _is_pos_number(node.get(gk)):
                        errors.append("%s: gear '%s' must be a positive number." % (label, gk))
            for lk in ("value_min", "value_max"):
                if node.get(lk) is not None and not _is_number(node.get(lk)):
                    errors.append("%s: '%s' must be a number." % (label, lk))
            sides = node.get("sides")
            if mt == "lock" and isinstance(sides, list) and len(sides) == 1:
                s0 = sides[0]
                if not isinstance(s0, dict):
                    errors.append("%s.sides[0] must be an object." % label)
                else:
                    cid = s0.get("component")
                    if not isinstance(cid, str) or not cid or seen.get(cid) != "component":
                        errors.append("%s.sides[0]: component '%s' must reference an earlier component node." % (label, cid))
                    elif s0.get("anchor") is not None and not isinstance(s0.get("anchor"), dict):
                        errors.append("%s.sides[0]: anchor must be an object when present." % label)
                    elif s0.get("kind") not in (None, "component") and s0.get("anchor") is None:
                        errors.append("%s.sides[0]: single-side lock mate must use kind='component' or omit kind/anchor." % label)
                continue
            expected_sides = 4 if mt == "width" else 2
            if not isinstance(sides, list) or len(sides) != expected_sides:
                errors.append("%s: 'sides' must be exactly %d entries%s."
                              % (label, expected_sides,
                                 " (2 width + 2 tab for width mate)" if mt == "width" else
                                 " [{component: <node id>, anchor: {kind, near, hint?}}, ...]"))
            else:
                for j, side in enumerate(sides):
                    swhere = "%s.sides[%d]" % (label, j)
                    if not isinstance(side, dict):
                        errors.append("%s must be an object." % swhere)
                        continue
                    cid = side.get("component")
                    if not isinstance(cid, str) or not cid:
                        errors.append("%s: 'component' (an earlier component node id, '<node_id>/<child_name>', or '@assembly') is required." % swhere)
                    elif cid == "@assembly":
                        pass
                    elif "/" in cid:
                        root_cid, child_rel = cid.split("/", 1)
                        if not root_cid or not child_rel or seen.get(root_cid) != "component":
                            avail_cids = [k for k, v in seen.items() if v == "component"]
                            hint = (" Available component node ids: %s." % avail_cids[:12]) if avail_cids else ""
                            errors.append(
                                "%s: nested component path '%s' must use '<earlier_component_node_id>/<child_runtime_name>' "
                                "(e.g. 'n35/PCB_txt-1'; keep the IR node id prefix, not the runtime assembly occurrence name).%s"
                                % (swhere, cid, hint)
                            )
                    elif seen.get(cid) != "component":
                        errors.append("%s: component '%s' must reference an earlier component node." % (swhere, cid))
                    anchor = side.get("anchor")
                    if not isinstance(anchor, dict):
                        errors.append("%s: anchor must be an object ({kind, near:[x,y,z], ...} or {kind:'datum_plane', datum:'front'|'top'|'right'})." % swhere)
                    elif anchor.get("kind") == "datum_plane":
                        if anchor.get("datum") not in DATUMS:
                            errors.append("%s: datum_plane anchor requires 'datum' in %s (got %r)."
                                          % (swhere, sorted(DATUMS), anchor.get("datum")))
                    elif anchor.get("kind") == "origin":
                        pass  # component or @assembly origin (zero-RPC OriginProfileFeature)
                    elif anchor.get("kind") == "set":
                        if cid == "@assembly":
                            errors.append("%s: anchor.kind='set' requires a component occurrence, not '@assembly'." % swhere)
                    elif (isinstance(anchor.get("face_index"), int) and not isinstance(anchor.get("face_index"), bool) and anchor["face_index"] >= 0) \
                            or (isinstance(anchor.get("edge_index"), int) and not isinstance(anchor.get("edge_index"), bool) and anchor["edge_index"] >= 0):
                        # v0.9.0: Explicit face_index / edge_index direct escape hatch (zero analyze_assembly RPCs).
                        if cid == "@assembly":
                            errors.append("%s: component '@assembly' does not support raw face_index/edge_index; use datum_plane, origin, or plane/circle/line/cylinder with near." % swhere)
                        elif anchor.get("face_index") is not None and anchor.get("edge_index") is not None:
                            errors.append("%s: anchor cannot specify both 'face_index' and 'edge_index'." % swhere)
                    elif not _is_point3(anchor.get("near")):
                        errors.append("%s: anchor must be {kind, near:[x,y,z] (COMPONENT-LOCAL "
                                      "coords, meters), dir?, radius?, hint?}." % swhere)
                    else:
                        if anchor.get("kind") not in ANCHOR_KINDS:
                            errors.append("%s: anchor.kind must be one of %s (the reader's entity "
                                          "kind, verbatim — got %r)."
                                          % (swhere, sorted(ANCHOR_KINDS), anchor.get("kind")))
                        elif cid == "@assembly" and anchor.get("kind") not in ("plane", "circle", "cylinder", "line"):
                            errors.append("%s: component '@assembly' supports anchor.kind in ('datum_plane', 'origin', 'plane', 'circle', 'cylinder', 'line') (got %r)."
                                          % (swhere, anchor.get("kind")))
                        # dir = the stored plane NORMAL / cylinder AXIS (C7 ground truth) —
                        # disambiguates distinct surfaces through the same point (the 4-1
                        # interior-anchor lesson, hit live on 1-1's shaft flat).
                        if anchor.get("dir") is not None and not _is_point3(anchor.get("dir")):
                            errors.append("%s: anchor.dir must be a 3D unit vector when present." % swhere)
                        if anchor.get("radius") is not None and not _is_pos_number(anchor.get("radius")):
                            errors.append("%s: anchor.radius must be a positive number when present." % swhere)

        elif ntype == "belt_chain":
            # v0.13.1: Native SolidWorks Belt/Chain assembly feature (IBeltChainFeatureData).
            pulleys = node.get("pulleys")
            if not isinstance(pulleys, list) or len(pulleys) < 2:
                errors.append("%s: 'pulleys' must be an array of >= 2 pulley entries "
                              "[{component: <node_id>, anchor: {kind, near|face_index|edge_index}, flip?}]." % label)
            else:
                for j, pul in enumerate(pulleys):
                    pwhere = "%s.pulleys[%d]" % (label, j)
                    if not isinstance(pul, dict):
                        errors.append("%s must be an object." % pwhere)
                        continue
                    cid = pul.get("component")
                    if not isinstance(cid, str) or not cid or cid == "@assembly":
                        errors.append("%s: 'component' must reference an earlier component node id (or '<node_id>/<child_name>')." % pwhere)
                    elif "/" in cid:
                        root_cid, child_rel = cid.split("/", 1)
                        if not root_cid or not child_rel or seen.get(root_cid) != "component":
                            errors.append("%s: nested component path '%s' must use '<earlier_component_node_id>/<child_runtime_name>'." % (pwhere, cid))
                    elif seen.get(cid) != "component":
                        errors.append("%s: component '%s' must reference an earlier component node." % (pwhere, cid))
                    anchor = pul.get("anchor")
                    if not isinstance(anchor, dict):
                        errors.append("%s: 'anchor' must be an object ({kind:'cylinder'|'circle', near:[x,y,z]} or {face_index|edge_index})." % pwhere)
                    else:
                        has_fi = isinstance(anchor.get("face_index"), int) and not isinstance(anchor.get("face_index"), bool) and anchor["face_index"] >= 0
                        has_ei = isinstance(anchor.get("edge_index"), int) and not isinstance(anchor.get("edge_index"), bool) and anchor["edge_index"] >= 0
                        if has_fi and has_ei:
                            errors.append("%s: anchor cannot specify both 'face_index' and 'edge_index'." % pwhere)
                        elif not (has_fi or has_ei):
                            if not _is_point3(anchor.get("near")):
                                errors.append("%s: anchor must provide 'near' [x,y,z] (or 'face_index'/'edge_index')." % pwhere)
                            if anchor.get("kind") not in ANCHOR_KINDS:
                                errors.append("%s: anchor.kind must be one of %s (got %r)." % (pwhere, sorted(ANCHOR_KINDS), anchor.get("kind")))
                    if pul.get("flip") is not None and not isinstance(pul.get("flip"), bool):
                        errors.append("%s: 'flip' must be a boolean." % pwhere)
            for bk in ("use_belt_thickness", "driving_length", "engage_belt", "create_belt_part", "preserve_pose"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))
            for nk in ("belt_thickness", "belt_length"):
                if node.get(nk) is not None and not _is_pos_number(node.get(nk)):
                    errors.append("%s: '%s' must be a positive number (meters)." % (label, nk))

        elif ntype == "loft":
            # Multi-profile boss loft (v0.5.4 + Stage S2 guide curves & tangency controls).
            profiles = node.get("profiles")
            if not isinstance(profiles, list) or len(profiles) < 2:
                errors.append("%s: 'profiles' must be an array of >= 2 sketch node ids "
                              "(the loft profiles, in order)." % label)
            else:
                for pid in profiles:
                    if not isinstance(pid, str) or not pid:
                        errors.append("%s: each profile must be a sketch node id (non-empty string)." % label)
                    elif seen.get(pid) != "sketch":
                        errors.append("%s: profile '%s' must reference an earlier sketch node." % (label, pid))
            if node.get("operation") is not None and node.get("operation") not in ("boss", "cut"):
                errors.append("%s: sweep 'operation' must be 'boss' or 'cut' (got %r)." % (label, node.get("operation")))
            guides = node.get("guide_curves")
            if guides is not None:
                if not isinstance(guides, list) or len(guides) == 0:
                    errors.append("%s: 'guide_curves' must be a non-empty array of earlier sketch/sketch_3d node ids." % label)
                else:
                    for gid in guides:
                        if not isinstance(gid, str) or seen.get(gid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                            errors.append("%s: guide curve '%s' must reference an earlier sketch, sketch_3d, projected_curve, or intersection_curve node." % (label, gid))
            for tk in ("start_tangency", "end_tangency"):
                if node.get(tk) is not None and node.get(tk) not in LOFT_TANGENCY_TYPES:
                    errors.append("%s: '%s' must be one of %s." % (label, tk, sorted(LOFT_TANGENCY_TYPES)))
            for lk in ("start_tangent_length", "end_tangent_length"):
                if node.get(lk) is not None and not _is_pos_number(node.get(lk)):
                    errors.append("%s: '%s' must be a positive number." % (label, lk))
            for bk in ("closed", "maintain_tangency", "reverse_start_tangent", "reverse_end_tangent", "merge_result"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "surface_extrude":
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of the immediately preceding sketch node) is required." % label)
            elif seen.get(sk) not in ("sketch", "sketch_3d"):
                errors.append("%s: 'sketch' must reference an earlier sketch or sketch_3d node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                errors.append("%s: a surface_extrude must immediately follow its sketch node '%s'." % (label, sk))
            if not _is_pos_number(node.get("depth")):
                errors.append("%s: 'depth' must be a positive number (meters)." % label)
            for bk in ("reversed", "mid_plane", "cap_ends"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "surface_revolve":
            sk = node.get("sketch")
            prev = nodes[pos - 1] if pos > 0 else None
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of the immediately preceding sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))
            elif not (isinstance(prev, dict) and prev.get("id") == sk):
                errors.append("%s: a surface_revolve must immediately follow its sketch node '%s'." % (label, sk))
            ang = node.get("angle")
            if ang is not None and (not _is_pos_number(ang) or float(ang) > 2.0 * math.pi + 1e-6):
                errors.append("%s: 'angle' must be in (0, 2*pi] radians (got %r)." % (label, ang))
            ax = node.get("axis")
            if ax is not None:
                if not isinstance(ax, dict) or not all(_is_number(ax.get(k)) for k in ("x1", "y1", "x2", "y2")):
                    errors.append("%s: 'axis' must be {x1, y1, x2, y2} numbers (sketch 2D meters)." % label)
                elif math.hypot(float(ax["x2"]) - float(ax["x1"]), float(ax["y2"]) - float(ax["y1"])) <= 1e-12:
                    errors.append("%s: CROSSCAD_PROFILE_INVALID — surface_revolve 'axis' start and end coincide." % label)
            if node.get("reversed") is not None and not isinstance(node.get("reversed"), bool):
                errors.append("%s: 'reversed' must be a boolean." % label)

        elif ntype == "surface_offset":
            # Stage S5 (v0.15.0): Offset Surface (InsertOffsetSurface)
            dist = node.get("distance")
            if not _is_number(dist) or float(dist) < 0.0:
                errors.append("%s: 'distance' must be a number >= 0 meters (0 = copy surface)." % label)
            surf = node.get("surface")
            fidx = node.get("face_indices")
            fanc = node.get("face_anchors")
            if surf is None and fidx is None and fanc is None:
                errors.append("%s: requires 'surface', 'face_indices', or 'face_anchors'." % label)
            if surf is not None:
                if not isinstance(surf, str) or seen.get(surf) not in SURFACE_PRODUCERS:
                    errors.append("%s: 'surface' (%r) must reference an earlier surface-producing node." % (label, surf))
            if fidx is not None:
                if not isinstance(fidx, list) or not fidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in fidx):
                    errors.append("%s: 'face_indices' must be a non-empty array of non-negative integers." % label)
            if fanc is not None:
                if not isinstance(fanc, list) or not fanc or not all(isinstance(a, dict) and _is_point3(a.get("near")) for a in fanc):
                    errors.append("%s: 'face_anchors' must be a non-empty array of face anchors with near=[x,y,z]." % label)
            if node.get("reversed") is not None and not isinstance(node.get("reversed"), bool):
                errors.append("%s: 'reversed' must be a boolean." % label)
            odir = node.get("offset_direction")
            if odir is not None and not _is_point3(odir):
                errors.append("%s: 'offset_direction' must be a [x, y, z] direction vector." % label)
            if node.get("closed") is not None and not isinstance(node.get("closed"), bool):
                errors.append("%s: 'closed' must be a boolean." % label)

        elif ntype == "surface_extend":
            # Stage S5 (v0.15.0): Extend Surface (InsertExtendSurface)
            if not _is_pos_number(node.get("distance")):
                errors.append("%s: 'distance' must be a positive number (meters)." % label)
            surf = node.get("surface")
            eidx = node.get("edge_indices")
            if surf is None and eidx is None:
                errors.append("%s: requires either 'surface' (earlier surface node id) or 'edge_indices' (non-empty int array)." % label)
            if surf is not None:
                if not isinstance(surf, str) or seen.get(surf) not in SURFACE_PRODUCERS:
                    errors.append("%s: 'surface' (%r) must reference an earlier surface-producing node." % (label, surf))
            if eidx is not None:
                if not isinstance(eidx, list) or not eidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in eidx):
                    errors.append("%s: 'edge_indices' must be a non-empty array of non-negative integers." % label)
            if node.get("extend_linear") is not None and not isinstance(node.get("extend_linear"), bool):
                errors.append("%s: 'extend_linear' must be a boolean." % label)

        elif ntype == "surface_fill":
            # Stage S5 (v0.15.0): Filled Surface (InsertFillSurface2)
            bounds = node.get("boundaries")
            eidx = node.get("edge_indices")
            b_edges = node.get("boundary_edges")
            if bounds is None and eidx is None and b_edges is None:
                errors.append("%s: requires 'boundaries', 'boundary_edges', or 'edge_indices'." % label)
            if bounds is not None:
                if not isinstance(bounds, list) or not bounds:
                    errors.append("%s: 'boundaries' must be a non-empty array of earlier sketch/sketch_3d/curve node ids." % label)
                else:
                    for bid in bounds:
                        if not isinstance(bid, str) or seen.get(bid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                            errors.append("%s: boundary '%s' must reference an earlier sketch, sketch_3d, projected_curve, or intersection_curve node." % (label, bid))
            if b_edges is not None:
                if not isinstance(b_edges, list) or not b_edges:
                    errors.append("%s: 'boundary_edges' must be a non-empty array of edge anchors." % label)
            c_curves = node.get("constraint_curves")
            if c_curves is not None:
                if not isinstance(c_curves, list) or not c_curves:
                    errors.append("%s: 'constraint_curves' must be a non-empty array of earlier sketch/curve node ids." % label)
                else:
                    for cid in c_curves:
                        if not isinstance(cid, str) or seen.get(cid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                            errors.append("%s: constraint_curve '%s' must reference an earlier sketch/curve node." % (label, cid))
            if eidx is not None:
                if not isinstance(eidx, list) or not eidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in eidx):
                    errors.append("%s: 'edge_indices' must be a non-empty array of non-negative integers." % label)
            for bk in ("optimize_surface", "try_to_form_solid", "merge_result"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "surface_sweep":
            sk = node.get("sketch")
            pth = node.get("path")
            p_edges = node.get("path_edges")
            p_eidx = node.get("path_edge_indices")
            circ = node.get("circular_profile") is True
            if circ:
                if not _is_pos_number(node.get("circular_diameter")):
                    errors.append("%s: 'circular_diameter' must be a positive number when circular_profile=true." % label)
            else:
                if not isinstance(sk, str) or seen.get(sk) not in ("sketch", "sketch_3d"):
                    errors.append("%s: 'sketch' must reference an earlier sketch or sketch_3d node." % label)
            has_path = False
            if pth is not None:
                if not isinstance(pth, str) or seen.get(pth) not in ("sketch", "sketch_3d", "helix", "projected_curve", "intersection_curve"):
                    errors.append("%s: 'path' must reference an earlier sketch, sketch_3d, helix, or curve node." % label)
                else:
                    has_path = True
            if p_edges is not None:
                if not isinstance(p_edges, list) or not p_edges or not all(isinstance(e, dict) and _is_point3(e.get("near")) for e in p_edges):
                    errors.append("%s: 'path_edges' must be a non-empty array of edge anchors with near=[x,y,z]." % label)
                else:
                    has_path = True
            if p_eidx is not None:
                if not isinstance(p_eidx, list) or not p_eidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in p_eidx):
                    errors.append("%s: 'path_edge_indices' must be a non-empty array of non-negative integers." % label)
                else:
                    has_path = True
            if not has_path and pth is None and p_edges is None and p_eidx is None:
                errors.append("%s: surface_sweep requires 'path', 'path_edges', or 'path_edge_indices'." % label)
            guides = node.get("guide_curves")
            if guides is not None:
                if not isinstance(guides, list) or not guides:
                    errors.append("%s: 'guide_curves' must be a non-empty array of earlier sketch/curve node ids." % label)
                else:
                    for gid in guides:
                        if not isinstance(gid, str) or seen.get(gid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                            errors.append("%s: guide_curve '%s' must reference an earlier sketch or curve node." % (label, gid))

        elif ntype == "surface_boundary":
            # Stage S5 (v0.15.0) + Wave S5-D (v0.15.3 G1/G2 tangency) + v0.16.0 (surface-edge anchors)
            profiles = node.get("profiles") or []
            p_eidx = node.get("profile_edge_indices") or []
            p_edges = node.get("profile_edges") or []
            if not isinstance(profiles, list):
                errors.append("%s: 'profiles' must be an array of earlier sketch/sketch_3d/curve node ids." % label)
            else:
                for pid in profiles:
                    if not isinstance(pid, str) or seen.get(pid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                        errors.append("%s: profile '%s' must reference an earlier sketch, sketch_3d, projected_curve, or intersection_curve node." % (label, pid))
            if not isinstance(p_eidx, list) or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in p_eidx):
                errors.append("%s: 'profile_edge_indices' must be an array of non-negative integers." % label)
            if not isinstance(p_edges, list) or not all(isinstance(e, dict) and _is_point3(e.get("near")) for e in p_edges):
                errors.append("%s: 'profile_edges' must be an array of edge anchors with near=[x,y,z]." % label)
            d1_total = (len(profiles) if isinstance(profiles, list) else 0) + (len(p_eidx) if isinstance(p_eidx, list) else 0) + (len(p_edges) if isinstance(p_edges, list) else 0)
            d2_raw = node.get("direction2_curves") or []
            d2_eidx_raw = node.get("dir2_edge_indices") or []
            d2_edges_raw = node.get("direction2_edges") or []
            d2_total = (len(d2_raw) if isinstance(d2_raw, list) else 0) + (len(d2_eidx_raw) if isinstance(d2_eidx_raw, list) else 0) + (len(d2_edges_raw) if isinstance(d2_edges_raw, list) else 0)
            if d1_total < 1 or (d1_total < 2 and d2_total < 1):
                errors.append("%s: requires >= 2 Direction-1 curves, or 1 Direction-1 curve + >= 1 Direction-2 curve." % label)
            d2 = node.get("direction2_curves")
            if d2 is not None:
                if not isinstance(d2, list) or not d2:
                    errors.append("%s: 'direction2_curves' must be a non-empty array of earlier sketch/sketch_3d/curve node ids." % label)
                else:
                    for gid in d2:
                        if not isinstance(gid, str) or seen.get(gid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                            errors.append("%s: direction2_curve '%s' must reference an earlier sketch, sketch_3d, projected_curve, or intersection_curve node." % (label, gid))
            d2_eidx = node.get("dir2_edge_indices")
            if d2_eidx is not None and (not isinstance(d2_eidx, list) or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in d2_eidx)):
                errors.append("%s: 'dir2_edge_indices' must be an array of non-negative integers." % label)
            d2_edges = node.get("direction2_edges")
            if d2_edges is not None and (not isinstance(d2_edges, list) or not all(isinstance(e, dict) and _is_point3(e.get("near")) for e in d2_edges)):
                errors.append("%s: 'direction2_edges' must be an array of edge anchors with near=[x,y,z]." % label)
            for tk in ("start_tangency", "end_tangency"):
                if node.get(tk) is not None and node.get(tk) not in LOFT_TANGENCY_TYPES:
                    errors.append("%s: '%s' must be one of %s." % (label, tk, sorted(LOFT_TANGENCY_TYPES)))
            for lk in ("start_tangent_length", "end_tangent_length"):
                if node.get(lk) is not None and not _is_pos_number(node.get(lk)):
                    errors.append("%s: '%s' must be a positive number." % (label, lk))
            for bk in ("wants_solid", "merge_body"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "projected_curve":
            # Wave S5-D (v0.15.3): 3D Projected Curve (Sketch-on-Sketch or Sketch-on-Face)
            sks = node.get("sketches")
            sk = node.get("sketch")
            if sks is not None:
                if not isinstance(sks, list) or len(sks) != 2:
                    errors.append("%s: 'sketches' must be an array of exactly 2 earlier sketch node ids." % label)
                else:
                    for sid in sks:
                        if not isinstance(sid, str) or seen.get(sid) != "sketch":
                            errors.append("%s: sketch '%s' must reference an earlier sketch node." % (label, sid))
            elif sk is not None:
                if not isinstance(sk, str) or seen.get(sk) != "sketch":
                    errors.append("%s: 'sketch' (%r) must reference an earlier sketch node." % (label, sk))
                surf = node.get("surface")
                fidx = node.get("face_indices")
                if surf is None and fidx is None:
                    errors.append("%s: sketch-on-face mode requires 'surface' or 'face_indices'." % label)
                if surf is not None and (not isinstance(surf, str) or seen.get(surf) not in SURFACE_PRODUCERS):
                    errors.append("%s: 'surface' (%r) must reference an earlier surface-producing node." % (label, surf))
                if fidx is not None and (not isinstance(fidx, list) or not fidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in fidx)):
                    errors.append("%s: 'face_indices' must be a non-empty array of non-negative integers." % label)
            else:
                errors.append("%s: requires 'sketches' ([sk1, sk2]) or 'sketch' + ('surface' | 'face_indices')." % label)
            if node.get("reversed") is not None and not isinstance(node.get("reversed"), bool):
                errors.append("%s: 'reversed' must be a boolean." % label)

        elif ntype == "intersection_curve":
            # Wave S5-D (v0.15.3): 3D Intersection Curve (Sketch3DIntersections)
            surfs = node.get("surfaces")
            planes = node.get("planes")
            fidx = node.get("face_indices")
            total_refs = 0
            if surfs is not None:
                if not isinstance(surfs, list) or not surfs:
                    errors.append("%s: 'surfaces' must be a non-empty array of earlier surface/body node ids." % label)
                else:
                    valid_bodies = SURFACE_PRODUCERS | BODY_PRODUCERS | frozenset(("loft", "thicken", "combine"))
                    for sid in surfs:
                        if not isinstance(sid, str) or seen.get(sid) not in valid_bodies:
                            errors.append("%s: surface '%s' must reference an earlier surface/body-producing node." % (label, sid))
                    total_refs += len(surfs)
            if planes is not None:
                if not isinstance(planes, list) or not planes or not all(isinstance(pl, str) and pl.strip() for pl in planes):
                    errors.append("%s: 'planes' must be a non-empty array of plane names (e.g. 'front', 'top', 'right')." % label)
                else:
                    total_refs += len(planes)
            if fidx is not None:
                if not isinstance(fidx, list) or not fidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in fidx):
                    errors.append("%s: 'face_indices' must be a non-empty array of non-negative integers." % label)
                else:
                    total_refs += len(fidx)
            if total_refs < 2:
                errors.append("%s: requires at least 2 intersecting references across 'surfaces', 'planes', and/or 'face_indices'." % label)

        elif ntype == "delete_face":
            # Stage S5 (v0.15.0) + v0.20.0: Delete Face (InsertDeleteFace2) — face_indices OR geometric faces anchors
            fidx = node.get("face_indices")
            fanc = node.get("faces")
            has_fidx = isinstance(fidx, list) and len(fidx) > 0 and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in fidx)
            has_fanc = isinstance(fanc, list) and len(fanc) > 0 and all(isinstance(a, dict) and _is_point3(a.get("near")) for a in fanc)
            if not (has_fidx or has_fanc):
                errors.append("%s: requires non-empty 'face_indices' (int[]) or 'faces' ([{near:[x,y,z]}])." % label)
            opt = node.get("option")
            if opt is not None and opt not in ("delete", "delete_and_patch", "delete_and_fill"):
                errors.append("%s: 'option' must be 'delete', 'delete_and_patch', or 'delete_and_fill' (got %r)." % (label, opt))

        elif ntype == "surface_cut":
            # Wave S5-B (v0.15.1) + SW-02 (v0.29.0 CrossCAD-IR v1.2 side enum): Cut With Surface (InsertCutSurface)
            surf = node.get("surface")
            if not isinstance(surf, str) or seen.get(surf) not in SURFACE_PRODUCERS:
                errors.append("%s: 'surface' (%r) must reference an earlier surface-producing node." % (label, surf))
            side = node.get("side")
            if side is not None and side not in ("positive", "negative"):
                errors.append("%s: INVALID_ENUM — 'side' must be 'positive' or 'negative' (got %r)." % (label, side))
            if is_crosscad_v12:
                if "flip" in node or "flip_side" in node:
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Layer 1 surface_cut forbids 'flip'/'flip_side'; "
                        "use side='positive'|'negative'." % label
                    )
            else:
                if "flip_side" in node:
                    errors.append("%s: 'flip_side' is not supported; use 'flip' (Layer 0) or 'side' (Layer 1)." % label)
                if node.get("flip") is not None and not isinstance(node.get("flip"), bool):
                    errors.append("%s: 'flip' must be a boolean." % label)

        elif ntype == "split_line":
            # Wave S5-B (v0.15.1) + v0.16.1 (P1-5) + v0.20.0 (face anchors): Projection OR Silhouette Split Line
            st = node.get("split_type", "projection")
            if st not in ("projection", "silhouette", "intersection"):
                errors.append("%s: 'split_type' must be 'projection', 'silhouette', or 'intersection' (got %r)." % (label, st))
            if st == "silhouette":
                pl = node.get("plane")
                if not isinstance(pl, str) or not pl.strip():
                    errors.append("%s: silhouette split_line requires 'plane' (e.g. 'front', 'top', 'right', or plane name)." % label)
            elif st == "intersection":
                stools = node.get("split_tools")
                if not isinstance(stools, list) or not stools:
                    errors.append("%s: intersection split_line requires non-empty 'split_tools' array." % label)
                else:
                    for tid in stools:
                        if not isinstance(tid, str) or seen.get(tid) not in SURFACE_PRODUCERS:
                            errors.append("%s: split_tools entry %r must reference an earlier surface node." % (label, tid))
            else:
                sk = node.get("sketch")
                if not isinstance(sk, str) or seen.get(sk) != "sketch":
                    errors.append("%s: 'sketch' (%r) must reference an earlier sketch node." % (label, sk))
            fidx = node.get("face_indices")
            fanc = node.get("faces")
            has_fidx = isinstance(fidx, list) and len(fidx) > 0 and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in fidx)
            has_fanc = isinstance(fanc, list) and len(fanc) > 0 and all(isinstance(a, dict) and _is_point3(a.get("near")) for a in fanc)
            if not (has_fidx or has_fanc):
                errors.append("%s: requires non-empty 'face_indices' (int[]) or 'faces' ([{near:[x,y,z]}])." % label)
            for bk in ("single_direction", "flip_direction"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "move_face":
            # Wave S5-B (v0.15.1) + v0.20.0 (face anchors): Move Face (InsertMoveFace3)
            fidx = node.get("face_indices")
            fanc = node.get("faces")
            has_fidx = isinstance(fidx, list) and len(fidx) > 0 and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in fidx)
            has_fanc = isinstance(fanc, list) and len(fanc) > 0 and all(isinstance(a, dict) and _is_point3(a.get("near")) for a in fanc)
            if not (has_fidx or has_fanc):
                errors.append("%s: requires non-empty 'face_indices' (int[]) or 'faces' ([{near:[x,y,z]}])." % label)
            mt = node.get("move_type", "offset")
            if mt not in ("offset", "translate", "rotate"):
                errors.append("%s: 'move_type' must be 'offset', 'translate', or 'rotate' (got %r)." % (label, mt))
            if mt == "offset" and not _is_pos_number(node.get("distance")):
                errors.append("%s: move_type='offset' requires positive 'distance' (meters)." % label)
            if node.get("reversed") is not None and not isinstance(node.get("reversed"), bool):
                errors.append("%s: 'reversed' must be a boolean." % label)

        elif ntype == "var_fillet":
            # Wave S5-B (v0.15.1) + v0.20.0 (edge anchors) + SW-02 (v0.29.0 CrossCAD-IR v1.2 Option A)
            eidx = node.get("edge_indices")
            eanc = node.get("edges")

            def _validate_vf_control_points(cps):
                if not isinstance(cps, list) or len(cps) < 2:
                    errors.append("%s: 'control_points' must be an array of >= 2 control point objects." % label)
                    return
                for ci, cp in enumerate(cps):
                    if not isinstance(cp, dict):
                        errors.append("%s.control_points[%d]: must be an object." % (label, ci))
                        continue
                    if not _is_pos_number(cp.get("radius")):
                        errors.append("%s.control_points[%d]: 'radius' must be a positive number (meters)." % (label, ci))
                    has_ratio = cp.get("ratio") is not None
                    has_pt = cp.get("point") is not None
                    if has_ratio == has_pt:
                        errors.append("%s.control_points[%d]: specify strictly ONE of 'ratio' ([0,1]) or 'point' ([x,y,z])." % (label, ci))
                    elif has_ratio and (not _is_number(cp.get("ratio")) or not (0.0 <= float(cp["ratio"]) <= 1.0)):
                        errors.append("%s.control_points[%d]: 'ratio' must be a number in [0, 1]." % (label, ci))
                    elif has_pt and not _is_point3(cp.get("point")):
                        errors.append("%s.control_points[%d]: 'point' must be a 3D point [x, y, z] in meters." % (label, ci))

            has_cps = node.get("control_points") is not None
            has_se = (node.get("start_radius") is not None) or (node.get("end_radius") is not None)
            has_radii = node.get("radii") is not None
            if is_crosscad_v12:
                if eidx is not None:
                    errors.append("%s: TOPOLOGY_INDEX_IN_EXCHANGE — Layer 1 var_fillet forbids 'edge_indices'; use 'edges' geometric anchors." % label)
                if not isinstance(eanc, list) or len(eanc) == 0:
                    errors.append("%s: Layer 1 var_fillet requires non-empty 'edges' ([{near:[x,y,z]}])." % label)
                else:
                    for ei, a in enumerate(eanc):
                        if not isinstance(a, dict):
                            errors.append("%s.edges[%d]: must be an object." % (label, ei))
                            continue
                        if "edge_index" in a:
                            errors.append("%s.edges[%d]: TOPOLOGY_INDEX_IN_EXCHANGE — 'edge_index' is forbidden in Layer 1." % (label, ei))
                        elif not _is_point3(a.get("near")):
                            errors.append("%s.edges[%d]: 'near' must be a 3D point [x, y, z] in meters." % (label, ei))
                if has_radii:
                    errors.append(
                        "%s: CROSSCAD_PROFILE_INVALID — Layer 1 var_fillet forbids 'radii'; "
                        "use 'control_points' or 'start_radius'+'end_radius'." % label
                    )
                if has_cps and has_se:
                    errors.append("%s: MIXED_RADIUS_FORMS — 'control_points' and 'start_radius'/'end_radius' are mutually exclusive." % label)
                elif has_cps:
                    _validate_vf_control_points(node.get("control_points"))
                elif has_se:
                    if not _is_pos_number(node.get("start_radius")) or not _is_pos_number(node.get("end_radius")):
                        errors.append("%s: both 'start_radius' and 'end_radius' must be positive numbers (meters)." % label)
                else:
                    errors.append("%s: Layer 1 var_fillet requires either 'control_points' or 'start_radius'+'end_radius'." % label)
            else:
                has_eidx = isinstance(eidx, list) and len(eidx) > 0 and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in eidx)
                has_eanc = isinstance(eanc, list) and len(eanc) > 0 and all(isinstance(a, dict) and _is_point3(a.get("near")) for a in eanc)
                if not (has_eidx or has_eanc):
                    errors.append("%s: requires non-empty 'edge_indices' (int[]) or 'edges' ([{near:[x,y,z]}])." % label)
                forms = sum(1 for x in (has_radii, has_cps, has_se) if x)
                if forms > 1:
                    errors.append("%s: MIXED_RADIUS_FORMS — 'radii', 'control_points', and 'start_radius'/'end_radius' are mutually exclusive." % label)
                elif has_cps:
                    _validate_vf_control_points(node.get("control_points"))
                elif has_se:
                    if not _is_pos_number(node.get("start_radius")) or not _is_pos_number(node.get("end_radius")):
                        errors.append("%s: both 'start_radius' and 'end_radius' must be positive numbers (meters)." % label)
                else:
                    radii = node.get("radii")
                    if not isinstance(radii, list) or len(radii) < 2 or not all(_is_pos_number(r) for r in radii):
                        errors.append("%s: 'radii' must be an array of >= 2 positive numbers (meters)." % label)
            if node.get("propagate_tangent") is not None and not isinstance(node.get("propagate_tangent"), bool):
                errors.append("%s: 'propagate_tangent' must be a boolean." % label)

        elif ntype == "ruled_surface":
            # Wave S5-E (v0.15.5): Ruled Surface (InsertRuledSurfaceFromEdge2)
            if not _is_pos_number(node.get("distance")):
                errors.append("%s: 'distance' must be a positive number (meters)." % label)
            rt = node.get("ruled_type", "normal")
            if rt not in ("tangent", "normal", "tapered", "perpendicular", "sweep"):
                errors.append("%s: 'ruled_type' must be tangent|normal|tapered|perpendicular|sweep (got %r)." % (label, rt))
            surf = node.get("surface")
            eidx = node.get("edge_indices")
            eanc = node.get("edge_anchors")
            if surf is None and eidx is None and eanc is None:
                errors.append("%s: requires 'surface', 'edge_indices', or 'edge_anchors'." % label)
            if surf is not None and (not isinstance(surf, str) or seen.get(surf) not in SURFACE_PRODUCERS):
                errors.append("%s: 'surface' (%r) must reference an earlier surface-producing node." % (label, surf))
            if eidx is not None and (not isinstance(eidx, list) or not eidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in eidx)):
                errors.append("%s: 'edge_indices' must be a non-empty array of non-negative integers." % label)
            if eanc is not None and (not isinstance(eanc, list) or not eanc or not all(isinstance(a, dict) and _is_point3(a.get("near")) for a in eanc)):
                errors.append("%s: 'edge_anchors' must be a non-empty array of edge anchors with near=[x,y,z]." % label)

        elif ntype == "dome":
            # Wave S5-E (v0.15.5): Dome (InsertDome)
            fidx = node.get("face_indices")
            if not isinstance(fidx, list) or not fidx or not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in fidx):
                errors.append("%s: 'face_indices' must be a non-empty array of non-negative integers." % label)
            if not _is_pos_number(node.get("height")):
                errors.append("%s: 'height' must be a positive number (meters)." % label)
            for bk in ("reversed", "elliptical"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "delete_body":
            # Wave S5-E (v0.15.5) + v0.26.6: Delete/Keep Body (InsertDeleteBody2), including mirrored bodies.
            bodies = node.get("bodies")
            valid_bodies = BODY_PRODUCERS | SURFACE_PRODUCERS | frozenset(("loft", "thicken", "combine", "mirror"))
            if not isinstance(bodies, list) or not bodies:
                errors.append("%s: 'bodies' must be a non-empty array of earlier body-producing node ids." % label)
            else:
                for bid in bodies:
                    if not isinstance(bid, str) or seen.get(bid) not in valid_bodies:
                        errors.append("%s: body '%s' must reference an earlier solid/surface body-producing node." % (label, bid))
            if node.get("keep_bodies") is not None and not isinstance(node.get("keep_bodies"), bool):
                errors.append("%s: 'keep_bodies' must be a boolean." % label)

        elif ntype == "split_body":
            tools = node.get("tools")
            if not isinstance(tools, list) or not tools:
                errors.append("%s: 'tools' must be a non-empty array of datum/plane names or earlier surface node ids." % label)
            if node.get("consume_cut_bodies") is not None and not isinstance(node.get("consume_cut_bodies"), bool):
                errors.append("%s: 'consume_cut_bodies' must be a boolean." % label)

        elif ntype == "untrim_surface":
            fidx = node.get("face_indices")
            faces_anc = node.get("faces")
            sbody = node.get("surface")
            has_fidx = isinstance(fidx, list) and len(fidx) > 0
            has_anc = isinstance(faces_anc, list) and len(faces_anc) > 0
            has_surf = isinstance(sbody, str) and bool(sbody.strip())
            if not (has_fidx or has_anc or has_surf):
                errors.append("%s: untrim_surface requires 'surface' (earlier surface node id), 'face_indices', or 'faces' anchors." % label)
            if node.get("distance") is not None and (not _is_number(node.get("distance")) or float(node["distance"]) < 0):
                errors.append("%s: 'distance' must be a number >= 0 (meters)." % label)

        elif ntype == "draft":
            plane = node.get("plane")
            if not isinstance(plane, str) or not plane.strip():
                errors.append("%s: draft requires non-empty 'plane' (neutral plane name or datum)." % label)
            ang = node.get("angle_deg")
            if not _is_pos_number(ang) or float(ang) >= 90.0:
                errors.append("%s: draft requires 0 < 'angle_deg' < 90." % label)
            fidx = node.get("face_indices")
            faces_anc = node.get("faces")
            if not ((isinstance(fidx, list) and len(fidx) > 0) or (isinstance(faces_anc, list) and len(faces_anc) > 0)):
                errors.append("%s: draft requires non-empty 'face_indices' or 'faces' anchors." % label)

        elif ntype == "scale":
            uniform = node.get("uniform", True)
            if not isinstance(uniform, bool):
                errors.append("%s: scale 'uniform' must be a boolean." % label)
            about = node.get("about", "centroid")
            if about not in ("centroid", "origin", "coordinate_system"):
                errors.append("%s: scale 'about' must be 'centroid', 'origin', or 'coordinate_system' (got %r)." % (label, about))
            if uniform is True:
                fac = node.get("factor")
                if not (_is_number(fac) and math.isfinite(float(fac)) and float(fac) > 0.0):
                    errors.append("%s: uniform scale requires finite positive 'factor' (got %r)." % (label, fac))
            elif uniform is False:
                for axk in ("scale_x", "scale_y", "scale_z"):
                    fv = node.get(axk)
                    if not (_is_number(fv) and math.isfinite(float(fv)) and float(fv) > 0.0):
                        errors.append("%s: non-uniform scale requires finite positive '%s' (got %r)." % (label, axk, fv))
            if node.get("bodies") is not None:
                if not (isinstance(node["bodies"], list) and all(isinstance(b, str) and b for b in node["bodies"])):
                    errors.append("%s: scale 'bodies' must be a list of non-empty strings." % label)
            cs = node.get("coordinate_system")
            if about == "coordinate_system":
                if not isinstance(cs, str) or not cs.strip():
                    errors.append("%s: scale with about='coordinate_system' requires non-empty 'coordinate_system'." % label)
            elif cs is not None and (not isinstance(cs, str) or not cs.strip()):
                errors.append("%s: scale 'coordinate_system' must be a non-empty string." % label)

        elif ntype == "surface_loft":
            profiles = node.get("profiles")
            if not isinstance(profiles, list) or len(profiles) < 2:
                errors.append("%s: 'profiles' must be an array of >= 2 sketch node ids." % label)
            else:
                for pid in profiles:
                    if not isinstance(pid, str) or not pid:
                        errors.append("%s: each profile must be a sketch node id (non-empty string)." % label)
                    elif seen.get(pid) != "sketch":
                        errors.append("%s: profile '%s' must reference an earlier sketch node." % (label, pid))
            if node.get("operation") is not None and node.get("operation") not in ("boss", "cut"):
                errors.append("%s: sweep 'operation' must be 'boss' or 'cut' (got %r)." % (label, node.get("operation")))
            guides = node.get("guide_curves")
            if guides is not None:
                if not isinstance(guides, list) or len(guides) == 0:
                    errors.append("%s: 'guide_curves' must be a non-empty array of earlier sketch/sketch_3d node ids." % label)
                else:
                    for gid in guides:
                        if not isinstance(gid, str) or seen.get(gid) not in ("sketch", "sketch_3d", "projected_curve", "intersection_curve"):
                            errors.append("%s: guide curve '%s' must reference an earlier sketch, sketch_3d, projected_curve, or intersection_curve node." % (label, gid))
            for tk in ("start_tangency", "end_tangency"):
                if node.get(tk) is not None and node.get(tk) not in LOFT_TANGENCY_TYPES:
                    errors.append("%s: '%s' must be one of %s." % (label, tk, sorted(LOFT_TANGENCY_TYPES)))
            for bk in ("closed", "maintain_tangency"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "surface_planar":
            sk = node.get("sketch")
            if not isinstance(sk, str) or not sk:
                errors.append("%s: 'sketch' (id of an earlier closed planar sketch node) is required." % label)
            elif seen.get(sk) != "sketch":
                errors.append("%s: 'sketch' must reference an earlier sketch node (got '%s')." % (label, sk))

        elif ntype == "knit_surface":
            surfs = node.get("surfaces")
            if not isinstance(surfs, list) or len(surfs) == 0:
                errors.append("%s: 'surfaces' must be a non-empty array of earlier surface-producing node ids." % label)
            else:
                for sid in surfs:
                    if not isinstance(sid, str) or not sid or seen.get(sid) not in (SURFACE_PRODUCERS | BODY_PRODUCERS):
                        errors.append("%s: surface '%s' must reference an earlier surface-producing node (%s)."
                                      % (label, sid, "/".join(sorted(SURFACE_PRODUCERS))))
            for bk in ("try_to_form_solid", "merge_entities", "gap_control"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))
            if node.get("knit_tolerance") is not None and not _is_pos_number(node.get("knit_tolerance")):
                errors.append("%s: 'knit_tolerance' must be a positive number (meters)." % label)

        elif ntype == "thicken":
            surf = node.get("surface")
            if not isinstance(surf, str) or not surf or seen.get(surf) not in SURFACE_PRODUCERS:
                errors.append("%s: 'surface' must reference an earlier surface-producing node (%s)."
                              % (label, "/".join(sorted(SURFACE_PRODUCERS))))
            if not _is_pos_number(node.get("thickness")):
                errors.append("%s: 'thickness' must be a positive number (meters)." % label)
            side = node.get("side")
            if side is not None and side not in THICKEN_SIDES:
                errors.append("%s: 'side' must be one of %s (got %r)." % (label, sorted(THICKEN_SIDES), side))
            for bk in ("fill_volume", "merge_result"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "mirror_body":
            plane = node.get("plane")
            datum = plane.get("datum") if isinstance(plane, dict) else None
            rpid = plane.get("ref_plane") if isinstance(plane, dict) else None
            pframe = plane.get("frame") if isinstance(plane, dict) else None
            if isinstance(pframe, dict) and all(
                isinstance(pframe.get(k), list) and len(pframe[k]) == 3 for k in ("origin", "xdir", "ydir")
            ):
                pass
            elif rpid is not None:
                if not isinstance(rpid, str) or seen.get(rpid) != "ref_plane":
                    errors.append("%s: plane.ref_plane '%s' must reference an earlier ref_plane node." % (label, rpid))
            elif datum not in DATUMS:
                errors.append("%s: plane.datum must be one of %s (got %r)." % (label, sorted(DATUMS), datum))
            bodies = node.get("bodies")
            valid_body_nodes = BODY_PRODUCERS | SURFACE_PRODUCERS | frozenset(("loft", "thicken", "combine"))
            if not isinstance(bodies, list) or len(bodies) == 0:
                errors.append("%s: 'bodies' must be a non-empty array of earlier body-producing node ids." % label)
            else:
                for bid in bodies:
                    if not isinstance(bid, str) or not bid or seen.get(bid) not in valid_body_nodes:
                        errors.append("%s: body '%s' must reference an earlier solid/surface body-producing node." % (label, bid))
            for bk in ("merge_solids", "knit_surfaces"):
                if node.get(bk) is not None and not isinstance(node.get(bk), bool):
                    errors.append("%s: '%s' must be a boolean." % (label, bk))

        elif ntype == "combine":
            ctype = node.get("combine_type", "add")
            if ctype not in COMBINE_TYPES:
                errors.append("%s: 'combine_type' must be one of %s (got %r)." % (label, sorted(COMBINE_TYPES), ctype))
            valid_body_nodes = BODY_PRODUCERS | SURFACE_PRODUCERS | frozenset(("loft", "thicken", "combine"))
            main_b = node.get("main_body")
            if not isinstance(main_b, str) or not main_b or seen.get(main_b) not in valid_body_nodes:
                errors.append("%s: 'main_body' must reference an earlier body-producing node." % label)
            tools = node.get("tool_bodies")
            if not isinstance(tools, list) or len(tools) == 0:
                errors.append("%s: 'tool_bodies' must be a non-empty array of earlier body-producing node ids." % label)
            else:
                for tid in tools:
                    if not isinstance(tid, str) or not tid or seen.get(tid) not in valid_body_nodes:
                        errors.append("%s: tool body '%s' must reference an earlier body-producing node." % (label, tid))
                    elif tid == main_b:
                        errors.append("%s: tool_bodies cannot include main_body '%s'." % (label, main_b))

        elif ntype == "trim_surface":
            mutual = node.get("mutual", False)
            if not isinstance(mutual, bool):
                errors.append("%s: 'mutual' must be a boolean." % label)
            kor = node.get("keep_or_remove", "keep")
            if kor not in TRIM_MODES:
                errors.append("%s: 'keep_or_remove' must be one of %s (got %r)." % (label, sorted(TRIM_MODES), kor))
            if mutual:
                sbs = node.get("surface_bodies")
                if not isinstance(sbs, list) or len(sbs) < 2:
                    errors.append("%s: mutual trim requires 'surface_bodies' (array of >= 2 earlier surface nodes)." % label)
                else:
                    for sid in sbs:
                        if not isinstance(sid, str) or seen.get(sid) not in SURFACE_PRODUCERS:
                            errors.append("%s: surface '%s' must reference an earlier surface-producing node." % (label, sid))
            else:
                tt = node.get("trim_tool")
                tp = node.get("trim_plane")
                valid_tools = SURFACE_PRODUCERS | BODY_PRODUCERS | frozenset(("sketch", "sketch_3d"))
                has_tp = isinstance(tp, dict) and all(_is_point3(tp.get(k)) for k in ("origin", "xdir", "ydir"))
                if not has_tp and (not isinstance(tt, str) or not tt or (tt not in DATUMS and seen.get(tt) not in valid_tools)):
                    errors.append("%s: 'trim_tool' must be a datum (%s) or an earlier surface/sketch node id (or supply 'trim_plane')."
                                  % (label, "/".join(sorted(DATUMS))))
            pts = node.get("pick_points")
            if not isinstance(pts, list) or len(pts) == 0 or not all(_is_point3(pt) for pt in pts):
                errors.append("%s: 'pick_points' must be a non-empty array of [x,y,z] coordinates (meters)." % label)
            if node.get("sew_surface") is not None and not isinstance(node.get("sew_surface"), bool):
                errors.append("%s: 'sew_surface' must be a boolean." % label)

        elif ntype == "move_copy_body":
            valid_body_nodes = BODY_PRODUCERS | SURFACE_PRODUCERS | frozenset(("loft", "thicken", "combine"))
            bodies = node.get("bodies")
            if not isinstance(bodies, list) or len(bodies) == 0:
                errors.append("%s: 'bodies' must be a non-empty array of earlier body-producing node ids." % label)
            else:
                for bid in bodies:
                    if not isinstance(bid, str) or not bid or seen.get(bid) not in valid_body_nodes:
                        errors.append("%s: body '%s' must reference an earlier solid/surface body-producing node." % (label, bid))
            for vk in ("translate", "rot_origin", "rotate"):
                if node.get(vk) is not None and not _is_point3(node.get(vk)):
                    errors.append("%s: '%s' must be [x, y, z]." % (label, vk))
            if node.get("copy") is not None and not isinstance(node.get("copy"), bool):
                errors.append("%s: 'copy' must be a boolean." % label)
            nc = node.get("num_copies")
            if nc is not None and (not isinstance(nc, int) or isinstance(nc, bool) or nc < 1):
                errors.append("%s: 'num_copies' must be an integer >= 1." % label)

        if nid:
            seen[nid] = ntype

    return errors


def _check_thin(node, label, errors):
    """Shared extrude/revolve thin-wall contract; no geometric inference here."""
    thin = node.get("thin", False)
    if not isinstance(thin, bool):
        errors.append("%s: 'thin' must be a boolean." % label)
        return
    thin_fields = ("thin_type", "thin_thickness", "thin_thickness2")
    if not thin:
        if any(node.get(k) is not None for k in thin_fields):
            errors.append("%s: thin_type/thin_thickness/thin_thickness2 require thin=true." % label)
        return
    thin_type = node.get("thin_type", "one_direction")
    if thin_type not in THIN_TYPES:
        errors.append("%s: 'thin_type' must be one of %s (got %r)."
                      % (label, sorted(THIN_TYPES), thin_type))
    if not _is_pos_number(node.get("thin_thickness")):
        errors.append("%s: 'thin_thickness' must be a positive number (meters) when thin=true." % label)
    if thin_type == "two_direction":
        if not _is_pos_number(node.get("thin_thickness2")):
            errors.append("%s: 'thin_thickness2' must be a positive number for two_direction." % label)
    elif node.get("thin_thickness2") is not None:
        errors.append("%s: 'thin_thickness2' is only valid for thin_type='two_direction'." % label)


def _check_extrude_end(node, op, label, errors):
    """End-condition rules. Back-compat: no 'end' field behaves exactly like v0-exp
    (boss => blind depth; cut => through:true / depth:'through_all' / blind depth)."""
    end = node.get("end")
    if end is not None and end not in EXTRUDE_ENDS:
        errors.append("%s: 'end' %r unsupported (only %s)." % (label, end, sorted(EXTRUDE_ENDS)))
        return
    if end == "up_to_body":
        body_index = node.get("body_index")
        if not isinstance(body_index, int) or isinstance(body_index, bool) or body_index < 0:
            errors.append("%s: end 'up_to_body' requires integer body_index >= 0 "
                          "(from analyze_model(bodies))." % label)
        if op != "boss":
            errors.append("%s: end 'up_to_body' currently supports operation='boss' only; "
                          "up-to-body cut is an explicit capability gap." % label)
        return
    if end in ("up_to_surface", "offset_from_surface"):
        up_to = node.get("up_to") or {}
        face = up_to.get("face") if isinstance(up_to, dict) else None
        if not _is_face_anchor(face):
            errors.append("%s: end '%s' requires up_to.face with exactly one selector: "
                          "near=[x,y,z] (meters) or integer face_index >= 0." % (label, end))
        if end == "offset_from_surface" and not _is_pos_number(node.get("offset_distance")):
            errors.append("%s: end 'offset_from_surface' requires positive 'offset_distance' (meters)." % label)
        return
    if end in ("through_all", "up_to_next", "through_all_both"):
        return
    if end == "mid_plane":
        if not _is_pos_number(node.get("depth")):
            errors.append("%s: end 'mid_plane' requires 'depth' = the TOTAL symmetric width "
                          "(positive meters)." % label)
        return
    # end == 'blind' or omitted -> the v0-exp rules
    if end == "blind" or end is None:
        is_through = (node.get("through") is True or node.get("depth") in THROUGH_DEPTHS)
        if end == "blind" and is_through:
            errors.append("%s: end 'blind' contradicts through/through_all depth." % label)
            return
        if op == "boss" and not is_through and not _is_pos_number(node.get("depth")):
            errors.append("%s: 'depth' (positive meters) is required for a blind boss extrude." % label)
        if op == "cut" and not (is_through or _is_pos_number(node.get("depth"))):
            errors.append("%s: a cut needs 'through': true, depth 'through_all', or a positive blind depth." % label)


def _check_datum(node, label, errors):
    ref = node.get("ref")
    if ref is None:
        return  # default datum 'top', offset 0
    if not isinstance(ref, dict):
        errors.append("%s: 'ref' must be an object." % label)
        return
    # v0.5.5: a sketch may sit on a NON-axis-aligned support (a bent flange's face) via a face
    # anchor instead of datum+offset — {face: {near:[x,y,z], hint?}} or {face:{face_index:N}}.
    # Exactly one selector; mutually exclusive with datum.
    # v0.13.0: Arbitrary fixed tilted/oblique reference plane:
    # ref = {plane: {origin:[x,y,z], xdir:[x,y,z], ydir:[x,y,z]}} -> CreatePlaneFixed2.
    fixed_plane = ref.get("plane")
    if fixed_plane is not None:
        if (not isinstance(fixed_plane, dict)
                or not all(_is_point3(fixed_plane.get(k)) for k in ("origin", "xdir", "ydir"))):
            errors.append("%s: ref.plane must be {origin:[x,y,z], xdir:[x,y,z], ydir:[x,y,z]}." % label)
        if ref.get("face") is not None or ref.get("datum") is not None or ref.get("offset") is not None:
            errors.append("%s: ref.plane is mutually exclusive with ref.face and ref.datum/offset." % label)
        return
    face = ref.get("face")
    if face is not None:
        if not _is_face_anchor(face):
            errors.append("%s: ref.face requires exactly one selector: {near:[x,y,z], hint?} "
                          "or {face_index:N} (N >= 0, from the original analyze read)." % label)
        if ref.get("datum") is not None or ref.get("offset") is not None:
            errors.append("%s: ref.face and ref.datum/offset are mutually exclusive." % label)
        return
    if ref.get("attach") is not None and ref.get("plane") is None and ref.get("face") is None and ref.get("datum") is None and ref.get("offset") is None:
        return  # RFC-003 P0-A5-2: validated in validate()
    datum = ref.get("datum", "top")
    if datum not in DATUMS:
        errors.append("%s: ref.datum '%s' must be one of %s." % (label, datum, sorted(DATUMS)))
    offset = ref.get("offset")
    if offset is not None and not _is_number(offset):
        errors.append("%s: ref.offset must be a signed number (meters)." % label)


def _check_profile_prim(prim, label, errors):
    if not isinstance(prim, dict):
        errors.append("%s must be an object." % label)
        return
    kind = prim.get("kind")
    if kind not in PROFILE_KINDS:
        errors.append("%s.kind '%s' unsupported in v0.5 (only %s)." % (label, kind, sorted(PROFILE_KINDS)))
        return
    for flag in sorted(PROFILE_FLAGS):
        if prim.get(flag) is not None and not isinstance(prim.get(flag), bool):
            errors.append("%s: '%s' must be a boolean." % (label, flag))
    if kind == "rectangle":
        for k in ("width", "height"):
            if not _is_pos_number(prim.get(k)):
                errors.append("%s: rectangle '%s' must be a positive number." % (label, k))
        for k in ("cx", "cy"):
            if prim.get(k) is not None and not _is_number(prim.get(k)):
                errors.append("%s: rectangle '%s' must be a number." % (label, k))
    elif kind == "circle":
        if not _is_pos_number(prim.get("diameter")):
            errors.append("%s: circle 'diameter' must be a positive number." % label)
        for k in ("cx", "cy"):
            if prim.get(k) is not None and not _is_number(prim.get(k)):
                errors.append("%s: circle '%s' must be a number." % (label, k))
    elif kind == "line":
        for k in ("x1", "y1", "x2", "y2"):
            if not _is_number(prim.get(k)):
                errors.append("%s: line '%s' must be a number (exact 2D sketch coords, meters)." % (label, k))
    elif kind == "arc":
        for k in ("cx", "cy", "x1", "y1", "x2", "y2"):
            if not _is_number(prim.get(k)):
                errors.append("%s: arc '%s' must be a number (exact 2D sketch coords, meters)." % (label, k))
        if prim.get("dir") not in (1, -1):
            errors.append("%s: arc 'dir' must be 1 (CCW) or -1 (CW) — centre+start+end alone "
                          "describe two arcs." % label)
        for fk in ("driving_radius", "lock_center", "lock_angles"):
            if prim.get(fk) is not None and not isinstance(prim.get(fk), bool):
                errors.append("%s: arc '%s' must be a boolean." % (label, fk))
        if prim.get("radius") is not None:
            if not _is_pos_number(prim.get("radius")):
                errors.append("%s: arc 'radius' must be a positive number (meters)." % label)
            elif all(_is_number(prim.get(k)) for k in ("cx", "cy", "x1", "y1")):
                calc_r = math.hypot(float(prim["x1"]) - float(prim["cx"]), float(prim["y1"]) - float(prim["cy"]))
                if abs(calc_r - float(prim["radius"])) > 1e-6:
                    errors.append("%s: arc 'radius' %.9g disagrees with hypot(x1-cx,y1-cy)=%.9g (>1e-6 m)."
                                  % (label, float(prim["radius"]), calc_r))
    elif kind == "arc_3point":
        for k in ("x1", "y1", "xm", "ym", "x2", "y2"):
            if not _is_number(prim.get(k)):
                errors.append("%s: arc_3point '%s' must be a number (exact 2D sketch coords, meters)." % (label, k))
        for fk in ("driving_radius", "lock_center", "lock_angles"):
            if prim.get(fk) is not None and not isinstance(prim.get(fk), bool):
                errors.append("%s: arc_3point '%s' must be a boolean." % (label, fk))
    elif kind == "ellipse":
        # Centre + a point on the MAJOR axis + a point on the MINOR axis — exactly the reader's
        # shape and add_sketch_entity(ellipse)'s inputs (round-trips verbatim).
        for k in ("cx", "cy", "x1", "y1", "x2", "y2"):
            if not _is_number(prim.get(k)):
                errors.append("%s: ellipse '%s' must be a number (centre / major-axis point / "
                              "minor-axis point, exact 2D sketch coords)." % (label, k))
    elif kind == "spline":
        # v0.13.0: Either through-point 'points' [x1,y1,...] OR exact B-Spline 'control_points' (+ order/knots/periodic).
        cps = prim.get("control_points")
        pts = prim.get("points")
        if cps is not None:
            if pts is not None:
                errors.append("%s: spline 'points' and 'control_points' are mutually exclusive." % label)
            dim = prim.get("dimension", 2)
            if dim not in (2, 3):
                errors.append("%s: spline 'dimension' must be 2 or 3." % label)
            elif (not isinstance(cps, list) or len(cps) < 2 * dim or len(cps) % dim != 0
                  or not all(_is_number(v) for v in cps)):
                errors.append("%s: spline 'control_points' must be a flat number list of >= 2 points (multiple of dimension %d)." % (label, dim))
            order = prim.get("order")
            if order is not None and (not isinstance(order, int) or isinstance(order, bool) or order < 2):
                errors.append("%s: spline 'order' must be an integer >= 2." % label)
            knots = prim.get("knots")
            if knots is not None and (not isinstance(knots, list) or not all(_is_number(v) for v in knots)):
                errors.append("%s: spline 'knots' must be a list of numbers." % label)
            weights = prim.get("weights")
            if weights is not None:
                expected_n = (len(cps) // dim) if (isinstance(cps, list) and dim in (2, 3) and len(cps) % dim == 0) else -1
                if not isinstance(weights, list) or len(weights) != expected_n or not all(_is_pos_number(v) for v in weights):
                    errors.append("%s: spline 'weights' must be a list of %d positive numbers matching control point count." % (label, expected_n))
            if prim.get("periodic") is not None and not isinstance(prim.get("periodic"), bool):
                errors.append("%s: spline 'periodic' must be a boolean." % label)
        else:
            if (not isinstance(pts, list) or len(pts) < 4 or len(pts) % 2 != 0
                    or not all(_is_number(v) for v in pts)):
                errors.append("%s: spline 'points' must be a FLAT number list [x1, y1, x2, y2, ...] "
                              "with >= 2 points (even count)." % label)
        if prim.get("closed") is not None and not isinstance(prim.get("closed"), bool):
            errors.append("%s: spline 'closed' must be a boolean." % label)
    elif kind == "slot":
        for k in ("x1", "y1", "x2", "y2"):
            if not _is_number(prim.get(k)):
                errors.append("%s: slot '%s' must be a number (meters)." % (label, k))
        if not _is_pos_number(prim.get("width")):
            errors.append("%s: slot 'width' must be a positive number (meters)." % label)
    elif kind == "slot_arc":
        for k in ("x1", "y1", "xm", "ym", "x2", "y2"):
            if not _is_number(prim.get(k)):
                errors.append("%s: slot_arc '%s' must be a number (meters)." % (label, k))
        if not _is_pos_number(prim.get("width")):
            errors.append("%s: slot_arc 'width' must be a positive number (meters)." % label)
    elif kind == "point":
        for k in ("x", "y"):
            if not _is_number(prim.get(k)):
                errors.append("%s: point '%s' must be a number (exact 2D sketch coords, meters)." % (label, k))


# ---------------------------------------------------------------------------
# v0.28.0 (N12): Pure-Python static 2D sketch contour geometry pre-check
# ---------------------------------------------------------------------------
def _seg_pt_dist(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-18:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _line_pt_perp_dist(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    llen = math.hypot(dx, dy)
    if llen < 1e-12:
        return math.hypot(px - x1, py - y1)
    return abs(dx * (py - y1) - dy * (px - x1)) / llen


def _check_profile_list_geometry(node_id, profile, warnings):
    if not isinstance(profile, list):
        return
    segs = []  # (prim_idx, x1, y1, x2, y2)
    circles = []  # (prim_idx, cx, cy, r)
    for pi, prim in enumerate(profile):
        if not isinstance(prim, dict) or prim.get("construction") is True:
            continue
        kind = prim.get("kind")
        if kind == "line":
            try:
                x1, y1, x2, y2 = float(prim["x1"]), float(prim["y1"]), float(prim["x2"]), float(prim["y2"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.hypot(x2 - x1, y2 - y1) < 1e-7:
                warnings.append({
                    "code": "DEGENERATE_PRIMITIVE",
                    "node_id": node_id,
                    "prim_indices": [pi],
                    "message": "line segment length < 1e-7 m",
                })
            else:
                segs.append((pi, x1, y1, x2, y2))
        elif kind == "rectangle":
            try:
                if "width" in prim and "height" in prim:
                    cx = float(prim.get("cx", 0.0))
                    cy = float(prim.get("cy", 0.0))
                    hw = float(prim["width"]) / 2.0
                    hh = float(prim["height"]) / 2.0
                    x1, y1, x2, y2 = cx - hw, cy - hh, cx + hw, cy + hh
                else:
                    x1, y1, x2, y2 = float(prim["x1"]), float(prim["y1"]), float(prim["x2"]), float(prim["y2"])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(x2 - x1) < 1e-7 or abs(y2 - y1) < 1e-7:
                warnings.append({
                    "code": "DEGENERATE_PRIMITIVE",
                    "node_id": node_id,
                    "prim_indices": [pi],
                    "message": "rectangle width or height <= 0",
                })
            else:
                segs.append((pi, x1, y1, x2, y1))
                segs.append((pi, x2, y1, x2, y2))
                segs.append((pi, x2, y2, x1, y2))
                segs.append((pi, x1, y2, x1, y1))
        elif kind == "circle":
            try:
                cx, cy = float(prim["cx"]), float(prim["cy"])
                r = float(prim["radius"]) if "radius" in prim else float(prim["diameter"]) / 2.0
            except (KeyError, TypeError, ValueError):
                continue
            if r <= 0:
                warnings.append({
                    "code": "DEGENERATE_PRIMITIVE",
                    "node_id": node_id,
                    "prim_indices": [pi],
                    "message": "circle radius <= 0",
                })
            else:
                circles.append((pi, cx, cy, r))

    col_tol = 1e-6
    n_seg = len(segs)
    for i in range(n_seg):
        pi, ax1, ay1, ax2, ay2 = segs[i]
        adx, ady = ax2 - ax1, ay2 - ay1
        alen = math.hypot(adx, ady)
        if alen < 1e-9:
            continue
        ux, uy = adx / alen, ady / alen
        for j in range(i + 1, n_seg):
            pj, bx1, by1, bx2, by2 = segs[j]
            if pi == pj and any(isinstance(profile[pi], dict) and profile[pi].get("kind") == "rectangle" for _ in (0,)):
                continue
            bdx, bdy = bx2 - bx1, by2 - by1
            blen = math.hypot(bdx, bdy)
            if blen < 1e-9:
                continue
            # Check collinear overlap first
            cross_dir = abs(ux * (bdy / blen) - uy * (bdx / blen))
            if cross_dir < 1e-5:
                d1 = _line_pt_perp_dist(bx1, by1, ax1, ay1, ax2, ay2)
                d2 = _line_pt_perp_dist(bx2, by2, ax1, ay1, ax2, ay2)
                if d1 < col_tol and d2 < col_tol:
                    t1 = (bx1 - ax1) * ux + (by1 - ay1) * uy
                    t2 = (bx2 - ax1) * ux + (by2 - ay1) * uy
                    lo = max(0.0, min(t1, t2))
                    hi = min(alen, max(t1, t2))
                    if hi - lo > col_tol:
                        warnings.append({
                            "code": "OVERLAPPING_COLLINEAR_SEGMENTS",
                            "node_id": node_id,
                            "prim_indices": [pi, pj],
                            "message": "collinear segments overlap by %.6fm" % (hi - lo),
                        })
                continue
            # Proper interior crossing check (skip shared endpoints)
            denom = adx * bdy - ady * bdx
            if abs(denom) < 1e-18:
                continue
            t = ((bx1 - ax1) * bdy - (by1 - ay1) * bdx) / denom
            u = ((bx1 - ax1) * ady - (by1 - ay1) * adx) / denom
            eps_t = 1e-6 / max(alen, 1e-6)
            eps_u = 1e-6 / max(blen, 1e-6)
            if eps_t < t < 1.0 - eps_t and eps_u < u < 1.0 - eps_u:
                warnings.append({
                    "code": "SELF_INTERSECTING_CONTOUR",
                    "node_id": node_id,
                    "prim_indices": [pi, pj],
                    "message": "non-adjacent segments cross at t=%.4f, u=%.4f" % (t, u),
                })

    n_cir = len(circles)
    for i in range(n_cir):
        pi, cx1, cy1, r1 = circles[i]
        for j in range(i + 1, n_cir):
            pj, cx2, cy2, r2 = circles[j]
            if math.hypot(cx2 - cx1, cy2 - cy1) < 1e-6 and abs(r2 - r1) < 1e-6:
                warnings.append({
                    "code": "DUPLICATE_CIRCLE",
                    "node_id": node_id,
                    "prim_indices": [pi, pj],
                    "message": "duplicate circle at (%.6f, %.6f) r=%.6fm" % (cx1, cy1, r1),
                })


def check_sketch_geometry_warnings(graph):
    """Return a list of pure-Python 2D sketch geometry warnings across a Feature Graph IR.
    Detects overlapping collinear segments, self-intersecting contours, degenerate primitives,
    and duplicate circles without launching SolidWorks."""
    warnings = []
    if not isinstance(graph, dict):
        return warnings
    nodes = graph.get("nodes") or []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id") or "?")
        ntype = node.get("type")
        if ntype == "sketch":
            _check_profile_list_geometry(nid, node.get("profile"), warnings)
        elif ntype == "edge_flange":
            if isinstance(node.get("profile"), list):
                _check_profile_list_geometry(nid, node.get("profile"), warnings)
            if isinstance(node.get("profiles"), list):
                for idx_p, pobj in enumerate(node["profiles"]):
                    if isinstance(pobj, dict) and isinstance(pobj.get("profile"), list):
                        _check_profile_list_geometry("%s.profiles[%d]" % (nid, idx_p), pobj["profile"], warnings)
    return warnings


_CANON_DATUM_BASIS = {
    "front": ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    "top": ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0)),
    "right": ((0.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0)),
}


def _sketch_plane_frame_3d(sk_node):
    """Return (origin, xdir, ydir, normal) unit basis tuples for a 2D sketch node, or None."""
    if not isinstance(sk_node, dict):
        return None
    fr = sk_node.get("frame")
    if not isinstance(fr, dict) and isinstance(sk_node.get("ref"), dict):
        fr = sk_node["ref"].get("frame") or sk_node["ref"].get("plane")
    if isinstance(fr, dict):
        orig = fr.get("origin")
        xd = fr.get("xdir")
        yd = fr.get("ydir")
        if _is_point3(orig) and _is_point3(xd) and _is_point3(yd):
            lx = math.sqrt(sum(float(c) * float(c) for c in xd))
            ly = math.sqrt(sum(float(c) * float(c) for c in yd))
            if lx > 1e-12 and ly > 1e-12:
                xu = (float(xd[0]) / lx, float(xd[1]) / lx, float(xd[2]) / lx)
                yu = (float(yd[0]) / ly, float(yd[1]) / ly, float(yd[2]) / ly)
                nx = xu[1] * yu[2] - xu[2] * yu[1]
                ny = xu[2] * yu[0] - xu[0] * yu[2]
                nz = xu[0] * yu[1] - xu[1] * yu[0]
                ln = math.sqrt(nx * nx + ny * ny + nz * nz)
                if ln > 1e-12:
                    return (
                        (float(orig[0]), float(orig[1]), float(orig[2])),
                        xu,
                        yu,
                        (nx / ln, ny / ln, nz / ln),
                    )
    ref = sk_node.get("ref")
    if isinstance(ref, dict):
        dk = str(ref.get("datum") or "").strip().lower()
        if dk in _CANON_DATUM_BASIS:
            _, xu, yu, nu = _CANON_DATUM_BASIS[dk]
            off = float(ref.get("offset") or 0.0) if _is_number(ref.get("offset")) else 0.0
            return ((nu[0] * off, nu[1] * off, nu[2] * off), xu, yu, nu)
    return None


def _iter_profile_vertices_2d(profile):
    """Yield (prim_index, field_spec, u, v) for editable 2D vertices in a sketch profile."""
    if not isinstance(profile, list):
        return
    for pi, prim in enumerate(profile):
        if not isinstance(prim, dict):
            continue
        kind = prim.get("kind")
        if kind in ("line", "arc"):
            for xk, yk in (("x1", "y1"), ("x2", "y2")):
                if _is_number(prim.get(xk)) and _is_number(prim.get(yk)):
                    yield pi, ("pair", xk, yk), float(prim[xk]), float(prim[yk])
        elif kind == "arc_3point":
            for xk, yk in (("x1", "y1"), ("xm", "ym"), ("x2", "y2")):
                if _is_number(prim.get(xk)) and _is_number(prim.get(yk)):
                    yield pi, ("pair", xk, yk), float(prim[xk]), float(prim[yk])
        elif kind == "spline" and isinstance(prim.get("points"), list):
            for si, pt in enumerate(prim["points"]):
                if isinstance(pt, (list, tuple)) and len(pt) >= 2 and _is_number(pt[0]) and _is_number(pt[1]):
                    yield pi, ("spline_pt", si), float(pt[0]), float(pt[1])
        elif kind == "rectangle":
            if _is_number(prim.get("cx")) and _is_number(prim.get("cy")) and _is_pos_number(prim.get("width")) and _is_pos_number(prim.get("height")):
                cx, cy = float(prim["cx"]), float(prim["cy"])
                hw, hh = float(prim["width"]) * 0.5, float(prim["height"]) * 0.5
                for sx in (-1.0, 1.0):
                    for sy in (-1.0, 1.0):
                        yield pi, ("rect_corner", sx, sy), cx + sx * hw, cy + sy * hh


def analyze_helical_sweep_near_tangent(graph, sweep_node, eps=1.5e-5):
    """Detect profile vertices within (1e-12, eps] m radially of a helix sweep path cylinder.

    InsertCutSwept5 can hang indefinitely on SolidWorks kernels when a sweep-cut profile sits
    40 nm–10 um from the helix radius (near-tangent boolean sliver). Returns a dict summary
    when offending vertices exist, or None otherwise.
    """
    if not isinstance(graph, dict) or not isinstance(sweep_node, dict):
        return None
    if sweep_node.get("type") != "sweep":
        return None
    path_id = sweep_node.get("path")
    prof_id = sweep_node.get("sketch")
    if not isinstance(path_id, str) or not isinstance(prof_id, str):
        return None
    by_id = {
        n.get("id"): n
        for n in (graph.get("nodes") or [])
        if isinstance(n, dict) and n.get("id")
    }
    helix_node = by_id.get(path_id)
    if not isinstance(helix_node, dict) or helix_node.get("type") != "helix":
        return None
    helix_sk = by_id.get(helix_node.get("sketch"))
    prof_sk = by_id.get(prof_id)
    h_frame = _sketch_plane_frame_3d(helix_sk)
    p_frame = _sketch_plane_frame_3d(prof_sk)
    if not h_frame or not p_frame:
        return None
    # Locate the circle primitive in the helix base sketch
    circle = None
    for prim in (helix_sk.get("profile") or []):
        if isinstance(prim, dict) and prim.get("kind") == "circle":
            circle = prim
            break
    if circle is None:
        return None
    diam = circle.get("diameter")
    rad_val = circle.get("radius")
    if _is_pos_number(diam):
        r_h = float(diam) * 0.5
    elif _is_pos_number(rad_val):
        r_h = float(rad_val)
    else:
        return None
    cx = float(circle.get("cx") or 0.0) if _is_number(circle.get("cx")) else 0.0
    cy = float(circle.get("cy") or 0.0) if _is_number(circle.get("cy")) else 0.0
    orig_h, x_h, y_h, n_h = h_frame
    orig_p, x_p, y_p, _n_p = p_frame
    c_3d = (
        orig_h[0] + cx * x_h[0] + cy * y_h[0],
        orig_h[1] + cx * x_h[1] + cy * y_h[1],
        orig_h[2] + cx * x_h[2] + cy * y_h[2],
    )
    eps_f = float(eps)
    offending = []
    for pi, fspec, u, v in _iter_profile_vertices_2d(prof_sk.get("profile")):
        p3 = (
            orig_p[0] + u * x_p[0] + v * y_p[0],
            orig_p[1] + u * x_p[1] + v * y_p[1],
            orig_p[2] + u * x_p[2] + v * y_p[2],
        )
        dx, dy, dz = p3[0] - c_3d[0], p3[1] - c_3d[1], p3[2] - c_3d[2]
        dn = dx * n_h[0] + dy * n_h[1] + dz * n_h[2]
        rx, ry, rz = dx - dn * n_h[0], dy - dn * n_h[1], dz - dn * n_h[2]
        r = math.sqrt(rx * rx + ry * ry + rz * rz)
        gap = abs(r - r_h)
        if 1e-12 < gap <= eps_f and r > 1e-12:
            scale = (r_h - r) / r
            p_snap = (p3[0] + rx * scale, p3[1] + ry * scale, p3[2] + rz * scale)
            sdx, sdy, sdz = p_snap[0] - orig_p[0], p_snap[1] - orig_p[1], p_snap[2] - orig_p[2]
            u_snap = sdx * x_p[0] + sdy * x_p[1] + sdz * x_p[2]
            v_snap = sdx * y_p[0] + sdy * y_p[1] + sdz * y_p[2]
            offending.append({
                "prim_index": pi,
                "field_spec": fspec,
                "u": u,
                "v": v,
                "u_snap": round(u_snap, 9),
                "v_snap": round(v_snap, 9),
                "radius_m": r,
                "gap_m": gap,
            })
    if not offending:
        return None
    gaps = [o["gap_m"] for o in offending]
    return {
        "helix_id": path_id,
        "profile_sketch_id": prof_id,
        "helix_radius_m": r_h,
        "eps_m": eps_f,
        "min_gap_m": min(gaps),
        "max_gap_m": max(gaps),
        "offending": offending,
    }


def snap_helical_sweep_profile(profile_sketch_node, analysis):
    """Return (snapped_sketch_copy, snapped_vertex_count) snapping near-tangent vertices onto R_h."""
    import copy as _copy

    sk_out = _copy.deepcopy(profile_sketch_node)
    prof = sk_out.get("profile")
    if not isinstance(prof, list) or not isinstance(analysis, dict):
        return sk_out, 0
    snapped = 0
    for item in analysis.get("offending") or []:
        pi = item["prim_index"]
        if not (0 <= pi < len(prof)) or not isinstance(prof[pi], dict):
            continue
        fspec = item["field_spec"]
        u_new, v_new = item["u_snap"], item["v_snap"]
        if fspec[0] == "pair":
            _, xk, yk = fspec
            prof[pi][xk] = u_new
            prof[pi][yk] = v_new
            snapped += 1
        elif fspec[0] == "spline_pt":
            _, si = fspec
            pts = prof[pi].get("points")
            if isinstance(pts, list) and 0 <= si < len(pts) and isinstance(pts[si], list) and len(pts[si]) >= 2:
                pts[si][0] = u_new
                pts[si][1] = v_new
                snapped += 1
    return sk_out, snapped
