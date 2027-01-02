"""Lowering — IR node -> ordered calls to the EXISTING low-level execution tools.

Pure functions: given a node (and, where a reference is semantic, the values the resolver
produced from live geometry), return an ordered list of Op(tool, params). The params use the
execution layer's own key names (same as tool-schemas.json / the adapter), since they are POSTed
straight to /api/tool/execute. No new execution tool is introduced — a single IR node becomes
many tool calls, which is the whole point of the IR (one model call -> many ops).

Conventions reused from the low-level tools:
  - lengths in meters; box/rectangle centred on the sketch origin.
  - through-all cut relies on the universal flipped-direction auto-retry (ADR-033), so the
    compiler does not compute 'reverse'.
  - path profiles (line/arc) carry EXACT frozen coordinates; no constraints are added — segments
    sharing identical endpoints already close the contour (add_sketch_entity guidance).

Runtime-value placeholder: an offset-datum sketch first creates a reference plane whose NAME only
exists in that op's RESPONSE (and is localized, e.g. 'Düzlem1' — always use the
returned name, never a guessed one). Such a param carries the FROM_PREV_FEATURE sentinel and the
compiler substitutes it with the previous response's cadState.features[0] before executing.
"""
import json
import math
from collections import namedtuple

Op = namedtuple("Op", ["tool", "params", "note"])

# Sentinel (JSON-safe string, impossible as a real plane name) — see module docstring.
FROM_PREV_FEATURE = "__FROM_PREV_FEATURE__"

# Node-scoped runtime-name sentinel: node_feature('n6') -> "__NODE_FEATURE__:n6". The compiler
# replaces it with the CREATED feature name it recorded when node n6 executed (e.g. the cut the
# circular pattern seeds on — 'Cut-Extrude1' / localized). Same principle as FROM_PREV_FEATURE,
# but reaching back to ANY earlier node instead of the immediately preceding response.
_NODE_FEATURE_PREFIX = "__NODE_FEATURE__:"


def node_feature(node_id):
    return _NODE_FEATURE_PREFIX + node_id


def parse_node_feature(value):
    """Return the node id if value is a node-feature sentinel, else None."""
    if isinstance(value, str) and value.startswith(_NODE_FEATURE_PREFIX):
        return value[len(_NODE_FEATURE_PREFIX):]
    return None


_PLANE = {"top": "Top Plane", "front": "Front Plane", "right": "Right Plane"}


def _datum(node):
    ref = node.get("ref") or {}
    return ref.get("datum", "top")


def _offset(node):
    ref = node.get("ref") or {}
    return float(ref.get("offset") or 0.0)


def _rectangle_op(width, height, note, construction=False, cx=0.0, cy=0.0):
    cx_f = float(cx or 0.0)
    cy_f = float(cy or 0.0)
    w = float(width) / 2.0
    h = float(height) / 2.0
    params = {"entity_type": "rectangle", "x1": cx_f - w, "y1": cy_f - h, "x2": cx_f + w, "y2": cy_f + h}
    if construction:
        params["construction"] = True
    return Op("add_sketch_entity", params, note)


def lower_box(node):
    """box -> create_sketch(plane) + centred rectangle + boss extrude."""
    plane = _PLANE[_datum(node)]
    return [
        Op("create_sketch", {"plane": plane, "on_face": False}, "box: sketch on " + plane),
        _rectangle_op(node["width"], node["depth"], "box: centred rectangle"),
        Op("extrude_feature", {"feature_type": "boss", "depth": float(node["height"])}, "box: boss extrude"),
    ]


def lower_sketch(node, face_index=None, auto_dimension_default=False, fully_define_default=False,
                 disable_batch=False, attach_curve_name=None):
    """sketch -> support op(s) + create_sketch + one entity per profile primitive (leaves the
    sketch active). Support preference for offset != 0 (decided with the user, 2026-07-05):
      1. face_index given (the resolver found an EXISTING face on that plane) -> sketch ON the
         face — matches original authoring, no scaffolding plane;
      2. else create a reference plane; its runtime name flows via FROM_PREV_FEATURE
         (localization-independent — 'Düzlem1'/'Plane1').
    Either way, coordinate correctness does NOT depend on the support: when the node carries the
    ORIGINAL sketch's `frame`, the compiler transforms every 2D coordinate into the frame
    create_sketch MEASURES on the rebuild.
    v0.9.14: Optional parametric authoring ops (constraints, dimensions, auto_dimension, fully_define)."""
    ref = node.get("ref") or {}
    attach = ref.get("attach") if isinstance(ref, dict) else None
    fixed_plane = ref.get("plane") if isinstance(ref, dict) else None
    offset = _offset(node)
    ops = []
    if isinstance(attach, dict) and attach_curve_name:
        # RFC-003 (Profile 1.4.0) P0-A5-2: associative ref point + ref plane attached to upstream curve.
        aat = attach.get("at")
        pct = 0.0 if aat == "start" else (1.0 if aat == "end" else float(aat))
        pt_params = {"type": "point", "curve_name": attach_curve_name, "percentage": pct}
        fr_pt = node.get("frame") or {}
        if isinstance(fr_pt.get("origin"), list) and len(fr_pt["origin"]) >= 3:
            tgt_pt = [float(v) for v in fr_pt["origin"][:3]]
            noff_pt = float(attach.get("normal_offset") or 0.0)
            if (
                abs(noff_pt) > 1e-12
                and isinstance(fr_pt.get("xdir"), list)
                and isinstance(fr_pt.get("ydir"), list)
                and len(fr_pt["xdir"]) >= 3
                and len(fr_pt["ydir"]) >= 3
            ):
                fx_p, fy_p = [float(v) for v in fr_pt["xdir"][:3]], [float(v) for v in fr_pt["ydir"][:3]]
                fn_p = [
                    fx_p[1] * fy_p[2] - fx_p[2] * fy_p[1],
                    fx_p[2] * fy_p[0] - fx_p[0] * fy_p[2],
                    fx_p[0] * fy_p[1] - fx_p[1] * fy_p[0],
                ]
                fn_plen = math.sqrt(fn_p[0] * fn_p[0] + fn_p[1] * fn_p[1] + fn_p[2] * fn_p[2])
                if fn_plen > 1e-12:
                    tgt_pt = [tgt_pt[k] - noff_pt * (fn_p[k] / fn_plen) for k in range(3)]
            pt_params["target_point_json"] = json.dumps(tgt_pt)
        ops.append(Op(
            "add_reference_geometry",
            pt_params,
            "sketch attach: ref point along %s @ %g" % (attach_curve_name, pct),
        ))
        if attach.get("kind") == "curve_normal":
            ops.append(Op(
                "add_reference_geometry",
                {"type": "plane", "mode": "curve_normal",
                 "curve_name": attach_curve_name, "point_name": FROM_PREV_FEATURE},
                "sketch attach: curve_normal plane on %s" % attach_curve_name,
            ))
        else:
            # point_on_curve: parallel to initial frame orientation through ref point (+ optional normal_offset)
            fr = node.get("frame") or {}
            base_plane = "Front Plane"
            p_params = {
                "type": "plane",
                "mode": "parallel_through_point",
                "point_name": FROM_PREV_FEATURE,
            }
            if isinstance(fr.get("xdir"), list) and isinstance(fr.get("ydir"), list) and len(fr["xdir"]) >= 3 and len(fr["ydir"]) >= 3:
                fx, fy = [float(v) for v in fr["xdir"][:3]], [float(v) for v in fr["ydir"][:3]]
                fn = [fx[1] * fy[2] - fx[2] * fy[1], fx[2] * fy[0] - fx[0] * fy[2], fx[0] * fy[1] - fx[1] * fy[0]]
                fn_len = math.sqrt(fn[0] * fn[0] + fn[1] * fn[1] + fn[2] * fn[2])
                if fn_len > 1e-12:
                    fn_u = [fn[0] / fn_len, fn[1] / fn_len, fn[2] / fn_len]
                    p_params["target_normal_json"] = json.dumps(fn_u)
                    if abs(abs(fn_u[0]) - 1.0) < 1e-7 and abs(fn_u[1]) < 1e-7 and abs(fn_u[2]) < 1e-7:
                        base_plane = "Right Plane"
                        p_params["ref_plane_name"] = base_plane
                    elif abs(abs(fn_u[1]) - 1.0) < 1e-7 and abs(fn_u[0]) < 1e-7 and abs(fn_u[2]) < 1e-7:
                        base_plane = "Top Plane"
                        p_params["ref_plane_name"] = base_plane
                    elif abs(abs(fn_u[2]) - 1.0) < 1e-7 and abs(fn_u[0]) < 1e-7 and abs(fn_u[1]) < 1e-7:
                        base_plane = "Front Plane"
                        p_params["ref_plane_name"] = base_plane
                    else:
                        base_plane = "tilted"
                        p_params["orient_xdir_json"] = json.dumps(fx)
                        p_params["orient_ydir_json"] = json.dumps(fy)
                else:
                    p_params["ref_plane_name"] = base_plane
            else:
                p_params["ref_plane_name"] = base_plane
            noff = float(attach.get("normal_offset") or 0.0)
            if abs(noff) > 1e-12:
                p_params["offset"] = noff
            ops.append(Op(
                "add_reference_geometry", p_params,
                "sketch attach: parallel_through_point plane (%s, off=%+g m)" % (base_plane, noff),
            ))
        ops.append(Op("create_sketch", {"plane": FROM_PREV_FEATURE, "on_face": False},
                      "sketch on associative attach plane"))
    elif isinstance(fixed_plane, dict):
        # v0.27.2 (N18): Route axis-aligned fixed planes through standard datum offset planes
        # (CreatePlaneFixed2 can mirror/flip YZ negative offsets in SW2026); keep CreatePlaneFixed2
        # for truly tilted non-axis-aligned planes.
        _fo = [float(v) for v in fixed_plane["origin"][:3]]
        _fx = [float(v) for v in fixed_plane["xdir"][:3]]
        _fy = [float(v) for v in fixed_plane["ydir"][:3]]
        _fn = [
            _fx[1] * _fy[2] - _fx[2] * _fy[1],
            _fx[2] * _fy[0] - _fx[0] * _fy[2],
            _fx[0] * _fy[1] - _fx[1] * _fy[0],
        ]
        _fn_len = (_fn[0] ** 2 + _fn[1] ** 2 + _fn[2] ** 2) ** 0.5
        _aligned_datum = None
        _aligned_off = 0.0
        if _fn_len > 1e-9:
            _nu = [c / _fn_len for c in _fn]
            if abs(abs(_nu[0]) - 1.0) < 1e-7 and abs(_nu[1]) < 1e-7 and abs(_nu[2]) < 1e-7:
                _aligned_datum, _aligned_off = "Right Plane", _fo[0]
            elif abs(abs(_nu[1]) - 1.0) < 1e-7 and abs(_nu[0]) < 1e-7 and abs(_nu[2]) < 1e-7:
                _aligned_datum, _aligned_off = "Top Plane", _fo[1]
            elif abs(abs(_nu[2]) - 1.0) < 1e-7 and abs(_nu[0]) < 1e-7 and abs(_nu[1]) < 1e-7:
                _aligned_datum, _aligned_off = "Front Plane", _fo[2]
        if _aligned_datum is not None:
            if abs(_aligned_off) < 1e-9:
                ops.append(Op("create_sketch", {"plane": _aligned_datum, "on_face": False},
                              "sketch on axis-aligned datum " + _aligned_datum))
            else:
                ops.append(Op("add_reference_geometry",
                              {"type": "plane", "ref_plane_name": _aligned_datum, "offset": _aligned_off},
                              "sketch: axis-aligned offset plane %s %+g m" % (_aligned_datum, _aligned_off)))
                ops.append(Op("create_sketch", {"plane": FROM_PREV_FEATURE, "on_face": False},
                              "sketch on the created offset plane"))
        else:
            ops.append(Op("add_reference_geometry", {
                "type": "plane",
                "origin_json": json.dumps(_fo),
                "xdir_json": json.dumps(_fx),
                "ydir_json": json.dumps(_fy),
            }, "sketch: fixed arbitrary plane via CreatePlaneFixed2"))
            ops.append(Op("create_sketch", {"plane": FROM_PREV_FEATURE, "on_face": False},
                          "sketch on the created fixed plane"))
    elif face_index is not None:
        ops.append(Op("create_sketch", {"on_face": True, "face_index": int(face_index)},
                      "sketch on the existing face #%d at %s %+g m"
                      % (int(face_index), _datum(node), offset)))
    elif offset != 0.0:
        plane = _PLANE[_datum(node)]
        ops.append(Op("add_reference_geometry",
                      {"type": "plane", "ref_plane_name": plane, "offset": offset},
                      "sketch: offset plane %s %+g m" % (plane, offset)))
        ops.append(Op("create_sketch", {"plane": FROM_PREV_FEATURE, "on_face": False},
                      "sketch on the created offset plane"))
    else:
        plane = _PLANE[_datum(node)]
        ops.append(Op("create_sketch", {"plane": plane, "on_face": False}, "sketch on " + plane))
    profile_ops = [_profile_op(prim) for prim in node.get("profile", [])]
    if len(profile_ops) >= 4 and not disable_batch:
        ops.append(Op(
            "add_sketch_entities",
            {"segments": [po.params for po in profile_ops]},
            "batch %d sketch entities" % len(profile_ops),
        ))
    else:
        if disable_batch:
            for po in profile_ops:
                if po.tool == "add_sketch_entity":
                    po.params["merge_endpoints"] = True
        ops.extend(profile_ops)
    # v0.9.14 + Phase 8 Step 8.2: Phase 8 refs-based sketch design intent uses the single-item 1e-6 m
    # rollback sandbox (`apply_sketch_intent`); legacy entity_index items keep their existing ops.
    raw_constraints = [c for c in (node.get("constraints") or []) if isinstance(c, dict) and c.get("type")]
    raw_dims = [d for d in (node.get("dimensions") or []) if isinstance(d, dict)]
    has_phase8_intent = (
        any(isinstance(c.get("refs"), list) and c["refs"] for c in raw_constraints)
        or any(isinstance(d.get("refs"), list) and d["refs"] for d in raw_dims)
    )
    if has_phase8_intent and node.get("sketch_mode") != "profile_only":
        eids = [
            str(prim.get("eid") or ("e%d" % (pidx + 1)))
            for pidx, prim in enumerate(node.get("profile") or [])
            if isinstance(prim, dict)
        ]
        payload = {
            "eids": eids,
            "constraints": [c for c in raw_constraints if isinstance(c.get("refs"), list) and c["refs"]],
            "dimensions": [d for d in raw_dims if isinstance(d.get("refs"), list) and d["refs"]],
            "rollback_tol_m": 1e-6,
        }
        ops.append(Op(
            "add_sketch_constraint",
            {"constraint_type": "apply_sketch_intent", "intent_json": json.dumps(payload, ensure_ascii=False)},
            "apply sketch design intent (%d constraints, %d dims)" % (len(payload["constraints"]), len(payload["dimensions"])),
        ))
    else:
        for con in raw_constraints:
            cparams = {"constraint_type": str(con["type"])}
            if con.get("entity_index") is not None:
                cparams["entity_index1"] = int(con["entity_index"])
            elif con.get("entity_index1") is not None:
                cparams["entity_index1"] = int(con["entity_index1"])
            if con.get("entity_index2") is not None:
                cparams["entity_index2"] = int(con["entity_index2"])
            if con.get("px1") is not None:
                cparams["px1"] = float(con["px1"])
            if con.get("py1") is not None:
                cparams["py1"] = float(con["py1"])
            if con.get("px2") is not None:
                cparams["px2"] = float(con["px2"])
            if con.get("py2") is not None:
                cparams["py2"] = float(con["py2"])
            ops.append(Op("add_sketch_constraint", cparams, "constraint %s" % cparams["constraint_type"]))
        for dim in raw_dims:
            dparams = {}
            if dim.get("entity_index") is not None:
                dparams["entity_index"] = int(dim["entity_index"])
            if dim.get("entity_index2") is not None:
                dparams["entity_index2"] = int(dim["entity_index2"])
            if dim.get("px") is not None:
                dparams["px"] = float(dim["px"])
            if dim.get("py") is not None:
                dparams["py"] = float(dim["py"])
            if dim.get("value") is not None:
                dparams["value"] = float(dim["value"])
            if dim.get("label_offset_x") is not None:
                dparams["label_offset_x"] = float(dim["label_offset_x"])
            if dim.get("label_offset_y") is not None:
                dparams["label_offset_y"] = float(dim["label_offset_y"])
            ops.append(Op("add_dimension", dparams, "dimension"))
    # RFC-003 (Profile 1.4.0) P0-A5-2: anchor attached sketch geometry to its upstream DATUMPOINT.
    if isinstance(attach, dict) and attach_curve_name:
        ops.append(Op(
            "add_sketch_constraint",
            {
                "constraint_type": "anchor_to_ref_point",
                "entity_name1": "<<ATTACH_POINT>>",
                "px1": 0.0,
                "py1": 0.0,
            },
            "sketch attach: anchor profile to ref point on %s" % attach_curve_name,
        ))
    # RFC-003 (Profile 1.4.0) P0-A5-1: explicit single driving radius for arc / arc_3point.
    driving_arcs = []
    for pidx, prim in enumerate(node.get("profile") or []):
        if isinstance(prim, dict) and prim.get("kind") in ("arc", "arc_3point") and prim.get("driving_radius") is True:
            driving_arcs.append((pidx, prim))
    for pidx, prim in driving_arcs:
        lock_center = prim.get("lock_center", True) is not False
        lock_angles = prim.get("lock_angles", True) is not False
        cx, cy = None, None
        x1, y1 = float(prim["x1"]), float(prim["y1"])
        x2, y2 = float(prim["x2"]), float(prim["y2"])
        if prim["kind"] == "arc":
            cx, cy = float(prim["cx"]), float(prim["cy"])
        else:
            xm, ym = float(prim["xm"]), float(prim["ym"])
            d = 2.0 * (x1 * (ym - y2) + xm * (y2 - y1) + x2 * (y1 - ym))
            if abs(d) > 1e-12:
                s1, sm, s2 = x1 * x1 + y1 * y1, xm * xm + ym * ym, x2 * x2 + y2 * y2
                cx = (s1 * (ym - y2) + sm * (y2 - y1) + s2 * (y1 - ym)) / d
                cy = (s1 * (x2 - xm) + sm * (x1 - x2) + s2 * (xm - x1)) / d
        if lock_center or lock_angles:
            ops.append(Op(
                "add_sketch_constraint",
                {
                    "constraint_type": "lock_arc_polar",
                    "entity_index1": pidx,
                    "lock_center": lock_center,
                    "lock_angles": lock_angles,
                },
                "driving_radius: lock arc polar center/angles on profile[%d]" % pidx,
            ))
        r_val = prim.get("radius")
        if r_val is None and cx is not None and cy is not None:
            r_val = math.hypot(x1 - cx, y1 - cy)
        dparams = {"entity_index": pidx, "label_offset_x": 0.008, "label_offset_y": 0.008}
        if r_val is not None:
            dparams["value"] = float(r_val)
        ops.append(Op("add_dimension", dparams, "driving_radius: unique radius dim on profile[%d]" % pidx))

    do_fully_define = (
        not driving_arcs and (
            node.get("fully_define") is True
            or (fully_define_default and node.get("fully_define") is not False)
        )
    )
    do_auto_dim = (
        not driving_arcs and (
            node.get("auto_dimension") is True
            or (auto_dimension_default and node.get("auto_dimension") is not False)
        )
    )
    if do_fully_define:
        ops.append(Op("add_sketch_constraint", {"constraint_type": "fully_define"}, "fully define sketch"))
    elif do_auto_dim:
        ops.append(Op("add_sketch_constraint", {"constraint_type": "auto_dimension"}, "auto-dimension sketch"))
    return ops


def _profile_op(prim):
    kind = prim.get("kind")
    construction = prim.get("construction") is True
    if kind == "rectangle":
        return _rectangle_op(
            prim["width"], prim["height"], "rectangle", construction,
            cx=prim.get("cx"), cy=prim.get("cy"),
        )
    if kind == "circle":
        params = {"entity_type": "circle",
                  "cx": float(prim.get("cx") or 0.0), "cy": float(prim.get("cy") or 0.0),
                  "radius": float(prim["diameter"]) / 2.0}
        if construction:
            params["construction"] = True
        return Op("add_sketch_entity", params, "circle")
    if kind == "line":
        params = {"entity_type": "line",
                  "x1": float(prim["x1"]), "y1": float(prim["y1"]),
                  "x2": float(prim["x2"]), "y2": float(prim["y2"])}
        if construction:
            params["construction"] = True
        return Op("add_sketch_entity", params, "construction line" if construction else "line")
    if kind == "arc":
        # arc_center: exact centre + endpoints + sweep sense — radius-exact and stable for
        # shallow arcs (created with AddToDB, ADR on arc_center); mirrors analyze's 'dir'.
        params = {"entity_type": "arc_center",
                  "cx": float(prim["cx"]), "cy": float(prim["cy"]),
                  "x1": float(prim["x1"]), "y1": float(prim["y1"]),
                  "x2": float(prim["x2"]), "y2": float(prim["y2"]),
                  "direction": int(prim["dir"])}
        if construction:
            params["construction"] = True
        return Op("add_sketch_entity", params, "construction arc" if construction else "arc")
    if kind == "arc_3point":
        params = {"entity_type": "arc_3point",
                  "x1": float(prim["x1"]), "y1": float(prim["y1"]),
                  "xm": float(prim["xm"]), "ym": float(prim["ym"]),
                  "x2": float(prim["x2"]), "y2": float(prim["y2"])}
        if construction:
            params["construction"] = True
        return Op("add_sketch_entity", params, "construction arc_3point" if construction else "arc_3point")
    if kind == "ellipse":
        # Centre + major-axis point + minor-axis point — the reader's exact shape, verbatim.
        params = {"entity_type": "ellipse",
                  "cx": float(prim["cx"]), "cy": float(prim["cy"]),
                  "x1": float(prim["x1"]), "y1": float(prim["y1"]),
                  "x2": float(prim["x2"]), "y2": float(prim["y2"])}
        if construction:
            params["construction"] = True
        return Op("add_sketch_entity", params, "construction ellipse" if construction else "ellipse")
    if kind == "spline":
        # v0.13.0: Support exact B-Spline control_points/order/knots in addition to through-point 'points'.
        if prim.get("control_points") is not None:
            params = {
                "entity_type": "spline",
                "control_points": [float(v) for v in prim["control_points"]],
                "order": int(prim.get("order") or 4),
                "dimension": int(prim.get("dimension") or 2),
            }
            if prim.get("knots") is not None:
                params["knots"] = [float(v) for v in prim["knots"]]
            if prim.get("weights") is not None:
                params["weights"] = [float(v) for v in prim["weights"]]
            if prim.get("periodic") is True:
                params["periodic"] = True
        else:
            params = {"entity_type": "spline",
                      "points": [float(v) for v in prim["points"]]}
            if prim.get("closed") is True:
                params["closed"] = True
        if construction:
            params["construction"] = True
        return Op("add_sketch_entity", params, "construction spline" if construction else "spline")
    if kind == "slot":
        params = {"entity_type": "slot",
                  "x1": float(prim["x1"]), "y1": float(prim["y1"]),
                  "x2": float(prim["x2"]), "y2": float(prim["y2"]),
                  "width": float(prim["width"])}
        if prim.get("slot_length_type"):
            params["slot_length_type"] = prim["slot_length_type"]
        return Op("add_sketch_entity", params, "slot")
    if kind == "slot_arc":
        params = {"entity_type": "slot_arc",
                  "x1": float(prim["x1"]), "y1": float(prim["y1"]),
                  "xm": float(prim["xm"]), "ym": float(prim["ym"]),
                  "x2": float(prim["x2"]), "y2": float(prim["y2"]),
                  "width": float(prim["width"])}
        return Op("add_sketch_entity", params, "slot_arc")
    if kind == "point":
        params = {"entity_type": "point", "x": float(prim["x"]), "y": float(prim["y"])}
        return Op("add_sketch_entity", params, "point")
    raise ValueError("unsupported profile kind %r (ir_schema should have rejected it)" % kind)


def _thin_params(node):
    """Deterministically pass the validated thin-wall contract to the execution tool."""
    if node.get("thin") is not True:
        return {}
    thin_type = node.get("thin_type", "one_direction")
    params = {"thin": True, "thin_type": thin_type,
              "thin_thickness": float(node["thin_thickness"])}
    if thin_type == "two_direction":
        params["thin_thickness2"] = float(node["thin_thickness2"])
    return params


def _normalize_region_anchors(reg_anchors):
    """Return a non-mutating normalized copy of extrude region_anchors.

    Maps CrossCAD-IR / Creo field aliases into SW execution canonical form:
    - point_2d -> interior_point (when interior_point is absent)
    - excluded_regions[*].point_2d / interior_point (or [u, v]) merged into exclude_points
    """
    out = []
    for raw in reg_anchors:
        if not isinstance(raw, dict):
            out.append(raw)
            continue
        aobj = dict(raw)
        if aobj.get("interior_point") is None and isinstance(aobj.get("point_2d"), list) and len(aobj["point_2d"]) == 2:
            aobj["interior_point"] = [float(aobj["point_2d"][0]), float(aobj["point_2d"][1])]
        ex_out = []
        seen_ex = set()
        for src_list in (aobj.get("exclude_points"), aobj.get("excluded_points"), aobj.get("excluded_regions")):
            if not isinstance(src_list, list):
                continue
            for item in src_list:
                pt = None
                if isinstance(item, dict):
                    cand = item.get("point_2d") if item.get("point_2d") is not None else item.get("interior_point")
                    if isinstance(cand, list) and len(cand) == 2:
                        pt = (float(cand[0]), float(cand[1]))
                elif isinstance(item, list) and len(item) == 2:
                    pt = (float(item[0]), float(item[1]))
                if pt is not None and pt not in seen_ex:
                    seen_ex.add(pt)
                    ex_out.append([pt[0], pt[1]])
        if ex_out:
            aobj["exclude_points"] = ex_out
        out.append(aobj)
    return out


def lower_extrude(node, up_to_face_index=None):
    """extrude -> extrude_feature on the active sketch.
    End condition: explicit 'end' field first (blind | through_all | up_to_surface — the latter
    needs the resolver-produced face index), else the v0-exp back-compat forms.
    'reversed': true (the recipe's flipped-direction flag) maps to the tool's 'reverse' param."""
    op = node["operation"]
    end = node.get("end")
    extra = {"reverse": True} if node.get("reversed") is True else {}
    # An explicitly recorded cut direction is authoritative. The low-level tool may still
    # auto-recover omitted directions for backward compatibility, but IR replay must not
    # silently flip a false/true source value and report the opposite geometry as success.
    if op == "cut" and "reversed" in node:
        extra["allow_direction_recovery"] = False
    if node.get("flip_side_to_cut") is True:
        extra["flip_side_to_cut"] = True
    if node.get("draft_angle") is not None and float(node["draft_angle"]) > 0:
        extra["draft_angle_deg"] = math.degrees(float(node["draft_angle"]))
    if node.get("draft_outward") is True:
        extra["draft_outward"] = True
    if node.get("depth2") is not None:
        extra["depth2"] = float(node["depth2"])
    if node.get("end2") is not None:
        extra["end2"] = str(node["end2"])
    if node.get("merge_result") is False:
        extra["merge_result"] = False
    tb = node.get("target_bodies")
    if isinstance(tb, list) and len(tb) > 0:
        extra["target_bodies"] = [str(b) for b in tb if isinstance(b, str) and b.strip()]
    if node.get("from_offset") is not None and float(node["from_offset"]) > 0:
        extra["from_offset"] = float(node["from_offset"])
        if node.get("from_offset_reverse") is True:
            extra["from_offset_reverse"] = True
    reg_anchors = node.get("region_anchors")
    reg_idx = node.get("region_indices")
    if isinstance(reg_anchors, list) and len(reg_anchors) > 0:
        extra["region_indices"] = json.dumps(_normalize_region_anchors(reg_anchors))
    elif reg_idx is not None:
        if isinstance(reg_idx, list):
            extra["region_indices"] = json.dumps([int(i) for i in reg_idx])
        elif isinstance(reg_idx, str) and reg_idx.strip():
            extra["region_indices"] = reg_idx.strip()
    extra.update(_thin_params(node))
    if end in ("up_to_surface", "offset_from_surface"):
        if up_to_face_index is None:
            raise ValueError("%s lowering requires a resolved face index" % end)
        params = {"feature_type": op, "up_to_face_index": int(up_to_face_index)}
        if end == "offset_from_surface":
            params["offset_from_surface"] = True
            params["depth"] = float(node["offset_distance"])
            if node.get("offset_reverse") is True:
                params["offset_reverse"] = True
            if node.get("translate_surface") is True:
                params["translate_surface"] = True
        params.update(extra)
        return [Op("extrude_feature", params,
                   "extrude %s %s face #%d" % (op, end, int(up_to_face_index)))]
    if end == "up_to_body":
        params = {"feature_type": op, "up_to_body_index": int(node["body_index"])}
        params.update(extra)
        return [Op("extrude_feature", params,
                   "extrude %s (up to body #%d)" % (op, node["body_index"]))]
    if end == "up_to_next":
        params = {"feature_type": op, "up_to_next": True}
        params.update(extra)
        return [Op("extrude_feature", params, "extrude %s (up to next)" % op)]
    if end == "through_all_both" or ((end == "through_all" or node.get("through") is True) and node.get("end2") == "through_all"):
        params = {"feature_type": op, "through_all_both": True}
        params.update(extra)
        return [Op("extrude_feature", params, "extrude %s (through-all both)" % op)]
    if end == "mid_plane":
        params = {"feature_type": op, "depth": float(node["depth"]), "mid_plane": True}
        params.update(extra)
        return [Op("extrude_feature", params, "extrude %s (mid-plane, total %g)" % (op, node["depth"]))]
    is_through = (end == "through_all" or node.get("through") is True
                  or node.get("depth") in ("through_all", "through"))
    if is_through:
        params = {"feature_type": op, "through": True}
        params.update(extra)
        return [Op("extrude_feature", params, "extrude %s (through-all)" % op)]
    params = {"feature_type": op, "depth": float(node["depth"])}
    params.update(extra)
    return [Op("extrude_feature", params, "extrude %s (blind)" % op)]


def lower_rib(node):
    """rib -> create_rib on the active sketch (single-line open profile, classic mid-plane rib).
    Non-default flags are emitted only when set — deterministic minimal params."""
    params = {"thickness": float(node["thickness"])}
    if node.get("two_sided") is False:
        params["two_sided"] = False
    if node.get("reverse_thickness_dir") is True:
        # Single-sided ribs only (two_sided=false): thicken the opposite side of the sketch
        # normal. Passthrough added v0.7.0 for tool-surface completeness.
        params["reverse_thickness_dir"] = True
    if node.get("reverse_material_dir") is True:
        params["reverse_material_dir"] = True
    if node.get("is_norm_to_sketch") is True:
        params["is_norm_to_sketch"] = True
    return [Op("create_rib", params, "rib t=%g" % float(node["thickness"]))]


def lower_sketch_3d(node):
    """sketch_3d -> create_3d_sketch + add_3d_sketch_entity* + exit_sketch."""
    ops = [Op("create_3d_sketch", {}, "3D sketch")]
    for prim in node.get("profile", []):
        kind = prim["kind"]
        construction = prim.get("construction") is True
        if kind == "line":
            params = {
                "entity_type": "line",
                "x1": float(prim["x1"]), "y1": float(prim["y1"]), "z1": float(prim["z1"]),
                "x2": float(prim["x2"]), "y2": float(prim["y2"]), "z2": float(prim["z2"]),
            }
        elif kind == "spline":
            params = {"entity_type": "spline", "points": [float(v) for v in prim["points"]]}
        elif kind == "arc_3point":
            params = {
                "entity_type": "arc_3point",
                "x1": float(prim["x1"]), "y1": float(prim["y1"]), "z1": float(prim["z1"]),
                "x2": float(prim["x2"]), "y2": float(prim["y2"]), "z2": float(prim["z2"]),
                "xm": float(prim["xm"]), "ym": float(prim["ym"]), "zm": float(prim["zm"]),
            }
        elif kind == "point":
            params = {
                "entity_type": "point",
                "x": float(prim["x"]), "y": float(prim["y"]), "z": float(prim["z"]),
            }
        else:
            raise ValueError("unsupported 3D profile kind: %r" % (kind,))
        if construction and kind != "point":
            params["construction"] = True
        ops.append(Op("add_3d_sketch_entity", params, "3D " + kind))
    ops.append(Op("exit_sketch", {}, "exit 3D sketch"))
    return ops


def lower_helix(node):
    """helix -> create_helix consuming the immediately preceding circle sketch."""
    dby = node.get("defined_by", "pitch_and_revolution")
    params = {"defined_by": dby}
    if node.get("pitch") is not None:
        params["pitch"] = float(node["pitch"])
    if node.get("revolutions") is not None:
        params["revolutions"] = float(node["revolutions"])
    if node.get("height") is not None:
        params["height"] = float(node["height"])
    if node.get("start_angle") is not None:
        params["start_angle_deg"] = round(math.degrees(float(node["start_angle"])), 6)
    if node.get("clockwise") is True:
        params["clockwise"] = True
    if node.get("reverse") is True:
        params["reverse"] = True
    if node.get("taper_angle") is not None and float(node["taper_angle"]) > 0:
        params["taper_angle_deg"] = round(math.degrees(float(node["taper_angle"])), 6)
    if node.get("taper_outward") is True:
        params["taper_outward"] = True
    return [Op("create_helix", params, "helix (%s)" % dby)]


def lower_sweep(node, guide_names=None):
    """sweep -> ONE extrude_feature(sweep). Supports standard profile+path, native circular_diameter,
    3D sketch / helix paths, optional guide_curves (Mark=2), and merge_result."""
    params = {"feature_type": "sweep", "path_sketch": node_feature(node["path"])}
    if node.get("sketch"):
        params["profile_sketch"] = node_feature(node["sketch"])
    if node.get("operation") == "cut":
        params["operation"] = "cut"
        if node.get("via_boss_then_subtract") is True:
            params["via_boss_then_subtract"] = True
    if node.get("circular_diameter") is not None:
        params["circular_diameter"] = float(node["circular_diameter"])
    if guide_names:
        params["guide_curves"] = json.dumps(guide_names)
    if node.get("merge_result") is False:
        params["merge_result"] = False
    if node.get("twist_ctrl") is not None:
        params["twist_ctrl"] = str(node["twist_ctrl"])
    if node.get("twist_angle") is not None:
        params["twist_angle"] = float(node["twist_angle"])
    elif node.get("twist_turns") is not None:
        params["twist_angle"] = float(node["twist_turns"]) * 2.0 * math.pi
    params.update(_thin_params(node))
    return [Op("extrude_feature", params, "sweep along path node %s" % node["path"])]


def lower_linear_pattern(node, feature_names=None):
    """linear_pattern -> ONE create_pattern(linear). Single seed's RUNTIME name flows via
    node_feature (circular_pattern's mechanism); multi-seed `features` passes compiled runtime
    names via features_json (Mark=4). direction is the canonical axis letter (the
    tool selects the default plane whose normal is that axis); 'flip' (v0.7.0 tool extension)
    patterns toward the NEGATIVE axis. Single direction by design — the tool's documented D2 is
    unwired in C# (recorded gap); grids compose as a pattern OF a pattern."""
    params = {"pattern_type": "linear",
              "direction": node["direction"].upper(),
              "spacing": float(node["spacing"]),
              "count": int(node["count"])}
    if node.get("bodies") is not None:
        params["bodies_json"] = json.dumps(node["bodies"])
        seed_desc = "bodies=%s" % (node["bodies"],)
    elif node.get("features") is not None:
        params["features_json"] = json.dumps(feature_names or [])
        seed_desc = "features=%s" % (node["features"],)
    else:
        params["feature_name"] = node_feature(node["feature"])
        seed_desc = "seed = node %s" % (node["feature"],)
    if node.get("flip") is True:
        params["flip"] = True
    return [Op("create_pattern", params,
               "linear pattern %dx @ %g m along %s%s (%s)"
               % (int(node["count"]), float(node["spacing"]), node["direction"].upper(),
                  " (flipped)" if node.get("flip") is True else "", seed_desc))]


def lower_material(material):
    """graph-level material -> ONE set_part_material AFTER the last node (material is document
    state, not a tree feature; part graphs only — validation enforces it)."""
    params = {}
    if material.get("name"):
        params["material_name"] = material["name"]
    if material.get("library"):
        params["library"] = material["library"]
    if material.get("density_kg_m3") is not None:
        params["density_override"] = float(material["density_kg_m3"])
    desc = material.get("name") or ("density=%g kg/m^3" % float(material["density_kg_m3"]))
    return [Op("set_part_material", params, "material '%s'" % desc)]


def lower_revolve(node):
    """revolve -> extrude_feature(revolve) on the active sketch. Supports either an in-sketch 2D
    axis segment (`axis: {x1,y1,x2,y2}`) OR an external reference axis (`axis_ref`: axis name,
    canonical 'X'/'Y'/'Z', or `{datums:[d1,d2]}`). Angle: IR carries RADIANS; tool takes DEGREES."""
    angle_rad = float(node.get("angle") or (2.0 * math.pi))
    params = {"feature_type": "revolve",
              "angle": math.degrees(angle_rad)}
    operation = node.get("operation", "boss")
    if operation == "cut":
        params["operation"] = "cut"  # FeatureRevolve2.IsCut at the execution boundary
    if node.get("reversed") is True:
        params["reverse"] = True  # FeatureRevolve2.ReverseDir (v0.3.1)
    if node.get("merge_result") is False:
        params["merge_result"] = False
    rev_type = node.get("revolve_type")
    if rev_type in ("one_direction", "mid_plane", "two_direction"):
        params["revolve_type"] = rev_type
    if rev_type == "two_direction" and node.get("angle2") is not None:
        params["angle2"] = math.degrees(float(node["angle2"]))
    params.update(_thin_params(node))

    ops = []
    axis_ref = node.get("axis_ref")
    if axis_ref is not None:
        _CANON_DATUMS = {"X": ("top", "front"), "Y": ("front", "right"), "Z": ("top", "right")}
        if isinstance(axis_ref, str) and axis_ref.strip().upper() in _CANON_DATUMS:
            d1, d2 = _CANON_DATUMS[axis_ref.strip().upper()]
            ops.append(Op("add_reference_geometry",
                          {"type": "axis",
                           "entity1_name": _PLANE[d1], "entity1_type": "PLANE",
                           "entity2_name": _PLANE[d2], "entity2_type": "PLANE"},
                          "revolve axis: %s ∩ %s" % (_PLANE[d1], _PLANE[d2])))
            params["axis_name"] = FROM_PREV_FEATURE
            axis_desc = "axis_ref=%s" % axis_ref.strip().upper()
        elif isinstance(axis_ref, dict) and axis_ref.get("datums"):
            d1, d2 = axis_ref["datums"]
            ops.append(Op("add_reference_geometry",
                          {"type": "axis",
                           "entity1_name": _PLANE[d1], "entity1_type": "PLANE",
                           "entity2_name": _PLANE[d2], "entity2_type": "PLANE"},
                          "revolve axis: %s ∩ %s" % (_PLANE[d1], _PLANE[d2])))
            params["axis_name"] = FROM_PREV_FEATURE
            axis_desc = "axis_ref=%s∩%s" % (d1, d2)
        else:
            params["axis_name"] = str(axis_ref).strip()
            axis_desc = "axis_ref=%s" % params["axis_name"]
    else:
        axis = node["axis"]
        params["axis_x1"] = float(axis["x1"])
        params["axis_y1"] = float(axis["y1"])
        params["axis_x2"] = float(axis["x2"])
        params["axis_y2"] = float(axis["y2"])
        axis_desc = "(%g,%g)-(%g,%g)" % (axis["x1"], axis["y1"], axis["x2"], axis["y2"])

    ops.append(Op("extrude_feature", params,
                  "revolve %s %.6g rad about %s" % (operation, angle_rad, axis_desc)))
    return ops


def lower_circular_pattern(node, feature_names=None):
    """circular_pattern -> reference axis from two datum planes + create_pattern(circular).
    Two runtime names flow through sentinels: the created AXIS (FROM_PREV_FEATURE — the
    immediately preceding op's response) and the SEED feature (node_feature(id) — recorded when
    that node executed). Both are localization-proof by construction."""
    d1, d2 = node["axis"]["datums"]
    pattern_params = {
        "pattern_type": "circular",
        "axis_name": FROM_PREV_FEATURE,
        "count": int(node["count"]),
        "angle": float(node["angle_deg"]),
        "equal_spacing": node.get("equal_spacing", True) is not False,
    }
    if node.get("bodies") is not None:
        pattern_params["bodies_json"] = json.dumps(node["bodies"])
    elif node.get("features") is not None:
        # Runtime names are resolved by the compiler for EVERY seed, never guessed from the tree.
        pattern_params["features_json"] = json.dumps(feature_names or [])
    else:
        pattern_params["feature_name"] = node_feature(node["feature"])
    if node.get("geometry_pattern") is True:
        pattern_params["geometry_pattern"] = True
    return [
        Op("add_reference_geometry",
           {"type": "axis",
            "entity1_name": _PLANE[d1], "entity1_type": "PLANE",
            "entity2_name": _PLANE[d2], "entity2_type": "PLANE"},
           "pattern axis: %s ∩ %s" % (_PLANE[d1], _PLANE[d2])),
        Op("create_pattern", pattern_params,
           "circular pattern %dx @ %g deg (seeds = %s)"
           % (int(node["count"]), float(node["angle_deg"]),
              node.get("bodies") or node.get("features") or node.get("feature"))),
    ]


def lower_loft(node, profile_names, guide_names=None):
    """loft -> ONE extrude_feature(loft) over 2+ profile sketches with optional guide_curves,
    closed_loft, tangency controls, and merge_result."""
    params = {"feature_type": "loft", "profiles": json.dumps(profile_names)}
    if guide_names:
        params["guide_curves"] = json.dumps(guide_names)
    if node.get("closed") is True:
        params["closed_loft"] = True
    if node.get("maintain_tangency") is True:
        params["maintain_tangency"] = True
    if node.get("start_tangency") not in (None, "none"):
        params["start_tangency"] = node["start_tangency"]
    if node.get("end_tangency") not in (None, "none"):
        params["end_tangency"] = node["end_tangency"]
    if node.get("start_tangent_length") is not None:
        params["start_tangent_length"] = float(node["start_tangent_length"])
    if node.get("end_tangent_length") is not None:
        params["end_tangent_length"] = float(node["end_tangent_length"])
    if node.get("reverse_start_tangent") is True:
        params["reverse_start_tangent"] = True
    if node.get("reverse_end_tangent") is True:
        params["reverse_end_tangent"] = True
    if node.get("merge_result") is False:
        params["merge_result"] = False
    return [Op("extrude_feature", params, "loft over %d profiles %s" % (len(profile_names), profile_names))]


def lower_sheet_metal(node):
    """sheet_metal (base flange) -> sheet_metal_feature(base_flange) on the active sketch (the
    profile sketch must immediately precede, like extrude). bend_radius omitted => the tool's
    default (= thickness); k_factor omitted => the tool default 0.5."""
    params = {"feature_type": "base_flange", "thickness": float(node["thickness"])}
    if node.get("bend_radius") is not None:
        params["bend_radius"] = float(node["bend_radius"])
    if node.get("k_factor") is not None:
        params["k_factor"] = float(node["k_factor"])
    if node.get("reverse_thickness") is True:
        # Thickness DIRECTION: reproduce the ORIGINAL base flange's own flag (the reader reports
        # it) — a wrong side puts every later bend-sketch plane off the sheet.
        params["reverse_thickness"] = True
    if node.get("symmetric_thickness") is True:
        # Material both ways off the sketch plane (±t/2). Reproduce the ORIGINAL's own flag: the
        # thickness-direction flags also define the intrinsic sheet orientation that downstream
        # bend directions are measured against (the 4-1 Bend1 mirror-fold lesson).
        params["symmetric_thickness"] = True
    if node.get("width") is not None:
        params["width"] = float(node["width"])
    if node.get("mid_plane") is True:
        params["mid_plane"] = True
    return [Op("sheet_metal_feature", params,
               "base flange t=%g" % float(node["thickness"]))]


def lower_sketched_bend(node):
    """sketched_bend -> sheet_metal_feature(sketched_bend) on the active bend-line sketch.
    Angle: IR carries RADIANS (recipe SI, C4); the tool boundary takes DEGREES. radius OMITTED
    in the node => use_default_radius=true (the sheet's default — matches a recipe sketched_bend
    block with no radius). The fixed anchor's 3D point passes STRAIGHT THROUGH as fixed_x/y/z:
    the coordinate IS the side selector (SolidWorks derives which half stays put from the pick
    point), so unlike edge/face anchors there is NO index-resolution step."""
    angle_rad = float(node.get("angle") or (math.pi / 2.0))
    near = node["fixed"]["near"]
    params = {"feature_type": "sketched_bend",
              "angle": round(math.degrees(angle_rad), 6),
              "fixed_x": float(near[0]), "fixed_y": float(near[1]), "fixed_z": float(near[2])}
    if node.get("radius") is not None:
        params["bend_radius"] = float(node["radius"])
    else:
        params["use_default_radius"] = True
    if node.get("position") not in (None, "centerline"):
        params["bend_position"] = node["position"]
    if node.get("flip") is True:
        params["flip"] = True
    return [Op("sheet_metal_feature", params,
               "sketched bend %.6g rad, fixed near (%g,%g,%g)"
               % (angle_rad, near[0], near[1], near[2]))]


def lower_edge_flange(node, edge_index):
    """edge_flange — TWO MODES (v0.7.0 / v0.3.0 / v0.28.0):
    SIMPLE / MULTI-EDGE LENGTH mode (`length` given): ONE sheet_metal_feature(edge_flange) call
    supporting single `edge_index` or list of `edge_indices`, explicit `radius`, `position`,
    `length_type`, `gap` (including negative for overlap), `relief_*`, `flip`.
    CUSTOM PROFILE mode (frame+profile OR edges+profiles given): multi-phase edge_flange_sketch ->
    profile -> (exit_sketch for multi-edge) -> edge_flange_finish."""
    angle_deg = math.degrees(float(node.get("angle") or (math.pi / 2.0)))

    def _apply_relief_and_gap(target):
        if node.get("gap") is not None:
            target["gap_distance"] = float(node["gap"])
        if node.get("relief_type") is not None:
            target["relief_type"] = str(node["relief_type"])
        if node.get("relief_ratio") is not None:
            target["relief_ratio"] = float(node["relief_ratio"])
        if node.get("relief_width") is not None:
            target["relief_width"] = float(node["relief_width"])
        if node.get("relief_depth") is not None:
            target["relief_depth"] = float(node["relief_depth"])
        if node.get("use_default_relief") is not None:
            target["use_default_relief"] = bool(node["use_default_relief"])

    if node.get("length") is not None:
        params = {"feature_type": "edge_flange",
                  "flange_length": float(node["length"]), "angle": angle_deg}
        if isinstance(edge_index, (list, tuple)):
            if len(edge_index) == 1:
                params["edge_index"] = int(edge_index[0])
            else:
                params["edge_indices"] = json.dumps([int(i) for i in edge_index])
        else:
            params["edge_index"] = int(edge_index)
        if node.get("radius") is not None:
            params["bend_radius"] = float(node["radius"])
            params["use_default_radius"] = False
        if node.get("position") not in (None, "material_inside"):
            params["bend_position"] = node["position"]
        if node.get("length_type") is not None:
            params["length_type"] = node["length_type"]
        _apply_relief_and_gap(params)
        if node.get("flip") is True:
            params["flip"] = True
        return [Op("sheet_metal_feature", params,
                   "edge flange (length): %g on edge(s) %s" % (float(node["length"]), edge_index))]

    profiles_list = node.get("profiles")
    if isinstance(profiles_list, list) and isinstance(edge_index, (list, tuple)) and len(profiles_list) == len(edge_index):
        # SolidWorks auto-deletes unconsumed InsertSketchForEdgeFlange sketches on exit_sketch(),
        # so consume each edge sequentially: [edge_flange_sketch -> profile -> edge_flange_finish].
        # Edge 0 uses its pre-resolved edge_index; subsequent edges re-pick by world-space `near`
        # coordinates because earlier flanges re-number FlattenEdges().
        ops = []
        edges_meta = node.get("edges") if isinstance(node.get("edges"), list) else []
        for k, (ei, pobj) in enumerate(zip(edge_index, profiles_list)):
            ei = int(ei)
            near = None
            if k >= 1 and k < len(edges_meta) and isinstance(edges_meta[k], dict):
                cand = edges_meta[k].get("near")
                if isinstance(cand, (list, tuple)) and len(cand) >= 3:
                    near = [float(cand[0]), float(cand[1]), float(cand[2])]
            edge_sel = ({"ex": near[0], "ey": near[1], "ez": near[2]} if near is not None
                        else {"edge_index": ei})
            gen = {"feature_type": "edge_flange_sketch", **edge_sel, "angle": angle_deg}
            if node.get("flip") is True:
                gen["flip"] = True
            ops.append(Op("sheet_metal_feature", gen,
                          "edge flange[%d]: generate+clear profile sketch (%s)" % (
                              k, f"near={near}" if near is not None else f"edge #{ei}")))
            profile_ops = [_profile_op(prim) for prim in pobj.get("profile", [])]
            if len(profile_ops) >= 4:
                ops.append(Op(
                    "add_sketch_entities",
                    {"segments": [po.params for po in profile_ops]},
                    "batch %d sketch entities" % len(profile_ops),
                ))
            else:
                ops.extend(profile_ops)
            fin = {"feature_type": "edge_flange_finish", **edge_sel, "angle": angle_deg}
            if node.get("radius") is not None:
                fin["bend_radius"] = float(node["radius"])
            else:
                fin["use_default_radius"] = True
            if node.get("position") not in (None, "material_inside"):
                fin["bend_position"] = node["position"]
            if node.get("flip") is True:
                fin["flip"] = True
            _apply_relief_and_gap(fin)
            ops.append(Op("sheet_metal_feature", fin,
                          "edge flange[%d] (custom): finish edge" % k))
        return ops

    single_idx = int(edge_index[0]) if isinstance(edge_index, (list, tuple)) else int(edge_index)
    gen = {"feature_type": "edge_flange_sketch", "edge_index": single_idx,
           "angle": angle_deg}
    if node.get("flip") is True:
        gen["flip"] = True
    ops = [Op("sheet_metal_feature", gen,
              "edge flange: generate+clear the profile sketch on edge #%d" % single_idx)]
    profile_ops = [_profile_op(prim) for prim in node.get("profile", [])]
    if len(profile_ops) >= 4:
        ops.append(Op(
            "add_sketch_entities",
            {"segments": [po.params for po in profile_ops]},
            "batch %d sketch entities" % len(profile_ops),
        ))
    else:
        ops.extend(profile_ops)
    fin = {"feature_type": "edge_flange_finish", "edge_index": single_idx,
           "angle": angle_deg}
    if node.get("radius") is not None:
        fin["bend_radius"] = float(node["radius"])
    else:
        fin["use_default_radius"] = True
    if node.get("position") not in (None, "material_inside"):
        fin["bend_position"] = node["position"]
    if node.get("flip") is True:
        fin["flip"] = True
    _apply_relief_and_gap(fin)
    ops.append(Op("sheet_metal_feature", fin, "edge flange: create from the edited profile"))
    return ops


def lower_hem(node, edge_indices):
    """hem -> ONE sheet_metal_feature(hem) over resolved edge_indices."""
    params = {
        "feature_type": "hem",
        "hem_type": node.get("hem_type", "closed"),
        "edge_indices": json.dumps([int(i) for i in edge_indices]),
    }
    if node.get("length") is not None:
        params["flange_length"] = float(node["length"])
    if node.get("gap") is not None:
        params["gap_distance"] = float(node["gap"])
    if node.get("angle") is not None:
        params["angle"] = round(math.degrees(float(node["angle"])), 6)
    if node.get("radius") is not None:
        params["bend_radius"] = float(node["radius"])
    if node.get("miter_gap") is not None:
        params["miter_gap"] = float(node["miter_gap"])
    if node.get("position") is not None:
        params["bend_position"] = node["position"]
    if node.get("flip") is True:
        params["flip"] = True
    return [Op("sheet_metal_feature", params,
               "hem (%s) on %d edge(s)" % (params["hem_type"], len(edge_indices)))]


def lower_curve_pattern(node, curve_name, feature_names=None, body_names=None):
    """curve_pattern -> ONE create_pattern(curve)."""
    params = {
        "pattern_type": "curve",
        "curve_name": curve_name,
        "count": int(node["count"]),
        "equal_spacing": node.get("equal_spacing", False) is True,
    }
    if node.get("spacing") is not None:
        params["spacing"] = float(node["spacing"])
    if node.get("bodies") is not None:
        params["bodies_json"] = json.dumps(body_names if body_names is not None else node["bodies"])
    elif node.get("features") is not None:
        params["features_json"] = json.dumps(feature_names or [])
    else:
        params["feature_name"] = node_feature(node["feature"])
    if node.get("flip") is True:
        params["flip"] = True
    if node.get("tangent_to_curve") is False:
        params["tangent_to_curve"] = False
    if node.get("offset_curve") is True:
        params["offset_curve"] = True
    if node.get("geometry_pattern") is True:
        params["geometry_pattern"] = True
    if node.get("skip_instances"):
        params["skip_instances"] = json.dumps([int(i) for i in node["skip_instances"]])
    return [Op("create_pattern", params,
               "curve pattern %dx along %s" % (int(node["count"]), curve_name))]


def lower_trim_surface(node, trim_tool_name="", surface_names=None, trim_plane=None):
    """trim_surface -> ONE surface_finish_feature(trim), optionally preceded by add_reference_geometry(plane)."""
    ops = []
    if trim_plane is not None and node.get("mutual") is not True:
        ops.append(Op("add_reference_geometry", {
            "type": "plane",
            "origin_json": json.dumps([float(v) for v in trim_plane["origin"][:3]]),
            "xdir_json": json.dumps([float(v) for v in trim_plane["xdir"][:3]]),
            "ydir_json": json.dumps([float(v) for v in trim_plane["ydir"][:3]]),
        }, "trim_surface: fixed reference plane"))
        trim_tool_name = FROM_PREV_FEATURE
    params = {
        "operation": "trim",
        "mutual": node.get("mutual") is True,
        "keep_or_remove": node.get("keep_or_remove", "keep"),
        "pick_points": json.dumps([[float(c) for c in pt] for pt in node["pick_points"]]),
    }
    if node.get("mutual") is True:
        params["surface_bodies"] = json.dumps(surface_names or [])
    else:
        params["trim_tool"] = trim_tool_name
    if node.get("sew_surface") is True:
        params["sew_surface"] = True
    ops.append(Op("surface_finish_feature", params,
                  "trim surface (%s)" % params["keep_or_remove"]))
    return ops


def lower_move_copy_body(node, body_names):
    """move_copy_body -> ONE surface_finish_feature(move_copy_body); IR rotate radians -> degrees."""
    t = node.get("translate") or [0.0, 0.0, 0.0]
    ro = node.get("rot_origin") or [0.0, 0.0, 0.0]
    r_deg = node.get("rot_deg")
    if r_deg is not None and len(r_deg) >= 3:
        rx_deg, ry_deg, rz_deg = float(r_deg[0]), float(r_deg[1]), float(r_deg[2])
    else:
        r = node.get("rotate") or [0.0, 0.0, 0.0]
        rx_deg = round(math.degrees(float(r[0])), 6)
        ry_deg = round(math.degrees(float(r[1])), 6)
        rz_deg = round(math.degrees(float(r[2])), 6)
    params = {
        "operation": "move_copy_body",
        "bodies": json.dumps(body_names),
        "translate_x": float(t[0]), "translate_y": float(t[1]), "translate_z": float(t[2]),
        "rot_origin_x": float(ro[0]), "rot_origin_y": float(ro[1]), "rot_origin_z": float(ro[2]),
        "rot_x_deg": rx_deg,
        "rot_y_deg": ry_deg,
        "rot_z_deg": rz_deg,
        "copy": node.get("copy") is True,
        "num_copies": int(node.get("num_copies") or 1),
    }
    return [Op("surface_finish_feature", params,
               "move/copy %d body(ies) copy=%s" % (len(body_names), params["copy"]))]


def lower_scale(node, body_names=None):
    """scale -> ONE surface_finish_feature(operation='scale')."""
    uniform = node.get("uniform", True) is not False
    about = str(node.get("about") or "centroid")
    params = {
        "operation": "scale",
        "scale_type": about,
        "uniform": uniform,
    }
    if uniform:
        fac = float(node["factor"])
        params["scale_factor"] = fac
    else:
        params["scale_x"] = float(node["scale_x"])
        params["scale_y"] = float(node["scale_y"])
        params["scale_z"] = float(node["scale_z"])
    if body_names:
        params["bodies"] = json.dumps(body_names)
    if node.get("coordinate_system"):
        params["coordinate_system"] = str(node["coordinate_system"])
    desc = (
        "scale uniform=%.6g about %s" % (params["scale_factor"], about)
        if uniform
        else "scale (%g, %g, %g) about %s" % (params["scale_x"], params["scale_y"], params["scale_z"], about)
    )
    return [Op("surface_finish_feature", params, desc)]


def lower_mirror(node, feature_names, plane_face_index=None):
    """mirror -> ONE create_pattern(mirror) over the referenced nodes' RUNTIME feature names
    (or solid bodies via bodies_json, v0.9.6). v0.5.9: supports planar face mirror via plane_face_index;
    v0.9.5: supports datum + offset via add_reference_geometry."""
    bodies = node.get("bodies")
    seed_params = ({"bodies_json": json.dumps(bodies)} if bodies is not None
                   else {"features_json": json.dumps(feature_names)})
    if node.get("geometry_pattern") is True:
        seed_params["geometry_pattern"] = True
    if node.get("knit_surfaces") is True:
        seed_params["knit_surfaces"] = True
    seed_desc = "bodies %s" % bodies if bodies is not None else "%s" % feature_names
    if plane_face_index is not None:
        return [Op("create_pattern",
                   {"pattern_type": "mirror", **seed_params, "plane_face_index": int(plane_face_index)},
                   "mirror %s about face #%d" % (seed_desc, int(plane_face_index)))]
    d = node["plane"]["datum"]
    offset = float(node["plane"].get("offset") or 0.0)
    if abs(offset) > 1e-9:
        return [
            Op("add_reference_geometry",
               {"type": "plane", "ref_plane_name": _PLANE[d], "offset": offset},
               "mirror: offset plane %s %+g m" % (_PLANE[d], offset)),
            Op("create_pattern",
               {"pattern_type": "mirror", **seed_params, "plane": FROM_PREV_FEATURE},
               "mirror %s about %s %+g m" % (seed_desc, _PLANE[d], offset)),
        ]
    return [Op("create_pattern",
               {"pattern_type": "mirror", **seed_params, "plane": _PLANE[d]},
               "mirror %s about %s" % (seed_desc, _PLANE[d]))]


def lower_component(node, resolved_source_path=None):
    """component -> ONE insert_component with the FULL transform (13 numbers, the reader's
    layout) as a JSON-array STRING (ADR-022). Supports .SLDPRT, pre-existing .SLDASM, or
    recursively compiled subassembly .SLDASM via resolved_source_path (v0.5.1 Track B2)."""
    path = resolved_source_path or (node.get("source") or {}).get("path") or ""
    tr = [float(v) for v in node["transform"]]
    if node.get("rotation_order") == "column_major":
        # Transpose 3x3 rotation block from column-major (SolidWorks Transform2.ArrayData / TXT 8.4)
        # to MCP row-major layout while keeping translation + scale intact.
        tr = [tr[0], tr[3], tr[6], tr[1], tr[4], tr[7], tr[2], tr[5], tr[8], tr[9], tr[10], tr[11], tr[12]]
    params = {"file_path": path,
              "transform_json": json.dumps(tr),
              "fixed": node.get("fixed") is True}
    if node.get("config"):
        params["config"] = node["config"]
    if node.get("instance_name"):
        params["instance_name"] = str(node["instance_name"]).strip()
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return [Op("insert_component", params,
               "component %s%s" % (name, " (fixed)" if node.get("fixed") is True else ""))]


def lower_component_pattern(node, component_names):
    """v0.28.0: component_pattern -> ONE create_component_pattern call (linear or circular)."""
    ptype = node["pattern_type"]
    params = {
        "pattern_type": ptype,
        "component_names": json.dumps(list(component_names)),
        "count": int(node["count"]),
    }
    if ptype == "linear":
        params["direction"] = str(node.get("direction") or "X")
        params["spacing"] = float(node["spacing"])
        if node.get("flip") is True:
            params["flip"] = True
        if node.get("direction2"):
            params["direction2"] = str(node["direction2"])
        if node.get("spacing2") is not None:
            params["spacing2"] = float(node["spacing2"])
        if node.get("count2") is not None:
            params["count2"] = int(node["count2"])
        if node.get("flip2") is True:
            params["flip2"] = True
    else:
        params["axis_name"] = str(node.get("axis") or "Z")
        if node.get("spacing_deg") is not None:
            params["spacing_deg"] = float(node["spacing_deg"])
        elif node.get("angle") is not None:
            params["spacing_deg"] = round(math.degrees(float(node["angle"])), 6)
        else:
            params["spacing_deg"] = 360.0
        if node.get("equal_spacing") is False:
            params["equal_spacing"] = False
        if node.get("flip") is True:
            params["flip"] = True
    if node.get("skip_instances"):
        params["skip_instances"] = json.dumps([int(i) for i in node["skip_instances"]])
    return [Op("create_component_pattern", params,
               "%s component_pattern (%d×)" % (ptype, int(node["count"])))]


def lower_mate(node, sides):
    """mate -> ONE add_mate. sides = [(runtime_component_name, 'face'|'edge', index), ...2] —
    the resolver already turned each side's COMPONENT-LOCAL anchor into an entity index
    (index-first selection, KNOWN-LIMITATIONS #6). Values: distance passes SI meters through;
    angle converts IR RADIANS -> tool-boundary DEGREES (C4). alignment/flip verbatim (C7)."""
    if node["mate_type"] == "width" and len(sides) == 4:
        (an, ak, ai), (bn, bk, bi), (cn, ck, ci), (dn, dk, di) = sides
        params = {"mate_type": "width",
                  "a_component": an, "a_kind": ak, "a_index": int(ai),
                  "b_component": bn, "b_kind": bk, "b_index": int(bi),
                  "c_component": cn, "c_kind": ck, "c_index": int(ci),
                  "d_component": dn, "d_kind": dk, "d_index": int(di)}
    else:
        (an, ak, ai), (bn, bk, bi) = sides
        params = {"mate_type": node["mate_type"],
                  "a_component": an, "a_kind": ak, "a_index": int(ai),
                  "b_component": bn, "b_kind": bk, "b_index": int(bi)}
    if node.get("alignment"):
        params["alignment"] = node["alignment"]
    if node.get("flip") is True:
        params["flip"] = True
    if node["mate_type"] == "distance":
        params["value"] = float(node["value"])
        if node.get("value_min") is not None:
            params["value_min"] = float(node["value_min"])
        if node.get("value_max") is not None:
            params["value_max"] = float(node["value_max"])
    elif node["mate_type"] == "angle":
        params["value"] = round(math.degrees(float(node["value"])), 6)
        if node.get("value_min") is not None:
            params["value_min"] = round(math.degrees(float(node["value_min"])), 6)
        if node.get("value_max") is not None:
            params["value_max"] = round(math.degrees(float(node["value_max"])), 6)
    elif node["mate_type"] == "gear":
        params["gear_ratio_num"] = float(node.get("gear_ratio_num") or 1.0)
        params["gear_ratio_den"] = float(node.get("gear_ratio_den") or 1.0)
    elif node["mate_type"] == "screw":
        pitch_val = node.get("pitch") if node.get("pitch") is not None else node.get("value")
        params["pitch"] = float(pitch_val)
    if node.get("lock_rotation") is True:
        params["lock_rotation"] = True
    if node.get("rebuild") is False:
        params["rebuild"] = False
    # v0.9.6: Forward expected geometric kind for direct face_index/edge_index anchors (fail-fast).
    for pfx, side_def in zip(("a", "b", "c", "d"), node.get("sides") or []):
        anc = side_def.get("anchor") if isinstance(side_def, dict) else None
        if isinstance(anc, dict) and ("face_index" in anc or "edge_index" in anc):
            akind = anc.get("kind")
            if isinstance(akind, str) and akind not in ("", "datum_plane"):
                params[f"{pfx}_expected_kind"] = akind
    return [Op("add_mate", params,
               "%s mate %s[%s#%d] ~ %s[%s#%d]"
               % (node["mate_type"], an, ak, int(ai), bn, bk, int(bi)))]


def lower_hole(node, face_index, center2d):
    """hole (Mode A legacy) -> create_sketch(on_face, face_index) + circle at the resolved centre + through cut."""
    r = float(node["diameter"]) / 2.0
    cx, cy = center2d
    return [
        Op("create_sketch", {"on_face": True, "face_index": int(face_index)},
           "hole: sketch on top face #%d" % face_index),
        Op("add_sketch_entity", {"entity_type": "circle", "cx": cx, "cy": cy, "radius": r},
           "hole: circle at centre"),
        Op("extrude_feature", {"feature_type": "cut", "through": True}, "hole: through-all cut"),
    ]


def lower_hole_on_plane(node, face_index=None):
    """v0.9.10: hole (Mode B planar) -> sketch on datum/offset or face + circle + cut."""
    r = float(node["diameter"]) / 2.0
    cx, cy = float(node["center"][0]), float(node["center"][1])
    on = node["on"]
    ops = []
    if face_index is not None:
        ops.append(Op("create_sketch", {"on_face": True, "face_index": int(face_index)},
                      "hole: sketch on face #%d" % int(face_index)))
    else:
        datum = on["datum"]
        off = float(on.get("offset") or 0.0)
        if abs(off) > 1e-9:
            ops.append(Op("add_reference_geometry",
                          {"type": "plane", "ref_plane_name": _PLANE[datum], "offset": off},
                          "hole: offset plane %s %+g m" % (_PLANE[datum], off)))
            ops.append(Op("create_sketch", {"plane": FROM_PREV_FEATURE}, "hole: sketch on offset plane"))
        else:
            ops.append(Op("create_sketch", {"plane": _PLANE[datum]}, "hole: sketch on %s" % _PLANE[datum]))
    ops.append(Op("add_sketch_entity", {"entity_type": "circle", "cx": cx, "cy": cy, "radius": r},
                  "hole: circle d=%g" % float(node["diameter"])))
    if node.get("through") is True:
        ops.append(Op("extrude_feature", {"feature_type": "cut", "through_all_both": True},
                      "hole: through-all-both cut"))
    else:
        ops.append(Op("extrude_feature", {"feature_type": "cut", "depth": float(node["depth"])},
                      "hole: blind cut depth=%g" % float(node["depth"])))
    return ops


def lower_hole_3d(node, face_index=None, principal_datum=None):
    """v0.9.10: hole (Mode C 3D point/points + axis) -> either datum-plane circle(s) + through_all_both cut
    or create_hole_wizard on the resolved planar face. RFC-003 adds multi-point hole.points[] and
    geometry-neutral hole.thread cosmetic thread annotation (dV=0, dA=0)."""
    raw_pts = node.get("points") if isinstance(node.get("points"), list) and node.get("points") else [node["point"]]
    pts = [[float(v) for v in pt] for pt in raw_pts]
    px, py, pz = pts[0]
    diam = float(node["diameter"])
    through = node.get("through") is True
    ops = []
    if through and principal_datum is not None and face_index is None:
        ops.append(Op("create_sketch", {"plane": _PLANE[principal_datum]},
                      "hole_3d: sketch on %s" % _PLANE[principal_datum]))
        for idx_p, (qx, qy, qz) in enumerate(pts):
            # Project 3D point onto canonical SolidWorks datum sketch coordinates:
            # front (Z): u=x, v=y; top (Y): u=x, v=-z; right (X): u=-z, v=y
            if principal_datum == "front":
                u, v = qx, qy
            elif principal_datum == "top":
                u, v = qx, -qz
            else:  # right
                u, v = -qz, qy
            ops.append(Op("add_sketch_entity",
                          {"entity_type": "circle", "cx": round(u, 9), "cy": round(v, 9), "radius": diam / 2.0},
                          "hole_3d: circle[%d] d=%g at (%g,%g)" % (idx_p, diam, u, v)))
        ops.append(Op("extrude_feature", {"feature_type": "cut", "through_all_both": True},
                      "hole_3d: through-all-both cut"))
    else:
        params = {
            "hole_type": "hole",
            "size": "%g" % round(diam * 1000.0, 3),
            "standard": "iso",
            "through": through,
            "diameter": diam,
            "x": px,
            "y": py,
            "z": pz,
        }
        if len(pts) > 1:
            params["points"] = pts
        if not through:
            params["depth"] = float(node["depth"])
        if face_index is not None:
            params["face_index"] = int(face_index)
        ops.append(Op("create_hole_wizard", params,
                      "hole_3d: create_hole_wizard d=%g (%d pt)" % (diam, len(pts))))
    ht = node.get("thread")
    if isinstance(ht, dict):
        t_thr = ht.get("through_thread") is True
        for qx, qy, qz in pts:
            ct_params = {
                "near": [qx, qy, qz],
                "start_near": [qx, qy, qz],
                "thread_diameter": float(ht["major_diameter"]),
                "through": t_thr,
                "designation": str(ht["designation"]),
            }
            if not t_thr:
                ct_params["depth"] = float(ht["depth"])
            ops.append(Op("create_cosmetic_thread", ct_params,
                          "hole.thread: cosmetic %s" % ht["designation"]))
    return ops


def lower_cosmetic_thread(node, face_index=None, start_near=None):
    """RFC-003 (Profile 1.4.0) P0-A2: cosmetic_thread -> create_cosmetic_thread (dV=0, dA=0)."""
    placement = str(node.get("placement") or "external")
    if placement == "external" and node.get("minor_diameter") is not None:
        td = float(node["minor_diameter"])
    else:
        td = float(node["major_diameter"])
    through = node.get("through") is True
    params = {
        "thread_diameter": td,
        "through": through,
        "designation": str(node["designation"]),
    }
    if not through:
        params["depth"] = float(node["depth"])
    if face_index is not None:
        params["face_index"] = int(face_index)
    elif isinstance(node.get("face"), dict) and node["face"].get("near") is not None:
        params["near"] = [float(v) for v in node["face"]["near"]]
    if start_near is not None:
        params["start_near"] = [float(v) for v in start_near]
    return [Op("create_cosmetic_thread", params,
               "cosmetic_thread %s (%s)" % (node["designation"], placement))]


def lower_fillet(node, edge_indices=None, resolved_conditions=None, full_round_face_sets=None, direct_edges=None,
                 fillet_policy=None, watch_targets=None):
    """fillet -> ONE add_edge_feature over resolved edge_indices, edge_conditions, select_all_edges,
    or full_round_face_sets (3 face-index lists, v0.9.7)."""
    eff_policy = node.get("fillet_policy") or fillet_policy or "legacy"
    if full_round_face_sets is not None:
        is_face = node.get("mode") == "face"
        params = {
            "feature_type": "fillet",
            "radius_or_distance": float(node["radius"]) if is_face else 0.0,
            "full_round_faces_json": json.dumps([[int(i) for i in fs] for fs in full_round_face_sets]),
        }
        if node.get("propagate_tangent") is not None:
            params["propagate_tangent"] = bool(node["propagate_tangent"])
        if node.get("keep_features") is not None:
            params["keep_features"] = bool(node["keep_features"])
        return [Op("add_edge_feature", params,
                   "%s fillet on %d face sets %s" % ("face" if is_face else "full-round", len(full_round_face_sets), full_round_face_sets))]
    params = {"feature_type": "fillet",
              "radius_or_distance": float(node["radius"])}
    if eff_policy == "strict":
        params["propagate_tangent"] = False
    elif node.get("propagate_tangent") is not None:
        params["propagate_tangent"] = bool(node["propagate_tangent"])
    if eff_policy and eff_policy != "legacy":
        params["fillet_policy"] = eff_policy
    if watch_targets:
        params["watch_targets_json"] = json.dumps(watch_targets)
    if node.get("keep_features") is not None:
        params["keep_features"] = bool(node["keep_features"])
    if node.get("conic_type") is not None and int(node["conic_type"]) != 0:
        params["conic_type"] = int(node["conic_type"])
        if node.get("conic_rho") is not None:
            params["conic_rho"] = float(node["conic_rho"])
    if node.get("select_all_edges") is True:
        params["select_all_edges"] = True
        desc = "fillet r=%g on all edges" % float(node["radius"])
    elif resolved_conditions is not None:
        params["edge_conditions_json"] = json.dumps(resolved_conditions)
        desc = "fillet r=%g on edge_conditions %s" % (float(node["radius"]), sorted(resolved_conditions.keys()))
    elif direct_edges is not None:
        params["edges_json"] = json.dumps(direct_edges)
        desc = "fillet r=%g on %d direct edge coord(s)" % (float(node["radius"]), len(direct_edges))
    else:
        idx = sorted(int(i) for i in (edge_indices or []))
        params["edge_indices"] = "[%s]" % ",".join(str(i) for i in idx)
        desc = "fillet r=%g on edges %s" % (float(node["radius"]), idx)
    return [Op("add_edge_feature", params, desc)]


def lower_shell(node, resolved_remove_faces=None):
    """shell -> shell_feature; remove_faces are integer face indices or resolved geometric face anchors."""
    faces = resolved_remove_faces if resolved_remove_faces is not None else (node.get("remove_faces") or [])
    params = {"thickness": float(node["thickness"]),
              "outward": node.get("outward", False) is True,
              "remove_face_indices": json.dumps(faces)}
    return [Op("shell_feature", params,
               "shell t=%g outward=%s remove=%s" %
               (node["thickness"], node.get("outward", False), faces))]


def lower_chamfer(node, edge_indices=None, resolved_conditions=None, direct_edges=None):
    """chamfer -> ONE add_edge_feature(chamfer) over resolved edge_indices, edge_conditions, or select_all_edges."""
    ctype = node.get("chamfer_type", "distance_angle")
    params = {"feature_type": "chamfer",
              "chamfer_type": ctype,
              "radius_or_distance": float(node["distance"])}
    if node.get("propagate_tangent") is not None:
        params["propagate_tangent"] = bool(node["propagate_tangent"])
    if node.get("keep_features") is not None:
        params["keep_features"] = bool(node["keep_features"])
    if node.get("select_all_edges") is True:
        params["select_all_edges"] = True
        target_desc = "all edges"
    elif resolved_conditions is not None:
        params["edge_conditions_json"] = json.dumps(resolved_conditions)
        target_desc = "edge_conditions %s" % sorted(resolved_conditions.keys())
    elif direct_edges is not None:
        params["edges_json"] = json.dumps(direct_edges)
        target_desc = "%d direct edge coord(s)" % len(direct_edges)
    else:
        idx = sorted(int(i) for i in (edge_indices or []))
        params["edge_indices"] = "[%s]" % ",".join(str(i) for i in idx)
        target_desc = "edges %s" % (idx,)
    if node.get("flip") is True:
        params["chamfer_flip"] = True
    if ctype == "distance_distance":
        params["distance2"] = float(node["distance2"])
        note = "chamfer %g×%g on %s" % (float(node["distance"]), float(node["distance2"]), target_desc)
    else:
        angle_rad = float(node.get("angle") or (math.pi / 4.0))
        params["angle"] = round(math.degrees(angle_rad), 6)
        note = "chamfer d=%g @ %.6g rad on %s" % (float(node["distance"]), angle_rad, target_desc)
    return [Op("add_edge_feature", params, note)]


def lower_surface_extrude(node, sketch_name=None):
    """surface_extrude -> surface_feature(feature_type='extrude')."""
    params = {
        "feature_type": "extrude",
        "depth": float(node["depth"]),
    }
    if sketch_name:
        params["sketch_name"] = str(sketch_name)
    if node.get("reversed") is True:
        params["reverse"] = True
    if node.get("mid_plane") is True:
        params["mid_plane"] = True
    if node.get("cap_ends") is True or node.get("cap_end") is True:
        params["cap_ends"] = True
    if isinstance(node.get("draft_angle_deg"), (int, float)) and abs(float(node["draft_angle_deg"])) > 1e-9:
        params["draft_angle_deg"] = float(node["draft_angle_deg"])
        if node.get("draft_outward") is True:
            params["draft_outward"] = True
    dp = node.get("direction_plane")
    if isinstance(dp, str) and dp.strip():
        params["direction_plane"] = _PLANE.get(dp.strip().lower(), dp.strip())
    return [Op("surface_feature", params, "surface_extrude d=%g" % float(node["depth"]))]


def lower_surface_revolve(node, sketch_name=None):
    """surface_revolve -> surface_feature(feature_type='revolve')."""
    angle_rad = float(node.get("angle") if node.get("angle") is not None else 2.0 * math.pi)
    # v0.23.1: Snap 6-decimal truncated 2*pi (6.283185 rad) cleanly to exact 360.0 deg
    # so full-circle revolved surfaces stay closed and Thicken succeeds on SW2024/2026.
    if abs(angle_rad - 2.0 * math.pi) < 1e-5:
        angle_deg = 360.0
    else:
        angle_deg = round(math.degrees(angle_rad), 6)
    ax = node.get("axis") or {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 0.001}
    params = {
        "feature_type": "revolve",
        "angle": angle_deg,
        "axis_x1": float(ax.get("x1", 0.0)),
        "axis_y1": float(ax.get("y1", 0.0)),
        "axis_x2": float(ax.get("x2", 0.0)),
        "axis_y2": float(ax.get("y2", 0.001)),
    }
    if sketch_name:
        params["sketch_name"] = sketch_name
    if node.get("reversed") is True or node.get("reverse") is True:
        params["reverse"] = True
    return [Op("surface_feature", params, "surface_revolve angle=%gdeg" % angle_deg)]


def lower_surface_sweep(node, sketch_name, path_name=None, guide_names=None, path_edge_indices=None):
    """surface_sweep -> surface_feature(feature_type='sweep')."""
    params = {
        "feature_type": "sweep",
    }
    if path_name:
        params["path_sketch"] = path_name
    if path_edge_indices:
        params["path_edge_indices"] = json.dumps(list(path_edge_indices))
    if node.get("circular_profile") is True:
        params["circular_profile"] = True
        params["circular_diameter"] = float(node["circular_diameter"])
    elif sketch_name:
        params["sketch_name"] = sketch_name
    if guide_names:
        params["guide_curves"] = json.dumps(list(guide_names))
    return [Op("surface_feature", params, "surface_sweep profile=%s path=%s" % (sketch_name or "circular", path_name or ("edges%s" % (path_edge_indices,))))]


def lower_surface_loft(node, profile_names, guide_names=None):
    """surface_loft -> surface_feature(feature_type='loft')."""
    params = {
        "feature_type": "loft",
        "profiles": json.dumps(list(profile_names)),
    }
    if guide_names:
        params["guide_curves"] = json.dumps(list(guide_names))
    if node.get("closed") is True:
        params["closed_loft"] = True
    if node.get("maintain_tangency") is True:
        params["maintain_tangency"] = True
    if node.get("start_tangency") is not None:
        params["start_tangency"] = node["start_tangency"]
    if node.get("end_tangency") is not None:
        params["end_tangency"] = node["end_tangency"]
    return [Op("surface_feature", params, "surface_loft profiles=%s" % list(profile_names))]


def lower_surface_planar(node, sketch_name):
    """surface_planar -> surface_feature(feature_type='planar')."""
    params = {
        "feature_type": "planar",
        "sketch_name": sketch_name,
    }
    return [Op("surface_feature", params, "surface_planar sketch=%s" % sketch_name)]


def lower_knit_surface(node, surface_body_names):
    """knit_surface -> surface_finish_feature(operation='knit')."""
    params = {
        "operation": "knit",
        "surface_bodies": json.dumps(list(surface_body_names)),
        "try_to_form_solid": node.get("try_to_form_solid", False) is True,
        "merge_entities": node.get("merge_entities", True) is True,
        "gap_control": node.get("gap_control", False) is True,
    }
    if node.get("knit_tolerance") is not None:
        params["knit_tolerance"] = float(node["knit_tolerance"])
    if node.get("body_anchors"):
        params["body_anchors"] = json.dumps(node["body_anchors"])
    return [Op("surface_finish_feature", params,
               "knit_surface %s solid=%s" % (list(surface_body_names), params["try_to_form_solid"]))]


def lower_thicken(node, surface_body_name):
    """thicken -> surface_finish_feature(operation='thicken')."""
    params = {
        "operation": "thicken",
        "surface_body": surface_body_name,
        "thickness": float(node["thickness"]),
        "side": node.get("side", "side1"),
        "fill_volume": node.get("fill_volume", False) is True,
        "merge_result": node.get("merge_result", True) is True,
    }
    return [Op("surface_finish_feature", params,
               "thicken %s t=%g side=%s" % (surface_body_name, float(node["thickness"]), params["side"]))]


def lower_mirror_body(node, body_names, plane_name=None, body_point_hints=None):
    """mirror_body -> surface_finish_feature(operation='mirror_body')."""
    ops = []
    pl = node.get("plane") or {}
    pframe = pl.get("frame")
    if isinstance(pframe, dict):
        ops.append(Op("add_reference_geometry", {
            "type": "plane",
            "origin_json": json.dumps([float(v) for v in pframe["origin"][:3]]),
            "xdir_json": json.dumps([float(v) for v in pframe["xdir"][:3]]),
            "ydir_json": json.dumps([float(v) for v in pframe["ydir"][:3]]),
        }, "mirror_body: fixed reference plane"))
        plane_name = FROM_PREV_FEATURE
    elif not plane_name:
        datum = pl["datum"]
        base_plane = _PLANE[datum]
        off = float(pl.get("offset") or 0.0)
        if abs(off) > 1e-9:
            ops.append(Op("add_reference_geometry", {
                "type": "plane",
                "ref_plane_name": base_plane,
                "offset": off,
            }, "mirror_body: offset plane %s %+g m" % (base_plane, off)))
            plane_name = FROM_PREV_FEATURE
        else:
            plane_name = base_plane
    params = {
        "operation": "mirror_body",
        "plane": plane_name,
        "bodies": json.dumps(list(body_names)),
        "merge_solids": node.get("merge_solids", False) is True,
        "knit_surfaces": node.get("knit_surfaces", False) is True,
    }
    if body_point_hints and any(body_point_hints):
        params["body_point_hints"] = json.dumps(body_point_hints)
    ops.append(Op("surface_finish_feature", params,
                  "mirror_body %s about %s" % (list(body_names), plane_name)))
    return ops


def lower_combine(node, main_body_name, tool_body_names):
    """combine -> surface_finish_feature(operation='combine')."""
    ctype = node.get("combine_type", "add")
    params = {
        "operation": "combine",
        "combine_type": ctype,
        "main_body": main_body_name,
        "tool_bodies": json.dumps(list(tool_body_names)),
    }
    return [Op("surface_finish_feature", params,
               "combine(%s) main=%s tools=%s" % (ctype, main_body_name, list(tool_body_names)))]


def lower_belt_chain(node, resolved_pulleys):
    """belt_chain -> create_belt_chain (IBeltChainFeatureData)."""
    pulleys_payload = []
    for comp_name, ent_kind, ent_idx, flip in resolved_pulleys:
        pulleys_payload.append({
            "component": comp_name,
            "kind": ent_kind,
            "index": int(ent_idx),
            "flip": bool(flip),
        })
    params = {
        "pulleys_json": json.dumps(pulleys_payload),
        "use_belt_thickness": bool(node.get("use_belt_thickness", False)),
        "driving_length": bool(node.get("driving_length", False)),
        "engage_belt": bool(node.get("engage_belt", True)),
        "create_belt_part": bool(node.get("create_belt_part", False)),
    }
    if node.get("belt_thickness") is not None:
        params["belt_thickness"] = float(node["belt_thickness"])
    if node.get("belt_length") is not None:
        params["belt_length"] = float(node["belt_length"])
    if node.get("preserve_pose") is True:
        params["preserve_pose"] = True
    return [Op("create_belt_chain", params,
               "belt_chain pulleys=%d engage=%s" % (len(pulleys_payload), params["engage_belt"]))]


def lower_surface_offset(node, surface_body_name=None):
    """surface_offset -> surface_feature(feature_type='offset')."""
    params = {
        "feature_type": "offset",
        "distance": float(node["distance"]),
        "reverse": bool(node.get("reversed", False)),
    }
    if surface_body_name:
        params["surface_body"] = surface_body_name
    if node.get("face_indices") is not None:
        params["face_indices"] = json.dumps([int(i) for i in node["face_indices"]])
    odir = node.get("offset_direction")
    if isinstance(odir, (list, tuple)) and len(odir) >= 3:
        params["offset_direction"] = json.dumps([float(v) for v in odir[:3]])
    return [Op("surface_feature", params, "surface_offset d=%g" % params["distance"])]


def lower_surface_extend(node, surface_body_name=None, fallback_surface_body=None, edge_indices=None):
    """surface_extend -> surface_feature(feature_type='extend')."""
    params = {
        "feature_type": "extend",
        "distance": float(node["distance"]),
        "extend_linear": bool(node.get("extend_linear", False)),
    }
    if surface_body_name:
        params["surface_body"] = surface_body_name
    if fallback_surface_body and fallback_surface_body != surface_body_name:
        params["fallback_surface_body"] = fallback_surface_body
    e_idx = edge_indices if edge_indices is not None else node.get("edge_indices")
    if e_idx is not None:
        params["edge_indices"] = json.dumps([int(i) for i in e_idx])
    elif isinstance(node.get("edge_anchors"), list) and node["edge_anchors"]:
        anc0 = node["edge_anchors"][0]
        if isinstance(anc0, dict) and isinstance(anc0.get("near"), list) and len(anc0["near"]) >= 3:
            params["target_point"] = json.dumps([float(v) for v in anc0["near"][:3]])
    return [Op("surface_feature", params, "surface_extend d=%g" % params["distance"])]


def lower_surface_fill(node, boundary_names=None, edge_indices=None, constraint_names=None):
    """surface_fill -> surface_feature(feature_type='fill')."""
    params = {
        "feature_type": "fill",
        "resolution": int(node.get("resolution", 3)),
        "optimize_surface": bool(node.get("optimize_surface", True)),
        "try_to_form_solid": bool(node.get("try_to_form_solid", False)),
        "merge_result": bool(node.get("merge_result", False)),
    }
    if boundary_names:
        params["boundaries"] = json.dumps(list(boundary_names))
    if edge_indices is not None:
        params["edge_indices"] = json.dumps([int(i) for i in edge_indices])
    elif node.get("edge_indices") is not None:
        params["edge_indices"] = json.dumps([int(i) for i in node["edge_indices"]])
    if constraint_names:
        params["constraint_curves"] = json.dumps(list(constraint_names))
    return [Op("surface_feature", params, "surface_fill")]


def lower_surface_boundary(node, profile_names, dir2_names=None, profile_edge_indices=None, dir2_edge_indices=None, dir1_sequence=None):
    """surface_boundary -> surface_feature(feature_type='boundary')."""
    params = {
        "feature_type": "boundary",
        "wants_solid": bool(node.get("wants_solid", False)),
        "merge_body": bool(node.get("merge_body", True)),
    }
    if profile_names:
        params["profiles"] = json.dumps(list(profile_names))
    if dir1_sequence:
        params["dir1_sequence"] = json.dumps(list(dir1_sequence))
    if dir2_names:
        params["direction2_curves"] = json.dumps(list(dir2_names))
    if profile_edge_indices:
        params["profile_edge_indices"] = json.dumps([int(i) for i in profile_edge_indices])
        if node.get("profile_edges_first") is True:
            params["profile_edges_first"] = True
    if dir2_edge_indices:
        params["dir2_edge_indices"] = json.dumps([int(i) for i in dir2_edge_indices])
    if node.get("start_tangency") is not None:
        params["start_tangency"] = str(node["start_tangency"])
    if node.get("end_tangency") is not None:
        params["end_tangency"] = str(node["end_tangency"])
    if node.get("start_tangent_length") is not None:
        params["start_tangent_length"] = float(node["start_tangent_length"])
    if node.get("end_tangent_length") is not None:
        params["end_tangent_length"] = float(node["end_tangent_length"])
    if node.get("start_draft_angle_deg") is not None:
        params["start_draft_angle_deg"] = float(node["start_draft_angle_deg"])
    if node.get("end_draft_angle_deg") is not None:
        params["end_draft_angle_deg"] = float(node["end_draft_angle_deg"])
    total_d1 = len(profile_names or []) + len(profile_edge_indices or [])
    return [Op("surface_feature", params, "surface_boundary profiles=%d" % total_d1)]


def lower_projected_curve(node, sketch_names=None, sketch_name=None, surface_body_name=None):
    """projected_curve -> surface_feature(feature_type='projected_curve')."""
    params = {
        "feature_type": "projected_curve",
        "reverse": bool(node.get("reversed", False)),
    }
    if sketch_names:
        params["sketches"] = json.dumps(list(sketch_names))
    if sketch_name:
        params["sketch_name"] = sketch_name
    if surface_body_name:
        params["surface_body"] = surface_body_name
    if node.get("face_indices") is not None:
        params["face_indices"] = json.dumps([int(i) for i in node["face_indices"]])
    return [Op("surface_feature", params, "projected_curve")]


def lower_intersection_curve(node, surface_body_names=None, plane_names=None):
    """intersection_curve -> surface_feature(feature_type='intersection_curve')."""
    params = {
        "feature_type": "intersection_curve",
    }
    if surface_body_names:
        params["surface_bodies"] = json.dumps(list(surface_body_names))
    if plane_names:
        params["planes"] = json.dumps(list(plane_names))
    if node.get("face_indices") is not None:
        params["face_indices"] = json.dumps([int(i) for i in node["face_indices"]])
    return [Op("surface_feature", params, "intersection_curve")]


def lower_delete_face(node):
    """delete_face -> surface_finish_feature(operation='delete_face')."""
    params = {
        "operation": "delete_face",
        "face_indices": json.dumps([int(i) for i in node["face_indices"]]),
        "option": node.get("option", "delete"),
    }
    return [Op("surface_finish_feature", params, "delete_face(%s)" % params["option"])]


def lower_surface_cut(node, surface_body_name):
    """surface_cut -> surface_finish_feature(operation='surface_cut').
    SW-02 (CrossCAD-IR v1.2, live-calibrated on SW2024 SP4): InsertCutSurface(flip=False) cuts the
    -normal side, so canonical `side` ('positive'|'negative') maps to flip = (side == 'positive')
    (default 'positive' -> flip=True). Preserves Layer 0 boolean `flip` when `side` is absent."""
    if node.get("side") is not None:
        flip = (str(node["side"]).strip().lower() == "positive")
    else:
        flip = bool(node.get("flip", False))
    params = {
        "operation": "surface_cut",
        "surface_body": surface_body_name,
        "flip": flip,
        "keep_piece_index": int(node.get("keep_piece_index", 0)),
    }
    return [Op("surface_finish_feature", params, "surface_cut %s flip=%s" % (surface_body_name, params["flip"]))]


def lower_split_line(node, sketch_name=None, plane_name=None, split_tools=None):
    """split_line -> surface_finish_feature(operation='split_line', split_type='projection'|'silhouette'|'intersection')."""
    st = str(node.get("split_type", "projection"))
    params = {
        "operation": "split_line",
        "split_type": st,
        "face_indices": json.dumps([int(i) for i in node["face_indices"]]),
        "single_direction": bool(node.get("single_direction", False)),
        "flip_direction": bool(node.get("flip_direction", False)),
    }
    if sketch_name:
        params["sketch_name"] = sketch_name
    if plane_name:
        params["plane"] = plane_name
    if split_tools:
        params["split_tools"] = json.dumps(list(split_tools))
    return [Op("surface_finish_feature", params, "split_line(%s)" % st)]


def lower_move_face(node):
    """move_face -> surface_finish_feature(operation='move_face')."""
    mt = node.get("move_type", "offset")
    params = {
        "operation": "move_face",
        "move_type": mt,
        "face_indices": json.dumps([int(i) for i in node["face_indices"]]),
        "reverse": bool(node.get("reversed", False)),
    }
    if node.get("distance") is not None:
        params["distance"] = float(node["distance"])
    if node.get("angle") is not None:
        params["angle_deg"] = math.degrees(float(node["angle"]))
    tr = node.get("translate")
    if isinstance(tr, list) and len(tr) == 3:
        params["translate_x"] = float(tr[0])
        params["translate_y"] = float(tr[1])
        params["translate_z"] = float(tr[2])
    ro = node.get("rot_origin")
    if isinstance(ro, list) and len(ro) == 3:
        params["rot_origin_x"] = float(ro[0])
        params["rot_origin_y"] = float(ro[1])
        params["rot_origin_z"] = float(ro[2])
    ra = node.get("rot_angles")
    if isinstance(ra, list) and len(ra) == 3:
        params["rot_x_deg"] = math.degrees(float(ra[0]))
        params["rot_y_deg"] = math.degrees(float(ra[1]))
        params["rot_z_deg"] = math.degrees(float(ra[2]))
    return [Op("surface_finish_feature", params, "move_face(%s)" % mt)]


def lower_var_fillet(node):
    """var_fillet -> surface_finish_feature(operation='var_fillet').
    SW-02 (CrossCAD-IR v1.2 Option A): accepts Layer 0 `radii` or Layer 1 `control_points` /
    `start_radius`+`end_radius`. Emits `control_points` + `canonical_endpoint_order=True` for
    Layer 1 forms so C# projects curved/multi-point edges directly without Python double-flip;
    also retains `radii` for backward compatibility with existing tests and older executors."""
    cp_payload = None
    canonical_order = False
    if isinstance(node.get("radii"), list):
        radii_vals = [float(r) for r in node["radii"]]
    elif node.get("start_radius") is not None and node.get("end_radius") is not None:
        sr = float(node["start_radius"])
        er = float(node["end_radius"])
        cp_payload = [{"ratio": 0.0, "radius": sr}, {"ratio": 1.0, "radius": er}]
        canonical_order = True
        radii_vals = [sr, er]
        if node.get("_reverse_radii") is True:
            radii_vals.reverse()
    elif isinstance(node.get("control_points"), list):
        raw_cps = list(node["control_points"])
        cp_payload = []
        for cp in raw_cps:
            if not isinstance(cp, dict):
                continue
            item = {"radius": float(cp["radius"])}
            if cp.get("ratio") is not None:
                item["ratio"] = float(cp["ratio"])
            if cp.get("point") is not None:
                item["point"] = [float(c) for c in cp["point"]]
            cp_payload.append(item)
        canonical_order = len(cp_payload) >= 2
        cps = list(raw_cps)
        if all(isinstance(cp, dict) and cp.get("ratio") is not None for cp in cps):
            cps.sort(key=lambda cp: float(cp["ratio"]))
        radii_vals = [float(cp["radius"]) for cp in cps]
        if node.get("_reverse_radii") is True:
            radii_vals.reverse()
    else:
        radii_vals = []
    params = {
        "operation": "var_fillet",
        "edge_indices": json.dumps([int(i) for i in node["edge_indices"]]),
        "radii": json.dumps(radii_vals),
        "propagate_tangent": bool(node.get("propagate_tangent", True)),
    }
    if cp_payload is not None and len(cp_payload) >= 2:
        params["control_points"] = json.dumps(cp_payload)
        params["canonical_endpoint_order"] = canonical_order
    return [Op("surface_finish_feature", params, "var_fillet radii=%s" % radii_vals)]


def lower_ruled_surface(node, surface_body_name=None):
    """ruled_surface -> surface_feature(feature_type='ruled_surface')."""
    params = {
        "feature_type": "ruled_surface",
        "ruled_type": str(node.get("ruled_type", "normal")),
        "distance": float(node["distance"]),
        "reverse": bool(node.get("reversed", False)),
        "flip_pull": bool(node.get("flip_pull", False)),
        "trim_and_knit": bool(node.get("trim_and_knit", False)),
        "connect_surface": bool(node.get("connect_surface", True)),
        "angle_deg": float(node.get("angle_deg", 0.0)),
    }
    if surface_body_name:
        params["surface_body"] = surface_body_name
    if node.get("edge_indices") is not None:
        params["edge_indices"] = json.dumps([int(i) for i in node["edge_indices"]])
    return [Op("surface_feature", params, "ruled_surface(%s) d=%g" % (params["ruled_type"], params["distance"]))]


def lower_dome(node):
    """dome -> surface_finish_feature(operation='dome')."""
    params = {
        "operation": "dome",
        "face_indices": json.dumps([int(i) for i in node["face_indices"]]),
        "distance": float(node["height"]),
        "reverse": bool(node.get("reversed", False)),
        "elliptical": bool(node.get("elliptical", False)),
    }
    return [Op("surface_finish_feature", params, "dome h=%g" % params["distance"])]


def lower_delete_body(node, body_names):
    """delete_body -> surface_finish_feature(operation='delete_body')."""
    params = {
        "operation": "delete_body",
        "bodies": json.dumps(list(body_names)),
        "keep_bodies": bool(node.get("keep_bodies", False)),
    }
    if node.get("body_anchors"):
        params["body_anchors"] = json.dumps(node["body_anchors"])
    return [Op("surface_finish_feature", params, "delete_body(%d)" % len(body_names))]


def lower_split_body(node, tool_names):
    """v0.25.0: split_body -> surface_finish_feature(operation='split_body')."""
    resolved = [_PLANE.get(str(t).lower(), str(t)) for t in tool_names]
    params = {
        "operation": "split_body",
        "tool_names": json.dumps(resolved),
        "consume_cut_bodies": bool(node.get("consume_cut_bodies", False)),
    }
    return [Op("surface_finish_feature", params, "split_body(tools=%d)" % len(resolved))]


def lower_untrim_surface(node, surface_name=None, face_indices=None):
    """v0.25.0: untrim_surface -> surface_finish_feature(operation='untrim_surface')."""
    params = {
        "operation": "untrim_surface",
        "distance": float(node.get("distance") or 0.0),
        "merge_result": node.get("merge_result", True) is not False,
    }
    if face_indices is not None:
        params["face_indices"] = json.dumps([int(i) for i in face_indices])
    elif node.get("face_indices") is not None:
        params["face_indices"] = json.dumps([int(i) for i in node["face_indices"]])
    if surface_name:
        params["surface_body"] = surface_name
    return [Op("surface_finish_feature", params, "untrim_surface")]


def lower_draft(node, face_indices=None):
    """v0.25.0: draft -> surface_finish_feature(operation='draft')."""
    raw_plane = str(node["plane"]).strip()
    plane_name = _PLANE.get(raw_plane.lower(), raw_plane)
    fidx = face_indices if face_indices is not None else node.get("face_indices", [])
    params = {
        "operation": "draft",
        "plane": plane_name,
        "face_indices": json.dumps([int(i) for i in fidx]),
        "angle_deg": float(node["angle_deg"]),
        "reverse": bool(node.get("reverse", False)),
    }
    return [Op("surface_finish_feature", params, "draft(%.3gdeg, %d faces)" % (float(node["angle_deg"]), len(fidx)))]
