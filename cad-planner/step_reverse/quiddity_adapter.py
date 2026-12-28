"""Phase 2 STEP reverse adapter for quiddity (0.7.x) + brep_25d fusion pipeline.

Bridges quiddity's Rust B-Rep feature recognition (turned_bodies, turned_steps,
bores, fillets, fillet_groups, chamfers, holes, face_accounting) into:
  1. Unified Observation / Hypothesis records (`step_reverse.report`).
  2. Native SolidWorks Feature Graph IR (`revolve` for turned bodies, `fillet`
     and `chamfer` modifier nodes with metric edge anchors).
  3. Fusion pipeline combining `brep_25d` prismatic skeletons with `quiddity`
     turned-body revolves and fillet/chamfer modifiers.
"""

from __future__ import annotations

import copy
import math
import os
from typing import Any, Dict, List, Optional, Tuple

from .report import Hypothesis, Observation

try:
    import quiddity as _quiddity
except ImportError:  # pragma: no cover - optional dependency
    _quiddity = None


def is_quiddity_available() -> bool:
    return _quiddity is not None


def quiddity_version() -> Optional[str]:
    if _quiddity is None:
        return None
    return getattr(_quiddity, "__version__", "unknown")


def _mm_to_m(v: float) -> float:
    return round(float(v) / 1000.0, 9)


def _pt_mm_to_m(pt: List[float]) -> List[float]:
    return [_mm_to_m(pt[0]), _mm_to_m(pt[1]), _mm_to_m(pt[2])]


def _normalize_axis_label(ax: Any) -> Optional[str]:
    if isinstance(ax, str):
        low = ax.strip().lower()
        if low in ("x", "y", "z"):
            return low
    if isinstance(ax, (list, tuple)) and len(ax) >= 3:
        ax_abs = [abs(float(ax[0])), abs(float(ax[1])), abs(float(ax[2]))]
        m = max(ax_abs)
        if m > 0.99:
            return ("x", "y", "z")[ax_abs.index(m)]
    return None


def _build_turned_revolve_nodes(
    turned_body: Dict[str, Any],
    turned_steps: List[Dict[str, Any]],
    node_prefix: str = "q",
    merge_result: bool = True,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Synthesize a closed 2D sketch + revolve IR pair from a quiddity turned_body + turned_steps.

    Returns (nodes, warnings). Coordinates are converted from quiddity mm -> IR meters.
    """
    warnings: List[str] = []
    axis_label = _normalize_axis_label(turned_body.get("axis"))
    if axis_label not in ("x", "y", "z"):
        return [], [f"unsupported turned_body axis: {turned_body.get('axis')!r}"]

    ax_i = ("x", "y", "z").index(axis_label)
    axis_pt = turned_body.get("axis_point") or [0.0, 0.0, 0.0]
    body_key = turned_body.get("body_key")
    # Match turned_steps belonging to this body (or all matching axis if single body)
    steps = [
        s for s in turned_steps
        if _normalize_axis_label(s.get("axis")) == axis_label
        and (body_key is None or (s.get("profile") or {}).get("body_key") == body_key)
    ]
    if not steps and body_key is None:
        steps = [s for s in turned_steps if _normalize_axis_label(s.get("axis")) == axis_label]
    if not steps:
        # Fallback: single cylinder from od + length centered at axis_point
        od = float(turned_body.get("od") or 0.0)
        length = float(turned_body.get("length") or 0.0)
        if od <= 0 or length <= 0:
            return [], ["turned_body has neither turned_steps nor positive od/length"]
        c = float(axis_pt[ax_i])
        steps = [{"lo": c - length / 2.0, "hi": c + length / 2.0, "diameter": od}]

    # Shift step axial coordinates by step/profile origin when quiddity reports local bounds
    shifted_steps: List[Dict[str, Any]] = []
    for s in steps:
        s_copy = dict(s)
        step_orig = s.get("origin") or ((s.get("profile") or {}).get("axis_origin"))
        shift = float(step_orig[ax_i]) if (isinstance(step_orig, list) and len(step_orig) >= 3) else 0.0
        s_copy["lo"] = float(s["lo"]) + shift
        s_copy["hi"] = float(s["hi"]) + shift
        shifted_steps.append(s_copy)

    # Sort outer steps by axial coordinate ascending
    steps_sorted = sorted(shifted_steps, key=lambda s: (float(s["lo"]), float(s["hi"])))
    lo_all = min(float(s["lo"]) for s in steps_sorted)
    hi_all = max(float(s["hi"]) for s in steps_sorted)

    # Determine inner bore radius along full span (if uniform through-bore exists)
    bores = turned_body.get("bores") or []
    bore_r = 0.0
    if len(bores) == 1:
        b0 = bores[0]
        b_diam = float(b0.get("diameter") or 0.0)
        b_span = b0.get("span") or []
        if b_diam > 0 and len(b_span) == 2:
            span_len = abs(float(b_span[1]) - float(b_span[0]))
            if abs(span_len - (hi_all - lo_all)) <= 0.25:  # within 0.25 mm of full length
                bore_r = b_diam / 2.0
            else:
                warnings.append("blind/partial bore detected; left for secondary hole cut")
    elif len(bores) > 1:
        warnings.append(f"{len(bores)} stepped bores detected; only uniform through-bore embedded in revolve")

    # Build closed 2D (axial_mm, radius_mm) polyline:
    # Start at (lo_all, bore_r) -> climb outer staircase -> end at (hi_all, bore_r) -> close to (lo_all, bore_r)
    pts_ar: List[Tuple[float, float]] = [(lo_all, bore_r)]
    for st in steps_sorted:
        lo_s = float(st["lo"])
        hi_s = float(st["hi"])
        r_s = float(st["diameter"]) / 2.0
        if r_s <= bore_r + 1e-6:
            continue
        if abs(pts_ar[-1][0] - lo_s) > 1e-6 or abs(pts_ar[-1][1] - r_s) > 1e-6:
            pts_ar.append((lo_s, r_s))
        pts_ar.append((hi_s, r_s))
    pts_ar.append((hi_all, bore_r))

    # Deduplicate consecutive identical points
    clean_ar: List[Tuple[float, float]] = []
    for p in pts_ar:
        if not clean_ar or abs(p[0] - clean_ar[-1][0]) > 1e-6 or abs(p[1] - clean_ar[-1][1]) > 1e-6:
            clean_ar.append(p)
    if len(clean_ar) < 3:
        return [], ["degenerate turned_body profile (< 3 vertices)"]

    # Map (axial_mm, radius_mm) -> canonical sketch plane (datum, offset, (u_m, v_m), axis_line)
    # Front plane: xdir=[1,0,0], ydir=[0,1,0], normal=[0,0,1]
    # Top plane:   xdir=[1,0,0], ydir=[0,0,-1], normal=[0,1,0]
    ax_x, ax_y, ax_z = float(axis_pt[0]), float(axis_pt[1]), float(axis_pt[2])
    if axis_label == "y":
        datum = "front"
        offset_m = _mm_to_m(ax_z)
        sk_frame = {"origin": [0.0, 0.0, offset_m], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
        u_off = ax_x

        def to_uv(a_mm: float, r_mm: float) -> Tuple[float, float]:
            return (_mm_to_m(u_off + r_mm), _mm_to_m(a_mm))

        axis_seg = {
            "kind": "line",
            "x1": _mm_to_m(u_off),
            "y1": _mm_to_m(lo_all),
            "x2": _mm_to_m(u_off),
            "y2": _mm_to_m(hi_all),
            "construction": True,
        }
    elif axis_label == "x":
        datum = "front"
        offset_m = _mm_to_m(ax_z)
        sk_frame = {"origin": [0.0, 0.0, offset_m], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]}
        v_off = ax_y

        def to_uv(a_mm: float, r_mm: float) -> Tuple[float, float]:
            return (_mm_to_m(a_mm), _mm_to_m(v_off + r_mm))

        axis_seg = {
            "kind": "line",
            "x1": _mm_to_m(lo_all),
            "y1": _mm_to_m(v_off),
            "x2": _mm_to_m(hi_all),
            "y2": _mm_to_m(v_off),
            "construction": True,
        }
    else:  # axis == "z" -> Top plane (u=x, v=-z)
        datum = "top"
        offset_m = _mm_to_m(ax_y)
        sk_frame = {"origin": [0.0, offset_m, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]}
        u_off = ax_x

        def to_uv(a_mm: float, r_mm: float) -> Tuple[float, float]:
            return (_mm_to_m(u_off + r_mm), _mm_to_m(-a_mm))

        axis_seg = {
            "kind": "line",
            "x1": _mm_to_m(u_off),
            "y1": _mm_to_m(-lo_all),
            "x2": _mm_to_m(u_off),
            "y2": _mm_to_m(-hi_all),
            "construction": True,
        }

    uv_pts = [to_uv(a, r) for a, r in clean_ar]
    profile: List[Dict[str, Any]] = [axis_seg]
    n_pts = len(uv_pts)
    for i in range(n_pts):
        p1 = uv_pts[i]
        p2 = uv_pts[(i + 1) % n_pts]
        if abs(p1[0] - p2[0]) < 1e-9 and abs(p1[1] - p2[1]) < 1e-9:
            continue
        profile.append({"kind": "line", "x1": p1[0], "y1": p1[1], "x2": p2[0], "y2": p2[1]})

    sk_ref: Dict[str, Any] = {"datum": datum}
    if abs(offset_m) > 1e-7:
        sk_ref["offset"] = offset_m
        sk_ref["prefer_plane"] = True

    sk_id = f"{node_prefix}_sk_rev"
    rev_id = f"{node_prefix}_rev"
    rev_node: Dict[str, Any] = {
        "id": rev_id,
        "type": "revolve",
        "sketch": sk_id,
        "operation": "boss",
        "angle": round(2.0 * math.pi, 12),
        "axis": {
            "x1": axis_seg["x1"],
            "y1": axis_seg["y1"],
            "x2": axis_seg["x2"],
            "y2": axis_seg["y2"],
        },
    }
    if not merge_result:
        rev_node["merge_result"] = False
    nodes = [
        {
            "id": sk_id,
            "type": "sketch",
            "ref": sk_ref,
            "frame": sk_frame,
            "profile": profile,
        },
        rev_node,
    ]
    return nodes, warnings


def _extract_fillet_chamfer_nodes(
    rec: Dict[str, Any],
    start_idx: int = 1,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Extract IR `fillet` and `chamfer` modifier nodes from a quiddity recognition dict."""
    fillet_nodes: List[Dict[str, Any]] = []
    chamfer_nodes: List[Dict[str, Any]] = []

    fillets = rec.get("fillets") or []
    fillet_groups = rec.get("fillet_groups") or []

    # Group fillets by fillet_groups when available, else group by rounded radius
    used_fillet_indices = set()
    f_counter = start_idx
    for grp in fillet_groups:
        rad_mm = float(grp.get("radius") or 0.0)
        if rad_mm <= 0:
            continue
        rad_m = _mm_to_m(rad_mm)
        # Collect all fillets whose chains intersect grp.chains (or faces intersect grp.faces)
        grp_faces = set(grp.get("faces") or [])
        anchors: List[Dict[str, Any]] = []
        for idx, fl in enumerate(fillets):
            if idx in used_fillet_indices:
                continue
            fl_faces = set(fl.get("faces") or [])
            if grp_faces and not (fl_faces & grp_faces):
                continue
            at = fl.get("at")
            if isinstance(at, list) and len(at) == 3:
                anc: Dict[str, Any] = {
                    "near": _pt_mm_to_m(at),
                    "snap_tol": round(max(rad_m * 0.75, 0.002), 6),
                    "hint": f"quiddity fillet R={rad_mm:.3g}mm ({fl.get('side', 'convex')})",
                }
                # v0.21.0 (P1-2): Always attach a geometric discriminator whenever snap_tol is set
                # so pycompiler/resolver.py activates geometric_snap instead of ignoring snap_tol.
                if fl.get("turned") is True:
                    anc["kind"] = "circle"
                else:
                    anc["kind"] = "line"
                anchors.append(anc)
                used_fillet_indices.add(idx)
        if anchors:
            fillet_nodes.append({
                "id": f"qf{f_counter}",
                "type": "fillet",
                "radius": rad_m,
                "edges": anchors,
            })
            f_counter += 1

    # Any ungrouped fillets
    for idx, fl in enumerate(fillets):
        if idx in used_fillet_indices:
            continue
        rad_mm = float(fl.get("radius") or 0.0)
        at = fl.get("at")
        if rad_mm <= 0 or not (isinstance(at, list) and len(at) == 3):
            continue
        rad_m = _mm_to_m(rad_mm)
        anc_u: Dict[str, Any] = {
            "near": _pt_mm_to_m(at),
            "snap_tol": round(max(rad_m * 0.75, 0.002), 6),
            "hint": f"quiddity fillet R={rad_mm:.3g}mm ({fl.get('side', 'convex')})",
        }
        if fl.get("turned") is True:
            anc_u["kind"] = "circle"
        else:
            anc_u["kind"] = "line"
        fillet_nodes.append({
            "id": f"qf{f_counter}",
            "type": "fillet",
            "radius": rad_m,
            "edges": [anc_u],
        })
        f_counter += 1

    chamfers = rec.get("chamfers") or []
    c_counter = start_idx
    for ch in chamfers:
        leg1 = float(ch.get("leg1") or 0.0)
        leg2 = float(ch.get("leg2") or leg1)
        angle_deg = float(ch.get("angle") or 45.0)
        # Prefer exact pre-chamfer sharp edge midpoint `corner`, fallback to chamfer face point `at`
        pt = ch.get("corner") or ch.get("at")
        if leg1 <= 0 or not (isinstance(pt, list) and len(pt) == 3):
            continue
        d1_m = _mm_to_m(leg1)
        d2_m = _mm_to_m(leg2)
        used_corner = ch.get("corner") is not None
        anchor: Dict[str, Any] = {
            "near": _pt_mm_to_m(pt),
            "hint": f"quiddity chamfer {leg1:.3g}x{angle_deg:.3g}deg",
        }
        if not used_corner:
            anchor["snap_tol"] = round(max(d1_m * 1.2, 0.002), 6)
            anchor["kind"] = "circle" if ch.get("turned") is True else "line"
        if abs(d1_m - d2_m) <= 1e-7:
            chamfer_nodes.append({
                "id": f"qch{c_counter}",
                "type": "chamfer",
                "chamfer_type": "distance_angle",
                "distance": d1_m,
                "angle": round(math.radians(angle_deg), 9),
                "edges": [anchor],
            })
        else:
            chamfer_nodes.append({
                "id": f"qch{c_counter}",
                "type": "chamfer",
                "chamfer_type": "distance_distance",
                "distance": d1_m,
                "distance2": d2_m,
                "edges": [anchor],
            })
        c_counter += 1

    return fillet_nodes, chamfer_nodes


def _extract_outer_bbox_mm(rec: Dict[str, Any]) -> Optional[List[float]]:
    """Extract [xmin, ymin, zmin, xmax, ymax, zmax] in mm from body_key or axis-aligned planar faces."""
    for key in ("plates", "slots", "pockets", "step_levels", "risers", "turned_bodies"):
        items = rec.get(key) or []
        for it in items:
            bk = it.get("body_key")
            if isinstance(bk, list) and len(bk) >= 6:
                return [float(bk[i]) for i in range(6)]
    faces = ((rec.get("fingerprints") or {}).get("faces")) or []
    mins = [None, None, None]
    maxs = [None, None, None]
    for f in faces:
        if f.get("surface") != "plane":
            continue
        n = f.get("normal")
        sup = f.get("support")
        if not (isinstance(n, list) and len(n) >= 3 and isinstance(sup, list) and len(sup) >= 3):
            continue
        for ax_i in range(3):
            if abs(float(n[ax_i])) > 0.999:
                val = float(sup[ax_i])
                if float(n[ax_i]) < 0:
                    mins[ax_i] = val if mins[ax_i] is None else min(mins[ax_i], val)
                else:
                    maxs[ax_i] = val if maxs[ax_i] is None else max(maxs[ax_i], val)
    if all(v is not None for v in mins) and all(v is not None for v in maxs):
        return [float(mins[0]), float(mins[1]), float(mins[2]), float(maxs[0]), float(maxs[1]), float(maxs[2])]
    return None


def _is_hole_covered_by_bores(h: Dict[str, Any], turned_bodies: List[Dict[str, Any]]) -> bool:
    """Return True if circular hole `h` is already embedded as a uniform bore of a turned_body."""
    h_ax = _normalize_axis_label(h.get("axis"))
    h_loc = h.get("location")
    h_d = float(h.get("diameter") or 0.0)
    if h_ax not in ("x", "y", "z") or not (isinstance(h_loc, list) and len(h_loc) >= 3) or h_d <= 0:
        return False
    ax_i = ("x", "y", "z").index(h_ax)
    for tb in turned_bodies:
        if _normalize_axis_label(tb.get("axis")) != h_ax:
            continue
        tb_pt = tb.get("axis_point")
        if not (isinstance(tb_pt, list) and len(tb_pt) >= 3):
            continue
        trans_d2 = sum(
            (float(h_loc[j]) - float(tb_pt[j])) ** 2
            for j in range(3) if j != ax_i
        )
        if trans_d2 > 0.25:  # > 0.5 mm transverse offset
            continue
        for bore in tb.get("bores") or []:
            if abs(float(bore.get("diameter") or 0.0) - h_d) <= 0.5:
                return True
    return False


def _detect_coaxial_countersinks(
    rec: Dict[str, Any],
    h: Dict[str, Any],
    bbox_mm: Optional[List[float]] = None,
) -> List[Dict[str, Any]]:
    """Detect coaxial conical countersink rims from fingerprints.faces for a circular hole."""
    ax_vec = h.get("axis")
    loc = h.get("location")
    diam = float(h.get("diameter") or 0.0)
    if not (isinstance(ax_vec, list) and len(ax_vec) >= 3 and isinstance(loc, list) and len(loc) >= 3 and diam > 0):
        return []
    ax_label = _normalize_axis_label(ax_vec)
    if ax_label not in ("x", "y", "z"):
        return []
    ax_i = ("x", "y", "z").index(ax_label)
    h_ax_n = math.sqrt(sum(float(c) * float(c) for c in ax_vec)) or 1.0
    h_dir = [float(c) / h_ax_n for c in ax_vec]
    h_loc = [float(loc[0]), float(loc[1]), float(loc[2])]

    faces = ((rec.get("fingerprints") or {}).get("faces")) or []
    seen_cones = set()
    out: List[Dict[str, Any]] = []
    for f in faces:
        if f.get("surface") != "cone":
            continue
        f_ax = f.get("axis")
        sup = f.get("support")
        cen = f.get("centroid")
        params = f.get("parameters") or {}
        semi_deg = float(params.get("semi_angle") or 0.0)
        if not (5.0 < semi_deg < 85.0):
            continue
        if not (isinstance(f_ax, list) and len(f_ax) >= 3 and isinstance(sup, list) and len(sup) >= 3):
            continue
        f_n = math.sqrt(sum(float(c) * float(c) for c in f_ax)) or 1.0
        dot = abs(sum(h_dir[j] * (float(f_ax[j]) / f_n) for j in range(3)))
        if dot < 0.99:
            continue
        trans_d2 = sum((float(sup[j]) - h_loc[j]) ** 2 for j in range(3) if j != ax_i)
        if trans_d2 > 0.09:  # > 0.3 mm coaxial tolerance
            continue
        c_ax_val = float(cen[ax_i]) if (isinstance(cen, list) and len(cen) >= 3) else float(sup[ax_i])
        dedup_key = (round(c_ax_val, 2), round(semi_deg, 2))
        if dedup_key in seen_cones:
            continue
        seen_cones.add(dedup_key)

        leg_mm = 0.0
        z_face = None
        if bbox_mm and len(bbox_mm) >= 6:
            lo_b, hi_b = float(bbox_mm[ax_i]), float(bbox_mm[ax_i + 3])
            cand = hi_b if c_ax_val >= h_loc[ax_i] else lo_b
            d_cand = abs(cand - h_loc[ax_i])
            if 0.05 < d_cand < 2.5 * diam:
                z_face = cand
                leg_mm = d_cand
        if z_face is None:
            continue
        # Verify rim point directly on the circular hole entry rim for dist ~ 0.0 m
        rim_mm = list(h_loc)
        rim_mm[ax_i] = z_face
        rad_idx = 0 if ax_i != 0 else 1
        rim_mm[rad_idx] = rim_mm[rad_idx] + diam / 2.0
        out.append({
            "rim_pt_m": _pt_mm_to_m(rim_mm),
            "leg_mm": leg_mm,
            "chamfer_angle_deg": 90.0 - semi_deg,
            "hole_diam_mm": diam,
        })
    return out


def _build_hole_cut_nodes(
    rec: Dict[str, Any],
    start_seq: int,
    chamfer_nodes: List[Dict[str, Any]],
    *,
    bbox_mm: Optional[List[float]] = None,
    skip_turned_bodies: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], int, List[str]]:
    """Synthesize circular hole cuts (+ cbore / csink) from quiddity recognition dict."""
    _DATUM_FRAMES = {
        "front": ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
        "top":   ([1.0, 0.0, 0.0], [0.0, 0.0, -1.0]),
        "right": ([0.0, 0.0, -1.0], [0.0, 1.0, 0.0]),
    }
    nodes: List[Dict[str, Any]] = []
    warnings: List[str] = []
    seq = start_seq
    seen_holes = set()
    eff_bbox = bbox_mm if bbox_mm is not None else _extract_outer_bbox_mm(rec)
    for h in rec.get("holes") or []:
        if skip_turned_bodies and _is_hole_covered_by_bores(h, skip_turned_bodies):
            continue
        ax_vec = h.get("axis")
        loc = h.get("location")
        diam = float(h.get("diameter") or 0.0)
        depth = float(h.get("depth") or 0.0)
        if not (isinstance(ax_vec, list) and len(ax_vec) >= 3 and isinstance(loc, list) and len(loc) >= 3 and diam > 0):
            continue
        ax_label = _normalize_axis_label(ax_vec)
        lx, ly, lz = float(loc[0]), float(loc[1]), float(loc[2])
        is_through = str(h.get("bottom") or "").lower() == "through"
        if ax_label == "z":
            datum = "front"
            u_m, v_m = _mm_to_m(lx), _mm_to_m(ly)
            off_m = _mm_to_m(lz)
            ax_sign = 1.0 if float(ax_vec[2]) >= 0 else -1.0
        elif ax_label == "y":
            datum = "top"
            u_m, v_m = _mm_to_m(lx), _mm_to_m(-lz)
            off_m = _mm_to_m(ly)
            ax_sign = 1.0 if float(ax_vec[1]) >= 0 else -1.0
        elif ax_label == "x":
            datum = "right"
            u_m, v_m = _mm_to_m(-lz), _mm_to_m(ly)
            off_m = _mm_to_m(lx)
            ax_sign = 1.0 if float(ax_vec[0]) >= 0 else -1.0
        else:
            warnings.append(f"skipping non-axis-aligned hole axis={ax_vec}")
            continue

        diam_m = _mm_to_m(diam)
        dedup_key = (
            datum,
            round(u_m, 4),
            round(v_m, 4),
            round(diam_m, 4),
            is_through,
            0.0 if is_through else round(off_m, 4),
        )
        if dedup_key in seen_holes:
            continue
        seen_holes.add(dedup_key)

        sk_ref: Dict[str, Any] = {"datum": datum, "prefer_plane": True}
        origin_3d = [0.0, 0.0, 0.0]
        if is_through:
            pass
        elif abs(off_m) > 1e-7:
            sk_ref["offset"] = off_m
            if datum == "front":
                origin_3d = [0.0, 0.0, off_m]
            elif datum == "top":
                origin_3d = [0.0, off_m, 0.0]
            elif datum == "right":
                origin_3d = [off_m, 0.0, 0.0]
        xdir, ydir = _DATUM_FRAMES[datum]
        nodes.append({
            "id": f"qsk{seq}", "type": "sketch",
            "ref": sk_ref,
            "frame": {"origin": origin_3d, "xdir": xdir, "ydir": ydir},
            "profile": [{"kind": "circle", "cx": u_m, "cy": v_m, "diameter": diam_m}],
        })
        h_cut: Dict[str, Any] = {
            "id": f"qc{seq}", "type": "extrude", "sketch": f"qsk{seq}",
            "operation": "cut",
            "end": "through_all_both" if is_through else "blind",
        }
        if not is_through:
            h_cut["depth"] = _mm_to_m(depth)
            if ax_sign < 0:
                h_cut["reversed"] = True
        nodes.append(h_cut)
        seq += 1

        # Counterbore (cbore) stepped cut support
        cbore = h.get("cbore")
        if isinstance(cbore, dict):
            cb_d = float(cbore.get("diameter") or 0.0)
            cb_h = float(cbore.get("depth") or 0.0)
            if cb_d > diam and cb_h > 0:
                cb_ref: Dict[str, Any] = {"datum": datum, "prefer_plane": True}
                cb_orig = [0.0, 0.0, 0.0]
                if abs(off_m) > 1e-7:
                    cb_ref["offset"] = off_m
                    if datum == "front":
                        cb_orig = [0.0, 0.0, off_m]
                    elif datum == "top":
                        cb_orig = [0.0, off_m, 0.0]
                    elif datum == "right":
                        cb_orig = [off_m, 0.0, 0.0]
                nodes.append({
                    "id": f"qsk{seq}", "type": "sketch",
                    "ref": cb_ref,
                    "frame": {"origin": cb_orig, "xdir": xdir, "ydir": ydir},
                    "profile": [{"kind": "circle", "cx": u_m, "cy": v_m, "diameter": _mm_to_m(cb_d)}],
                })
                cb_cut: Dict[str, Any] = {
                    "id": f"qc{seq}", "type": "extrude", "sketch": f"qsk{seq}",
                    "operation": "cut",
                    "end": "blind",
                    "depth": _mm_to_m(cb_h),
                }
                if ax_sign < 0:
                    cb_cut["reversed"] = True
                nodes.append(cb_cut)
                seq += 1

        # Countersink (csink) chamfer modifier on hole entry rim
        csink = h.get("csink")
        if isinstance(csink, dict):
            cs_d = float(csink.get("diameter") or 0.0)
            cs_ang = float(csink.get("angle") or 90.0)
            leg_mm = (cs_d - diam) / 2.0 if cs_d > diam else float(csink.get("depth") or 0.0)
            if leg_mm > 1e-3:
                rim_pt = [_mm_to_m(lx), _mm_to_m(ly), _mm_to_m(lz)]
                chamfer_nodes.append({
                    "id": f"qch_cs{seq}",
                    "type": "chamfer",
                    "chamfer_type": "distance_angle",
                    "distance": _mm_to_m(leg_mm),
                    "angle": round(math.radians(cs_ang / 2.0), 9),
                    "edges": [{
                        "near": rim_pt,
                        "kind": "circle",
                        "radius": _mm_to_m(diam / 2.0),
                        "snap_tol": round(max(_mm_to_m(diam * 0.6), 0.002), 6),
                        "hint": f"quiddity csink D={cs_d:.3g}mm x {cs_ang:.3g}deg",
                    }],
                })
        else:
            # v0.33.0: Fallback coaxial conical countersink detection from fingerprints.faces
            for cs_i, cs_info in enumerate(_detect_coaxial_countersinks(rec, h, eff_bbox)):
                chamfer_nodes.append({
                    "id": f"qch_cs{seq}_{cs_i + 1}",
                    "type": "chamfer",
                    "chamfer_type": "distance_angle",
                    "distance": _mm_to_m(cs_info["leg_mm"]),
                    "angle": round(math.radians(cs_info["chamfer_angle_deg"]), 9),
                    "edges": [{
                        "near": cs_info["rim_pt_m"],
                        "kind": "circle",
                        "radius": _mm_to_m(diam / 2.0),
                        "snap_tol": round(max(_mm_to_m(diam * 0.65), 0.002), 6),
                        "hint": f"quiddity cone csink leg={cs_info['leg_mm']:.3g}mm x {cs_info['chamfer_angle_deg']:.3g}deg",
                    }],
                })
    return nodes, seq, warnings


def _build_prismatic_ir_nodes(
    rec: Dict[str, Any],
    fillet_nodes: List[Dict[str, Any]],
    chamfer_nodes: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Synthesize a complete prismatic Feature Graph IR directly from quiddity JSON (zero LoadFile4 needed).

    Covers:
      - Rectangular stock / 2-step plate+boss (via plates + step_levels + outer bbox)
      - Through rectangular slots & obround slots (via slots)
      - Rectangular blind/through pockets (via pockets)
      - Axial & transverse through/blind circular holes (via holes)
      - Fillets & chamfers (via fillet_nodes + chamfer_nodes)
    """
    warnings: List[str] = []
    bbox = _extract_outer_bbox_mm(rec)
    if bbox is None:
        return [], ["could not determine outer prismatic bounding box from quiddity output"]

    x0, y0, z0, x1, y1, z1 = bbox
    dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
    if dx <= 1e-4 or dy <= 1e-4 or dz <= 1e-4:
        return [], [f"degenerate outer bounding box: {bbox}"]

    nodes: List[Dict[str, Any]] = []
    seq = 1

    # 1. Base stock / stepped boss
    plates = rec.get("plates") or []
    step_levels = rec.get("step_levels") or []
    handled_stepped = False
    if len(plates) == 1 and _normalize_axis_label(plates[0].get("axis")) == "z":
        p0 = plates[0]
        p_lo, p_hi = float(p0.get("lo", z0)), float(p0.get("hi", z1))
        if p_hi < z1 - 0.1 and step_levels:
            # Base plate along Z: p_lo..p_hi
            cx_m, cy_m = _mm_to_m((x0 + x1) / 2.0), _mm_to_m((y0 + y1) / 2.0)
            mid_z = _mm_to_m((p_lo + p_hi) / 2.0)
            nodes.append({
                "id": f"qsk{seq}", "type": "sketch",
                "ref": {"datum": "front", "offset": mid_z, "prefer_plane": True},
                "profile": [{"kind": "rectangle", "cx": cx_m, "cy": cy_m, "width": _mm_to_m(dx), "height": _mm_to_m(dy)}],
            })
            nodes.append({
                "id": f"qb{seq}", "type": "extrude", "sketch": f"qsk{seq}",
                "operation": "boss", "end": "mid_plane", "depth": _mm_to_m(p_hi - p_lo),
            })
            seq += 1

            # Infer upper boss XY bounds from step_levels above p_hi
            ux_vals: List[float] = []
            uy_vals: List[float] = []
            for sl in step_levels:
                orig = sl.get("origin") or [0.0, 0.0, 0.0]
                ha = _normalize_axis_label(sl.get("height_axis"))
                xa = _normalize_axis_label(sl.get("x_axis"))
                ya = _normalize_axis_label(sl.get("y_axis"))
                xs = sl.get("x_span") or []
                ys = sl.get("y_span") or []
                zv = sl.get("z")
                if ha == "y" and zv is not None:
                    uy_vals.append(float(orig[1]) + float(zv))
                elif ha == "x" and zv is not None:
                    ux_vals.append(float(orig[0]) + float(zv))
                if xa == "x" and len(xs) == 2:
                    ux_vals.extend([float(orig[0]) + float(xs[0]), float(orig[0]) + float(xs[1])])
                elif xa == "y" and len(xs) == 2:
                    uy_vals.extend([float(orig[1]) + float(xs[0]), float(orig[1]) + float(xs[1])])
                if ya == "x" and len(ys) == 2:
                    ux_vals.extend([float(orig[0]) + float(ys[0]), float(orig[0]) + float(ys[1])])
                elif ya == "y" and len(ys) == 2:
                    uy_vals.extend([float(orig[1]) + float(ys[0]), float(orig[1]) + float(ys[1])])

            if ux_vals and uy_vals:
                ux0, ux1 = min(ux_vals), max(ux_vals)
                uy0, uy1 = min(uy_vals), max(uy_vals)
                if (ux1 - ux0) > 0.1 and (uy1 - uy0) > 0.1:
                    mid_z2 = _mm_to_m((p_hi + z1) / 2.0)
                    nodes.append({
                        "id": f"qsk{seq}", "type": "sketch",
                        "ref": {"datum": "front", "offset": mid_z2, "prefer_plane": True},
                        "profile": [{
                            "kind": "rectangle",
                            "cx": _mm_to_m((ux0 + ux1) / 2.0),
                            "cy": _mm_to_m((uy0 + uy1) / 2.0),
                            "width": _mm_to_m(ux1 - ux0),
                            "height": _mm_to_m(uy1 - uy0),
                        }],
                    })
                    nodes.append({
                        "id": f"qb{seq}", "type": "extrude", "sketch": f"qsk{seq}",
                        "operation": "boss", "end": "mid_plane", "depth": _mm_to_m(z1 - p_hi),
                    })
                    seq += 1
                    handled_stepped = True

    if not handled_stepped:
        # v0.28.0 (N11): Emit explicit canonical sketch frame on base block and support all 3 orthogonal
        # planes for slots/pockets (XY -> front/Z, XZ -> top/Y, YZ -> right/X).
        _ax_counts = {"x": 0, "y": 0, "z": 0}
        for _feat_it in list(rec.get("slots") or []) + list(rec.get("pockets") or []):
            _la = _normalize_axis_label(_feat_it.get("long_axis"))
            _wa = _normalize_axis_label(_feat_it.get("width_axis"))
            if _la in _ax_counts and _wa in _ax_counts and _la != _wa:
                _ex_ax = ({"x", "y", "z"} - {_la, _wa}).pop()
                _ax_counts[_ex_ax] += 1
        _base_ax = max(("z", "y", "x"), key=lambda a: (_ax_counts[a], a == "z"))
        if _base_ax == "y":
            _mid_y = _mm_to_m((y0 + y1) / 2.0)
            nodes.append({
                "id": f"qsk{seq}", "type": "sketch",
                "ref": {"datum": "top", "offset": _mid_y, "prefer_plane": True},
                "frame": {"origin": [0.0, _mid_y, 0.0], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 0.0, -1.0]},
                "profile": [{"kind": "rectangle", "cx": _mm_to_m((x0 + x1) / 2.0), "cy": _mm_to_m(-(z0 + z1) / 2.0), "width": _mm_to_m(dx), "height": _mm_to_m(dz)}],
            })
            _base_depth = _mm_to_m(dy)
        elif _base_ax == "x":
            _mid_x = _mm_to_m((x0 + x1) / 2.0)
            nodes.append({
                "id": f"qsk{seq}", "type": "sketch",
                "ref": {"datum": "right", "offset": _mid_x, "prefer_plane": True},
                "frame": {"origin": [_mid_x, 0.0, 0.0], "xdir": [0.0, 0.0, -1.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "rectangle", "cx": _mm_to_m(-(z0 + z1) / 2.0), "cy": _mm_to_m((y0 + y1) / 2.0), "width": _mm_to_m(dz), "height": _mm_to_m(dy)}],
            })
            _base_depth = _mm_to_m(dx)
        else:
            cx_m, cy_m = _mm_to_m((x0 + x1) / 2.0), _mm_to_m((y0 + y1) / 2.0)
            mid_z = _mm_to_m((z0 + z1) / 2.0)
            nodes.append({
                "id": f"qsk{seq}", "type": "sketch",
                "ref": {"datum": "front", "offset": mid_z, "prefer_plane": True},
                "frame": {"origin": [0.0, 0.0, mid_z], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": [{"kind": "rectangle", "cx": cx_m, "cy": cy_m, "width": _mm_to_m(dx), "height": _mm_to_m(dy)}],
            })
            _base_depth = _mm_to_m(dz)
        nodes.append({
            "id": f"qb{seq}", "type": "extrude", "sketch": f"qsk{seq}",
            "operation": "boss", "end": "mid_plane", "depth": _base_depth,
        })
        seq += 1

    def _axis_plane_spec(la_lbl: Optional[str], wa_lbl: Optional[str]):
        pair = {la_lbl, wa_lbl}
        if pair == {"x", "y"}:
            return ("front", "z", z0, z1, [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], lambda x, y, z: (x, y))
        if pair == {"x", "z"}:
            return ("top", "y", y0, y1, [1.0, 0.0, 0.0], [0.0, 0.0, -1.0], lambda x, y, z: (x, -z))
        if pair == {"y", "z"}:
            return ("right", "x", x0, x1, [0.0, 0.0, -1.0], [0.0, 1.0, 0.0], lambda x, y, z: (-z, y))
        return None

    def _make_rect_or_slot_on_plane(feat_obj: Dict[str, Any], allow_slot: bool):
        la = _normalize_axis_label(feat_obj.get("long_axis"))
        wa = _normalize_axis_label(feat_obj.get("width_axis"))
        spec = _axis_plane_spec(la, wa)
        if spec is None:
            return None, (la, wa)
        datum, ex_ax, b_lo, b_hi, xdir, ydir, proj = spec
        lo_v, hi_v = float(feat_obj["lo"]), float(feat_obj["hi"])
        w_v = float(feat_obj["width"])
        wc = float(feat_obj.get("w_center") or 0.0)
        d_lo, d_hi = float(feat_obj.get("d_lo", b_lo)), float(feat_obj.get("d_hi", b_hi))
        mid_d_mm = (d_lo + d_hi) / 2.0
        mid_d_m = _mm_to_m(mid_d_mm)
        origin = [0.0, 0.0, mid_d_m] if ex_ax == "z" else ([0.0, mid_d_m, 0.0] if ex_ax == "y" else [mid_d_m, 0.0, 0.0])

        def _pt3(lval: float, wval: float):
            coords = {"x": 0.0, "y": 0.0, "z": 0.0}
            coords[la] = lval
            coords[wa] = wval
            coords[ex_ax] = mid_d_mm
            return coords["x"], coords["y"], coords["z"]

        er = feat_obj.get("end_radius") if allow_slot else None
        if er is not None and float(er) > 1e-4:
            r_mm = float(er)
            u1, v1 = proj(*_pt3(lo_v + r_mm, wc))
            u2, v2 = proj(*_pt3(hi_v - r_mm, wc))
            prof = [{"kind": "slot", "x1": _mm_to_m(u1), "y1": _mm_to_m(v1), "x2": _mm_to_m(u2), "y2": _mm_to_m(v2), "width": _mm_to_m(w_v)}]
        else:
            ua, va = proj(*_pt3(lo_v, wc - w_v / 2.0))
            ub, vb = proj(*_pt3(hi_v, wc + w_v / 2.0))
            prof = [{"kind": "rectangle", "cx": _mm_to_m((ua + ub) / 2.0), "cy": _mm_to_m((va + vb) / 2.0), "width": _mm_to_m(abs(ub - ua)), "height": _mm_to_m(abs(vb - va))}]
        is_through = (d_lo <= b_lo + 0.1 and d_hi >= b_hi - 0.1)
        return (datum, mid_d_m, {"origin": origin, "xdir": xdir, "ydir": ydir}, prof, is_through, d_hi - d_lo), None

    # 2. Slots (through rectangular or obround slots across XY, XZ, YZ planes)
    for sl in rec.get("slots") or []:
        built, bad = _make_rect_or_slot_on_plane(sl, allow_slot=True)
        if built is None:
            warnings.append(f"skipping slot with unsupported axes {bad}")
            continue
        datum, mid_off, frame, prof, is_through, span_mm = built
        nodes.append({
            "id": f"qsk{seq}", "type": "sketch",
            "ref": {"datum": datum, "offset": mid_off, "prefer_plane": True},
            "frame": frame,
            "profile": prof,
        })
        cut_node: Dict[str, Any] = {
            "id": f"qc{seq}", "type": "extrude", "sketch": f"qsk{seq}",
            "operation": "cut",
            "end": "through_all_both" if is_through else "mid_plane",
        }
        if not is_through:
            cut_node["depth"] = _mm_to_m(span_mm)
        nodes.append(cut_node)
        seq += 1

    # 3. Pockets (rectangular blind/through pockets across XY, XZ, YZ planes)
    for pk in rec.get("pockets") or []:
        built, bad = _make_rect_or_slot_on_plane(pk, allow_slot=False)
        if built is None:
            warnings.append(f"skipping pocket with unsupported axes {bad}")
            continue
        datum, mid_off, frame, prof, is_through, span_mm = built
        nodes.append({
            "id": f"qsk{seq}", "type": "sketch",
            "ref": {"datum": datum, "offset": mid_off, "prefer_plane": True},
            "frame": frame,
            "profile": prof,
        })
        cut_node = {
            "id": f"qc{seq}", "type": "extrude", "sketch": f"qsk{seq}",
            "operation": "cut",
            "end": "through_all_both" if is_through else "mid_plane",
        }
        if not is_through:
            cut_node["depth"] = _mm_to_m(span_mm)
        nodes.append(cut_node)
        seq += 1

    # 4. Circular holes (axial Z or transverse X/Y) via shared helper
    hole_chamfers: List[Dict[str, Any]] = []
    hole_nodes, seq, hole_warns = _build_hole_cut_nodes(rec, seq, hole_chamfers, bbox_mm=bbox)
    nodes.extend(hole_nodes)
    warnings.extend(hole_warns)
    chamfer_nodes = list(chamfer_nodes) + hole_chamfers

    # 4b. v0.22.0 / v0.33.0: Polygonal prismatic_pockets (e.g. hex sockets, thin-wall cavities)
    # Note: quiddity's `pp["at"]` is the pocket axial midpoint, NOT the entry face!
    # Always cut symmetrically with end="mid_plane" and depth=p_depth centered at pp["at"][2].
    for pp in rec.get("prismatic_pockets") or []:
        ax_label = _normalize_axis_label(pp.get("axis"))
        sec = pp.get("section") or []
        p_depth = float(pp.get("depth") or 0.0)
        at = pp.get("at") or [0.0, 0.0, 0.0]
        if ax_label != "z" or len(sec) < 3 or p_depth <= 0:
            continue
        z_mid = float(at[2])
        prof_lines: List[Dict[str, Any]] = []
        for idx_p in range(len(sec)):
            p1 = sec[idx_p]
            p2 = sec[(idx_p + 1) % len(sec)]
            if len(p1) >= 2 and len(p2) >= 2:
                prof_lines.append({
                    "kind": "line",
                    "x1": _mm_to_m(p1[0]), "y1": _mm_to_m(p1[1]),
                    "x2": _mm_to_m(p2[0]), "y2": _mm_to_m(p2[1]),
                })
        if len(prof_lines) >= 3:
            pp_ref: Dict[str, Any] = {"datum": "front", "prefer_plane": True}
            z_mid_m = _mm_to_m(z_mid)
            if abs(z_mid_m) > 1e-7:
                pp_ref["offset"] = z_mid_m
            nodes.append({
                "id": f"qsk{seq}", "type": "sketch",
                "ref": pp_ref,
                "frame": {"origin": [0.0, 0.0, z_mid_m], "xdir": [1.0, 0.0, 0.0], "ydir": [0.0, 1.0, 0.0]},
                "profile": prof_lines,
            })
            pp_cut: Dict[str, Any] = {
                "id": f"qc{seq}", "type": "extrude", "sketch": f"qsk{seq}",
                "operation": "cut",
                "end": "mid_plane",
                "depth": _mm_to_m(p_depth),
            }
            nodes.append(pp_cut)
            seq += 1

    # 5. Fillets & chamfers
    nodes.extend(copy.deepcopy(fillet_nodes))
    nodes.extend(copy.deepcopy(chamfer_nodes))
    return nodes, warnings


def analyze_step_with_quiddity(step_path: str) -> Dict[str, Any]:
    """Run quiddity.recognise(step_path) and convert results to observations, hypotheses, and IR candidates."""
    if _quiddity is None:
        return {
            "available": False,
            "error": "quiddity package not installed (run: pip install quiddity)",
        }
    if not os.path.isfile(step_path):
        return {
            "available": True,
            "error": f"STEP file not found: {step_path}",
        }

    rec = _quiddity.recognise(step_path)
    doc = rec.get("document") or {}
    fa = doc.get("face_accounting") or {}

    observations: List[Dict[str, Any]] = []
    hypotheses: List[Dict[str, Any]] = []
    warnings: List[str] = []

    turned_bodies = rec.get("turned_bodies") or []
    turned_steps = rec.get("turned_steps") or []
    fillets = rec.get("fillets") or []
    chamfers = rec.get("chamfers") or []
    holes = rec.get("holes") or []
    hole_patterns = rec.get("hole_patterns") or []
    pockets = rec.get("pockets") or []
    prismatic_pockets = rec.get("prismatic_pockets") or []
    slots = rec.get("slots") or []
    bosses = rec.get("bosses") or []
    gusset_ribs = rec.get("gusset_ribs") or []
    thin_wall_bodies = rec.get("thin_wall_bodies") or []
    sheet_metal_bodies = rec.get("sheet_metal_bodies") or []

    obs_i = 1
    for tb in turned_bodies:
        observations.append(Observation(
            id=f"q_obs_{obs_i}",
            kind="turned_body",
            measurements={
                "axis": tb.get("axis"),
                "axis_point_mm": tb.get("axis_point"),
                "od_mm": tb.get("od"),
                "length_mm": tb.get("length"),
                "step_count": len(turned_steps),
                "bore_count": len(tb.get("bores") or []),
            },
            source_engine="quiddity",
        ).to_dict())
        obs_i += 1
    for fl in fillets:
        observations.append(Observation(
            id=f"q_obs_{obs_i}",
            kind="fillet",
            measurements={
                "radius_mm": fl.get("radius"),
                "at_mm": fl.get("at"),
                "side": fl.get("side"),
                "axis": fl.get("axis"),
            },
            source_engine="quiddity",
            face_indices=list(fl.get("faces") or []),
        ).to_dict())
        obs_i += 1
    for ch in chamfers:
        observations.append(Observation(
            id=f"q_obs_{obs_i}",
            kind="chamfer",
            measurements={
                "leg1_mm": ch.get("leg1"),
                "leg2_mm": ch.get("leg2"),
                "angle_deg": ch.get("angle"),
                "corner_mm": ch.get("corner"),
                "at_mm": ch.get("at"),
            },
            source_engine="quiddity",
        ).to_dict())
        obs_i += 1
    for h in holes:
        observations.append(Observation(
            id=f"q_obs_{obs_i}",
            kind="hole",
            measurements={
                "diameter_mm": h.get("diameter"),
                "depth_mm": h.get("depth"),
                "bottom": h.get("bottom"),
                "axis": h.get("axis"),
                "location_mm": h.get("location"),
                "cbore": h.get("cbore"),
                "csink": h.get("csink"),
            },
            source_engine="quiddity",
            face_indices=list(h.get("bore_faces") or []),
        ).to_dict())
        obs_i += 1
    for hp in hole_patterns:
        observations.append(Observation(
            id=f"q_obs_{obs_i}",
            kind="hole_pattern",
            measurements={
                "count": len(hp.get("holes") or []),
                "center_mm": hp.get("center"),
                "angle_deg": hp.get("angle"),
                "height_mm": hp.get("height"),
            },
            source_engine="quiddity",
        ).to_dict())
        obs_i += 1
    for rb in gusset_ribs:
        observations.append(Observation(
            id=f"q_obs_{obs_i}",
            kind="gusset_rib",
            measurements=dict(rb) if isinstance(rb, dict) else {"raw": rb},
            source_engine="quiddity",
        ).to_dict())
        obs_i += 1
    for tw in thin_wall_bodies:
        pairs = tw.get("face_pairs") or []
        thk = pairs[0].get("thickness") if pairs and isinstance(pairs[0], dict) else None
        observations.append(Observation(
            id=f"q_obs_{obs_i}",
            kind="thin_wall_body",
            measurements={
                "body_index": tw.get("body_index"),
                "thickness_mm": thk,
                "face_pair_count": len(pairs),
            },
            source_engine="quiddity",
        ).to_dict())
        obs_i += 1

    fillet_nodes, chamfer_nodes = _extract_fillet_chamfer_nodes(rec)
    revolve_nodes: List[Dict[str, Any]] = []
    if len(turned_bodies) == 1:
        revolve_nodes, rev_warns = _build_turned_revolve_nodes(turned_bodies[0], turned_steps)
        warnings.extend(rev_warns)
        if revolve_nodes:
            sec_h_nodes, _, sec_h_warns = _build_hole_cut_nodes(
                rec, 2, chamfer_nodes, skip_turned_bodies=turned_bodies
            )
            revolve_nodes.extend(sec_h_nodes)
            warnings.extend(sec_h_warns)
            hypotheses.append(Hypothesis(
                id="q_hyp_revolve",
                kind="revolve",
                parameters={"axis": turned_bodies[0].get("axis"), "steps": len(turned_steps)},
                evidence=["q_obs_1"],
                status="candidate",
            ).to_dict())
    elif len(turned_bodies) > 1:
        # v0.33.0: Multi-body turned STEP synthesis (first body merges normally, subsequent bodies merge_result=False)
        for tb_idx, tb in enumerate(turned_bodies):
            tb_nodes, tb_warns = _build_turned_revolve_nodes(
                tb, turned_steps,
                node_prefix=f"q{tb_idx + 1}",
                merge_result=(tb_idx == 0),
            )
            revolve_nodes.extend(tb_nodes)
            warnings.extend(tb_warns)
        if revolve_nodes:
            sec_h_nodes, _, sec_h_warns = _build_hole_cut_nodes(
                rec, len(turned_bodies) + 1, chamfer_nodes, skip_turned_bodies=turned_bodies
            )
            revolve_nodes.extend(sec_h_nodes)
            warnings.extend(sec_h_warns)
            hypotheses.append(Hypothesis(
                id="q_hyp_revolve_multi",
                kind="revolve",
                parameters={"body_count": len(turned_bodies)},
                evidence=[f"q_obs_{i + 1}" for i in range(len(turned_bodies))],
                status="candidate",
            ).to_dict())
    elif turned_steps and _extract_outer_bbox_mm(rec) is None:
        # v0.33.0: Turned flange/stepped shaft with non-axisymmetric holes (e.g. bolt-circle flange)
        step_axes = {_normalize_axis_label(s.get("axis")) for s in turned_steps}
        if len(step_axes) == 1:
            ax = next(iter(step_axes))
            if ax in ("x", "y", "z"):
                orig0 = turned_steps[0].get("origin") or ((turned_steps[0].get("profile") or {}).get("axis_origin")) or [0.0, 0.0, 0.0]
                syn_tb = {"axis": ax, "axis_point": list(orig0), "bores": []}
                revolve_nodes, rev_warns = _build_turned_revolve_nodes(syn_tb, turned_steps)
                warnings.extend(rev_warns)
                if revolve_nodes:
                    sec_h_nodes, _, sec_h_warns = _build_hole_cut_nodes(rec, 2, chamfer_nodes)
                    revolve_nodes.extend(sec_h_nodes)
                    warnings.extend(sec_h_warns)
                    hypotheses.append(Hypothesis(
                        id="q_hyp_revolve_steps",
                        kind="revolve",
                        parameters={"axis": ax, "steps": len(turned_steps), "secondary_holes": len(sec_h_nodes) // 2},
                        evidence=[],
                        status="candidate",
                    ).to_dict())

    for fn in fillet_nodes:
        hypotheses.append(Hypothesis(
            id=f"q_hyp_{fn['id']}",
            kind="fillet",
            parameters={"radius_m": fn["radius"], "edge_count": len(fn["edges"])},
            evidence=[],
            status="candidate",
        ).to_dict())
    for cn in chamfer_nodes:
        hypotheses.append(Hypothesis(
            id=f"q_hyp_{cn['id']}",
            kind="chamfer",
            parameters={"chamfer_type": cn["chamfer_type"], "distance_m": cn["distance"]},
            evidence=[],
            status="candidate",
        ).to_dict())

    prismatic_nodes: List[Dict[str, Any]] = []
    if not revolve_nodes:
        prismatic_nodes, p_warns = _build_prismatic_ir_nodes(rec, fillet_nodes, chamfer_nodes)
        warnings.extend(p_warns)

    ir_draft: Optional[Dict[str, Any]] = None
    if revolve_nodes:
        ir_draft = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": revolve_nodes + fillet_nodes + chamfer_nodes,
        }
    elif prismatic_nodes:
        ir_draft = {
            "schema_version": "0.8.0-mechdog-draft",
            "units": "meters",
            "nodes": prismatic_nodes,
        }

    return {
        "available": True,
        "engine": "quiddity",
        "quiddity_version": quiddity_version(),
        "step_path": step_path,
        "feature_counts": {
            "turned_bodies": len(turned_bodies),
            "turned_steps": len(turned_steps),
            "fillets": len(fillets),
            "fillet_groups": len(rec.get("fillet_groups") or []),
            "chamfers": len(chamfers),
            "holes": len(holes),
            "hole_patterns": len(hole_patterns),
            "pockets": len(pockets),
            "prismatic_pockets": len(prismatic_pockets),
            "slots": len(slots),
            "bosses": len(bosses),
            "gusset_ribs": len(gusset_ribs),
            "thin_wall_bodies": len(thin_wall_bodies),
            "sheet_metal_bodies": len(sheet_metal_bodies),
        },
        "face_count": doc.get("face_count"),
        "face_accounting": fa,
        "observations": observations,
        "hypotheses": hypotheses,
        "revolve_nodes": revolve_nodes,
        "prismatic_nodes": prismatic_nodes,
        "fillet_nodes": fillet_nodes,
        "chamfer_nodes": chamfer_nodes,
        "ir_draft": ir_draft,
        "warnings": warnings,
    }


def fuse_brep_and_quiddity(
    step_path: str,
    brep_25d_result: Optional[Dict[str, Any]] = None,
    quiddity_result: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Fuse brep_25d prismatic decomposition with quiddity turned-body + fillet/chamfer recognition.

    Decision policy (deterministic, fail-closed):
      1. If quiddity recognizes a turned_body and emits a revolve IR -> route='quiddity_revolve'
         (brep_25d cannot natively represent revolves).
      2. Else if brep_25d emits a valid prismatic ir_draft:
         - If quiddity also recognized fillets/chamfers -> append them to brep_25d's ir_draft
           (route='brep_25d_plus_quiddity').
         - Otherwise keep brep_25d's ir_draft verbatim (route='brep_25d_only').
      3. Else if quiddity has an ir_draft -> route='quiddity_only'.
      4. Else -> route='none', status='UNSUPPORTED'.
    """
    q_res = quiddity_result if quiddity_result is not None else analyze_step_with_quiddity(step_path)
    q_ok = bool(q_res.get("available")) and not q_res.get("error")

    b_ir = (brep_25d_result or {}).get("ir_draft") if isinstance(brep_25d_result, dict) else None
    b_nodes = list(b_ir.get("nodes") or []) if isinstance(b_ir, dict) else []

    q_rev = list(q_res.get("revolve_nodes") or []) if q_ok else []
    q_prism = list(q_res.get("prismatic_nodes") or []) if q_ok else []
    q_fillets = list(q_res.get("fillet_nodes") or []) if q_ok else []
    q_chamfers = list(q_res.get("chamfer_nodes") or []) if q_ok else []

    warnings: List[str] = list((brep_25d_result or {}).get("warnings") or [])
    if q_ok:
        warnings.extend(q_res.get("warnings") or [])
    elif q_res.get("error"):
        warnings.append(f"quiddity unavailable: {q_res['error']}")

    if q_rev:
        fused_nodes = copy.deepcopy(q_rev) + copy.deepcopy(q_fillets) + copy.deepcopy(q_chamfers)
        return {
            "route": "quiddity_revolve",
            "status": "READY",
            "ir_draft": {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": fused_nodes,
            },
            "node_count": len(fused_nodes),
            "quiddity_summary": q_res.get("feature_counts"),
            "brep_25d_status": (brep_25d_result or {}).get("status"),
            "warnings": warnings,
        }

    if b_nodes:
        fused_nodes = copy.deepcopy(b_nodes)
        existing_types = {n.get("type") for n in fused_nodes}
        added_modifiers = 0
        if q_fillets and "fillet" not in existing_types:
            fused_nodes.extend(copy.deepcopy(q_fillets))
            added_modifiers += len(q_fillets)
        if q_chamfers and "chamfer" not in existing_types:
            fused_nodes.extend(copy.deepcopy(q_chamfers))
            added_modifiers += len(q_chamfers)
        route = "brep_25d_plus_quiddity" if added_modifiers > 0 else "brep_25d_only"
        ir_out = copy.deepcopy(b_ir)
        ir_out["nodes"] = fused_nodes
        return {
            "route": route,
            "status": "READY",
            "ir_draft": ir_out,
            "node_count": len(fused_nodes),
            "modifiers_fused": added_modifiers,
            "quiddity_summary": q_res.get("feature_counts") if q_ok else None,
            "brep_25d_status": (brep_25d_result or {}).get("status"),
            "warnings": warnings,
        }

    if q_prism:
        return {
            "route": "quiddity_prismatic",
            "status": "READY",
            "ir_draft": {
                "schema_version": "0.8.0-mechdog-draft",
                "units": "meters",
                "nodes": copy.deepcopy(q_prism),
            },
            "node_count": len(q_prism),
            "modifiers_fused": len(q_fillets) + len(q_chamfers),
            "quiddity_summary": q_res.get("feature_counts"),
            "brep_25d_status": (brep_25d_result or {}).get("status"),
            "warnings": warnings,
        }

    return {
        "route": "none",
        "status": "UNSUPPORTED",
        "ir_draft": None,
        "node_count": 0,
        "quiddity_summary": q_res.get("feature_counts") if q_ok else None,
        "brep_25d_status": (brep_25d_result or {}).get("status"),
        "warnings": warnings,
    }


def _placement_3x4_mm_to_mcp13(mat: Any) -> Optional[List[float]]:
    """Convert quiddity 3x4 rigid transform (mm translation) to MCP 13-element row-major meters."""
    if not (isinstance(mat, (list, tuple)) and len(mat) == 3):
        return None
    if not all(isinstance(row, (list, tuple)) and len(row) >= 4 for row in mat):
        return None
    r00, r01, r02, tx = [float(v) for v in mat[0][:4]]
    r10, r11, r12, ty = [float(v) for v in mat[1][:4]]
    r20, r21, r22, tz = [float(v) for v in mat[2][:4]]
    return [
        round(r00, 9), round(r01, 9), round(r02, 9),
        round(r10, 9), round(r11, 9), round(r12, 9),
        round(r20, 9), round(r21, 9), round(r22, 9),
        _mm_to_m(tx), _mm_to_m(ty), _mm_to_m(tz),
        1.0,
    ]


def extract_step_assembly_skeleton(step_path: str) -> Dict[str, Any]:
    """v0.22.0 (Phase 4): Inspect multi-part STEP via quiddity.parts() and synthesize an assembly IR skeleton.

    Zero SolidWorks COM calls. Converts each part placement (3x4 mm) into MCP 13-element meters
    and emits portable relative `parts/<safe_key>.ir.json` component nodes ready for per-part reverse.
    """
    if _quiddity is None:
        return {"available": False, "error": "quiddity package not installed"}
    if not os.path.isfile(step_path):
        return {"available": True, "error": f"STEP file not found: {step_path}"}

    raw = _quiddity.parts(step_path)
    parts_list = (raw.get("parts") or []) if isinstance(raw, dict) else []
    part_summaries: List[Dict[str, Any]] = []
    comp_nodes: List[Dict[str, Any]] = []
    seq = 1
    used_keys: Dict[str, int] = {}

    for idx, pt in enumerate(parts_list):
        if not isinstance(pt, dict):
            continue
        raw_name = str(pt.get("name") or f"part_{idx}")
        safe_base = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in raw_name).strip("_") or f"part_{idx}"
        cnt = used_keys.get(safe_base, 0)
        used_keys[safe_base] = cnt + 1
        part_key = safe_base if cnt == 0 else f"{safe_base}_{cnt + 1}"
        placements = pt.get("placements") or []
        part_summaries.append({
            "part_index": int(pt.get("part", idx)),
            "part_key": part_key,
            "name": raw_name,
            "faces": int(pt.get("faces") or 0),
            "edges": int(pt.get("edges") or 0),
            "instance_count": len(placements) if placements else 1,
        })
        if not placements:
            comp_nodes.append({
                "id": f"c{seq}",
                "type": "component",
                "source": {"path": f"parts/{part_key}.ir.json"},
                "transform": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                "fixed": True,
            })
            seq += 1
        else:
            for pl in placements:
                xf = _placement_3x4_mm_to_mcp13(pl) or [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
                comp_nodes.append({
                    "id": f"c{seq}",
                    "type": "component",
                    "source": {"path": f"parts/{part_key}.ir.json"},
                    "transform": xf,
                    "fixed": True,
                })
                seq += 1

    return {
        "available": True,
        "step_path": step_path,
        "part_count": len(part_summaries),
        "instance_count": len(comp_nodes),
        "is_multi_part": len(part_summaries) > 1 or len(comp_nodes) > 1,
        "parts": part_summaries,
        "assembly_ir_skeleton": {
            "ir_version": "0.1",
            "kind": "assembly",
            "units": "meters",
            "nodes": comp_nodes,
        },
    }
