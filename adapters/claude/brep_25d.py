"""Pure-Python 2.5D B-rep decomposer for dumb solids / SavedExtBody / SplitBody parts.

Consumes the JSON payload returned by ``analyze_model(analysis_type="loops")`` and
reconstructs a validated Feature Graph IR draft (``ir_draft``) consisting of:
  1. Principal extrusion axis detection (Z -> front, Y -> top, X -> right) + coverage ratio.
  2. Sorted elevation levels and slab boss extrusions (``end="mid_plane"``) from cap outer loops.
  3. Axial circular hole cuts (through-all-both or mid-plane blind).
  4. Orthogonal transverse circular hole cuts on perpendicular datum planes.

All coordinates remain in SI meters. No SolidWorks COM calls are made here.
"""

from __future__ import annotations

import math
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

_AXIS_SPECS: Dict[str, Dict[str, Any]] = {
    "z": {
        "name": "z",
        "datum": "front",
        "axis": (0.0, 0.0, 1.0),
        "u": (1.0, 0.0, 0.0),
        "v": (0.0, 1.0, 0.0),
    },
    "y": {
        "name": "y",
        "datum": "top",
        "axis": (0.0, 1.0, 0.0),
        "u": (1.0, 0.0, 0.0),
        "v": (0.0, 0.0, -1.0),
    },
    "x": {
        "name": "x",
        "datum": "right",
        "axis": (1.0, 0.0, 0.0),
        "u": (0.0, 0.0, -1.0),
        "v": (0.0, 1.0, 0.0),
    },
}

_DOT_PARALLEL = 0.999
_DOT_PERP = 1e-3
_LEVEL_TOL = 1e-5
_GEOM_TOL = 2e-5


def _dot(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec3(v: Any) -> Optional[Tuple[float, float, float]]:
    if isinstance(v, (list, tuple)) and len(v) >= 3:
        try:
            return (float(v[0]), float(v[1]), float(v[2]))
        except (TypeError, ValueError):
            return None
    return None


def _project_uv(pt: Tuple[float, float, float], spec: Dict[str, Any]) -> Tuple[float, float]:
    return (_dot(pt, spec["u"]), _dot(pt, spec["v"]))


def _dist2(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _cluster_values(vals: List[float], tol: float = _LEVEL_TOL) -> List[float]:
    if not vals:
        return []
    s = sorted(vals)
    clusters: List[List[float]] = [[s[0]]]
    for v in s[1:]:
        if abs(v - clusters[-1][-1]) <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _face_elevation(face: Dict[str, Any], axis_vec: Tuple[float, float, float]) -> Optional[float]:
    pt = _vec3(face.get("point"))
    if pt is not None:
        return _dot(pt, axis_vec)
    n = _vec3(face.get("normal"))
    d = face.get("d")
    if n is not None and isinstance(d, (int, float)):
        dn = _dot(n, axis_vec)
        if abs(dn) > _DOT_PARALLEL:
            return float(d) * (1.0 if dn > 0 else -1.0)
    # Fallback: average of loop edge vertices
    hs: List[float] = []
    for lp in face.get("loops") or []:
        for e in lp.get("edges") or []:
            for k in ("start", "end", "mid", "center"):
                p = _vec3(e.get(k))
                if p is not None:
                    hs.append(_dot(p, axis_vec))
    return (sum(hs) / len(hs)) if hs else None


def _detect_principal_axis(faces: List[Dict[str, Any]]) -> Tuple[str, float, Dict[str, float]]:
    total_area = 0.0
    cap_area = {"z": 0.0, "y": 0.0, "x": 0.0}
    support_area = {"z": 0.0, "y": 0.0, "x": 0.0}
    cap_count = {"z": 0, "y": 0, "x": 0}

    for f in faces:
        area = float(f.get("area") or 0.0)
        if area <= 0.0:
            continue
        total_area += area
        planar = bool(f.get("planar"))
        kind = str(f.get("kind") or ("plane" if planar else "other"))
        n = _vec3(f.get("normal"))
        ax = _vec3(f.get("axis"))

        for aname, spec in _AXIS_SPECS.items():
            av = spec["axis"]
            if planar and n is not None:
                d = abs(_dot(n, av))
                if d >= _DOT_PARALLEL:
                    cap_area[aname] += area
                    support_area[aname] += area
                    cap_count[aname] += 1
                elif d <= _DOT_PERP:
                    support_area[aname] += area
            elif kind == "cylinder" and ax is not None:
                if abs(_dot(ax, av)) >= _DOT_PARALLEL:
                    support_area[aname] += area

    best_support = max(support_area.values()) if support_area else 0.0
    tol_band = 0.10 * total_area
    candidates = [
        a for a in ("z", "y", "x")
        if cap_count[a] >= 2 and (best_support - support_area[a]) <= tol_band
    ]
    if not candidates:
        candidates = ["z", "y", "x"]
    best = max(
        candidates,
        key=lambda a: (cap_count[a] >= 2, round(cap_area[a], 9), round(support_area[a], 9), a == "z"),
    )
    coverage = round(support_area[best] / total_area, 4) if total_area > 0.0 else 0.0
    scores = {a: round(support_area[a] / total_area, 4) if total_area > 0.0 else 0.0 for a in ("z", "y", "x")}
    return best, coverage, scores


def _loop_as_full_circle(
    loop: Dict[str, Any],
    spec: Dict[str, Any],
) -> Optional[Tuple[float, float, float]]:
    """Detect whether a B-rep loop represents a full circle (either 1 circle edge
    or 2+ concentric arc edges sharing center & radius, which is SolidWorks' standard
    split-seam B-rep representation for circular holes and bosses)."""
    edges = loop.get("edges") or []
    if not edges:
        return None
    if len(edges) == 1 and str(edges[0].get("kind") or "") == "circle":
        c = _vec3(edges[0].get("center"))
        r = edges[0].get("radius")
        if c is not None and isinstance(r, (int, float)) and r > 1e-7:
            cu, cv = _project_uv(c, spec)
            return (cu, cv, float(r))
        return None
    if len(edges) >= 2 and all(str(e.get("kind") or "") in ("arc", "circle") for e in edges):
        centers: List[Tuple[float, float]] = []
        radii: List[float] = []
        for e in edges:
            c = _vec3(e.get("center"))
            r = e.get("radius")
            if c is None or not isinstance(r, (int, float)) or r <= 1e-7:
                return None
            centers.append(_project_uv(c, spec))
            radii.append(float(r))
        c0 = centers[0]
        r0 = radii[0]
        if all(_dist2(ci, c0) <= _GEOM_TOL and abs(ri - r0) <= _GEOM_TOL for ci, ri in zip(centers, radii)):
            cu = sum(p[0] for p in centers) / len(centers)
            cv = sum(p[1] for p in centers) / len(centers)
            r_avg = sum(radii) / len(radii)
            return (cu, cv, r_avg)
    return None


def _loop_to_profile(
    loop: Dict[str, Any],
    spec: Dict[str, Any],
    precision: int,
) -> Tuple[List[Dict[str, Any]], int]:
    """Project a single B-rep loop onto the datum 2D frame as IR sketch primitives."""
    full_c = _loop_as_full_circle(loop, spec)
    if full_c is not None:
        cu, cv, r = full_c
        return ([{
            "kind": "circle",
            "cx": round(cu, precision),
            "cy": round(cv, precision),
            "diameter": round(2.0 * r, precision),
        }], 0)
    prims: List[Dict[str, Any]] = []
    unsupported = 0
    for edge in loop.get("edges") or []:
        kind = str(edge.get("kind") or "other")
        if kind == "line":
            p1 = _vec3(edge.get("start"))
            p2 = _vec3(edge.get("end"))
            if p1 is None or p2 is None:
                unsupported += 1
                continue
            u1, v1 = _project_uv(p1, spec)
            u2, v2 = _project_uv(p2, spec)
            if _dist2((u1, v1), (u2, v2)) < 1e-7:
                continue
            prims.append({
                "kind": "line",
                "x1": round(u1, precision),
                "y1": round(v1, precision),
                "x2": round(u2, precision),
                "y2": round(v2, precision),
            })
        elif kind == "circle":
            c = _vec3(edge.get("center"))
            r = edge.get("radius")
            if c is None or not isinstance(r, (int, float)) or r <= 1e-7:
                unsupported += 1
                continue
            cu, cv = _project_uv(c, spec)
            prims.append({
                "kind": "circle",
                "cx": round(cu, precision),
                "cy": round(cv, precision),
                "diameter": round(2.0 * float(r), precision),
            })
        elif kind == "arc":
            p1 = _vec3(edge.get("start"))
            pm = _vec3(edge.get("mid"))
            p2 = _vec3(edge.get("end"))
            if p1 is None or pm is None or p2 is None:
                unsupported += 1
                continue
            u1, v1 = _project_uv(p1, spec)
            um, vm = _project_uv(pm, spec)
            u2, v2 = _project_uv(p2, spec)
            if _dist2((u1, v1), (u2, v2)) < 1e-7:
                # Nearly closed arc -> treat as circle if center/radius exist
                c = _vec3(edge.get("center"))
                r = edge.get("radius")
                if c is not None and isinstance(r, (int, float)) and r > 1e-7:
                    cu, cv = _project_uv(c, spec)
                    prims.append({
                        "kind": "circle",
                        "cx": round(cu, precision),
                        "cy": round(cv, precision),
                        "diameter": round(2.0 * float(r), precision),
                    })
                    continue
            prims.append({
                "kind": "arc_3point",
                "x1": round(u1, precision),
                "y1": round(v1, precision),
                "xm": round(um, precision),
                "ym": round(vm, precision),
                "x2": round(u2, precision),
                "y2": round(v2, precision),
            })
        else:
            unsupported += 1
    return prims, unsupported


def _profile_signature(prims: List[Dict[str, Any]]) -> Tuple[Any, ...]:
    """Order-independent geometric signature to deduplicate identical 2D outer contours."""
    items: List[Tuple[Any, ...]] = []
    for p in prims:
        k = p.get("kind")
        if k == "circle":
            items.append(("circle", round(p["cx"], 4), round(p["cy"], 4), round(p["diameter"], 4)))
        elif k == "line":
            a = (round(p["x1"], 4), round(p["y1"], 4))
            b = (round(p["x2"], 4), round(p["y2"], 4))
            items.append(("line", min(a, b), max(a, b)))
        elif k == "arc_3point":
            a = (round(p["x1"], 4), round(p["y1"], 4))
            b = (round(p["x2"], 4), round(p["y2"], 4))
            m = (round(p["xm"], 4), round(p["ym"], 4))
            items.append(("arc", min(a, b), m, max(a, b)))
    items.sort()
    return tuple(items)


def _profile_bbox_area(prims: List[Dict[str, Any]]) -> float:
    xs: List[float] = []
    ys: List[float] = []
    for p in prims:
        k = p.get("kind")
        if k == "circle":
            r = float(p["diameter"]) * 0.5
            xs.extend([p["cx"] - r, p["cx"] + r])
            ys.extend([p["cy"] - r, p["cy"] + r])
        elif k == "line":
            xs.extend([p["x1"], p["x2"]])
            ys.extend([p["y1"], p["y2"]])
        elif k == "arc_3point":
            xs.extend([p["x1"], p["xm"], p["x2"]])
            ys.extend([p["y1"], p["ym"], p["y2"]])
    if not xs or not ys:
        return 0.0
    return (max(xs) - min(xs)) * (max(ys) - min(ys))


def _circle_key(cu: float, cv: float, r: float) -> Tuple[float, float, float]:
    return (round(cu, 4), round(cv, 4), round(r, 4))


def _cylinder_axial_span(face: Dict[str, Any], axis_vec: Tuple[float, float, float]) -> Optional[Tuple[float, float]]:
    hs: List[float] = []
    for lp in face.get("loops") or []:
        for e in lp.get("edges") or []:
            for k in ("start", "end", "mid", "center"):
                p = _vec3(e.get(k))
                if p is not None:
                    hs.append(_dot(p, axis_vec))
    if not hs:
        return None
    return (min(hs), max(hs))


def _validate_ir_draft(ir_draft: Dict[str, Any]) -> List[str]:
    """Run pycompiler.ir_schema.validate if importable."""
    try:
        repo_root = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
        pycomp_parent = os.path.join(repo_root, "compiler", "solidworks")
        if pycomp_parent not in sys.path:
            sys.path.insert(0, pycomp_parent)
        from pycompiler.ir_schema import validate  # type: ignore
        return list(validate(ir_draft))
    except Exception as ex:
        return [f"validator_unavailable: {ex}"]


def decompose_25d(
    loops_data: Dict[str, Any],
    name: str = "decomposed_25d",
    precision: int = 6,
) -> Dict[str, Any]:
    """Decompose B-rep face/loop geometry into a 2.5D Feature Graph IR draft."""
    faces = loops_data.get("faces") or []
    if not faces:
        return {
            "status": "EMPTY",
            "principal_axis": None,
            "datum": None,
            "axis_coverage_ratio": 0.0,
            "levels": [],
            "slab_count": 0,
            "axial_holes": [],
            "transverse_holes": [],
            "unsupported_edge_count": 0,
            "warnings": ["No solid faces found in loops payload."],
            "ir_draft": None,
            "validation_errors": ["empty_faces"],
        }

    principal, coverage, axis_scores = _detect_principal_axis(faces)
    spec = _AXIS_SPECS[principal]
    axis_vec = spec["axis"]
    datum = spec["datum"]

    # Gather planar cap faces along principal axis
    cap_faces: List[Dict[str, Any]] = []
    raw_levels: List[float] = []
    for f in faces:
        if not f.get("planar"):
            continue
        n = _vec3(f.get("normal"))
        if n is None:
            continue
        dn = _dot(n, axis_vec)
        if abs(dn) >= _DOT_PARALLEL:
            h = _face_elevation(f, axis_vec)
            if h is not None:
                cap_faces.append({
                    "face": f,
                    "h": h,
                    "sign": 1 if dn > 0 else -1,
                })
                raw_levels.append(h)

    levels = _cluster_values(raw_levels, tol=_LEVEL_TOL)
    warnings: List[str] = []
    unsupported_edges = 0

    if len(levels) < 2:
        warnings.append(
            f"Fewer than 2 distinct planar cap levels along principal axis '{principal}' "
            f"(found {len(levels)}); part may be a pure revolve, sphere, or freeform surface."
        )
        return {
            "status": "INSUFFICIENT_LEVELS",
            "principal_axis": principal,
            "datum": datum,
            "axis_coverage_ratio": coverage,
            "axis_scores": axis_scores,
            "levels": [round(x, precision) for x in levels],
            "slab_count": 0,
            "axial_holes": [],
            "transverse_holes": [],
            "unsupported_edge_count": 0,
            "warnings": warnings,
            "ir_draft": None,
            "validation_errors": ["insufficient_levels"],
        }

    if coverage < 0.75:
        warnings.append(
            f"axis_coverage_ratio={coverage} (<0.75): part contains significant non-2.5D faces "
            f"(fillets/chamfers/drafts/freeform); ir_draft represents the prismatic 2.5D skeleton."
        )

    # Map each cap face to its nearest clustered level index and project loops
    caps_by_level_sign: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
    outer_circle_keys = set()
    inner_circle_candidates: List[Dict[str, Any]] = []

    for cf in cap_faces:
        lvl_idx = min(range(len(levels)), key=lambda i: abs(levels[i] - cf["h"]))
        outer_profiles: List[List[Dict[str, Any]]] = []
        for lp in cf["face"].get("loops") or []:
            prims, unsup = _loop_to_profile(lp, spec, precision)
            unsupported_edges += unsup
            if not prims:
                continue
            if lp.get("is_outer"):
                outer_profiles.append(prims)
                if len(prims) == 1 and prims[0]["kind"] == "circle":
                    c = prims[0]
                    outer_circle_keys.add(_circle_key(c["cx"], c["cy"], c["diameter"] * 0.5))
            else:
                if len(prims) == 1 and prims[0]["kind"] == "circle":
                    c = prims[0]
                    inner_circle_candidates.append({
                        "cx": c["cx"],
                        "cy": c["cy"],
                        "r": c["diameter"] * 0.5,
                        "h": levels[lvl_idx],
                    })
        caps_by_level_sign.setdefault((lvl_idx, cf["sign"]), []).append({
            "face_index": cf["face"].get("i"),
            "outer_profiles": outer_profiles,
        })

    # Collect axial cylindrical faces to measure exact axial spans of holes
    axial_cyl_spans: Dict[Tuple[float, float, float], Tuple[float, float]] = {}
    for f in faces:
        if f.get("kind") != "cylinder":
            continue
        ax = _vec3(f.get("axis"))
        orig = _vec3(f.get("origin"))
        rad = f.get("radius")
        if ax is None or orig is None or not isinstance(rad, (int, float)):
            continue
        if abs(_dot(ax, axis_vec)) >= _DOT_PARALLEL:
            cu, cv = _project_uv(orig, spec)
            key = _circle_key(cu, cv, float(rad))
            sp = _cylinder_axial_span(f, axis_vec)
            if sp is not None:
                if key in axial_cyl_spans:
                    prev = axial_cyl_spans[key]
                    axial_cyl_spans[key] = (min(prev[0], sp[0]), max(prev[1], sp[1]))
                else:
                    axial_cyl_spans[key] = sp

    # Deduplicate axial circular holes (inner loops NOT matching an outer circular boss)
    axial_holes_map: Dict[Tuple[float, float, float], Dict[str, Any]] = {}
    for cand in inner_circle_candidates:
        key = _circle_key(cand["cx"], cand["cy"], cand["r"])
        if key in outer_circle_keys:
            continue
        if key not in axial_holes_map:
            h_min, h_max = axial_cyl_spans.get(key, (cand["h"], cand["h"]))
            axial_holes_map[key] = {
                "cx": round(cand["cx"], precision),
                "cy": round(cand["cy"], precision),
                "diameter": round(2.0 * cand["r"], precision),
                "h_min": h_min,
                "h_max": h_max,
            }
        else:
            rec = axial_holes_map[key]
            rec["h_min"] = min(rec["h_min"], cand["h"])
            rec["h_max"] = max(rec["h_max"], cand["h"])

    # Build IR nodes: slab bosses per consecutive interval [L_k, L_{k+1}]
    nodes: List[Dict[str, Any]] = []
    node_idx = 0

    def _next_id(prefix: str) -> str:
        nonlocal node_idx
        node_idx += 1
        return f"{prefix}{node_idx}"

    def _collect_outer_profiles(entries: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
        seen_sigs = set()
        out: List[List[Dict[str, Any]]] = []
        for ent in entries:
            for prof in ent["outer_profiles"]:
                sig = _profile_signature(prof)
                if sig and sig not in seen_sigs:
                    seen_sigs.add(sig)
                    out.append(prof)
        return out

    slab_count = 0
    for k in range(len(levels) - 1):
        h0, h1 = levels[k], levels[k + 1]
        depth = h1 - h0
        if depth <= _LEVEL_TOL:
            continue
        h_mid = 0.5 * (h0 + h1)

        bottom_caps = caps_by_level_sign.get((k, -1), [])
        top_caps = caps_by_level_sign.get((k + 1, 1), [])

        chosen: List[List[Dict[str, Any]]] = []
        if bottom_caps and top_caps:
            b_profs = _collect_outer_profiles(bottom_caps)
            t_profs = _collect_outer_profiles(top_caps)
            # Deduplicate identical outer loops; if they differ (e.g. step on one end),
            # prefer the smaller bounding area contour that represents the shared slab cross-section.
            b_sigs = {_profile_signature(p): p for p in b_profs}
            t_sigs = {_profile_signature(p): p for p in t_profs}
            common = [b_sigs[s] for s in b_sigs if s in t_sigs]
            if common:
                chosen = common
            else:
                b_area = sum(_profile_bbox_area(p) for p in b_profs)
                t_area = sum(_profile_bbox_area(p) for p in t_profs)
                chosen = b_profs if b_area <= t_area else t_profs
        elif top_caps:
            chosen = _collect_outer_profiles(top_caps)
        elif bottom_caps:
            chosen = _collect_outer_profiles(bottom_caps)
        else:
            # Inherit from nearest lower bottom cap or upper top cap
            for kk in range(k - 1, -1, -1):
                if caps_by_level_sign.get((kk, -1)):
                    chosen = _collect_outer_profiles(caps_by_level_sign[(kk, -1)])
                    break
            if not chosen:
                for kk in range(k + 2, len(levels)):
                    if caps_by_level_sign.get((kk, 1)):
                        chosen = _collect_outer_profiles(caps_by_level_sign[(kk, 1)])
                        break

        for prof in chosen:
            sk_id = _next_id("sk_slab_")
            ex_id = _next_id("boss_slab_")
            plane_obj: Dict[str, Any] = {"datum": datum, "prefer_plane": True}
            if abs(h_mid) > 1e-7:
                plane_obj["offset"] = round(h_mid, precision)
            nodes.append({
                "id": sk_id,
                "type": "sketch",
                "ref": plane_obj,
                "profile": prof,
            })
            nodes.append({
                "id": ex_id,
                "type": "extrude",
                "sketch": sk_id,
                "operation": "boss",
                "end": "mid_plane",
                "depth": round(depth, precision),
            })
            slab_count += 1

    # Emit axial circular hole cuts
    h_part_min, h_part_max = levels[0], levels[-1]
    axial_holes_out: List[Dict[str, Any]] = []
    for hole in sorted(axial_holes_map.values(), key=lambda x: (x["cx"], x["cy"], x["diameter"])):
        h_min, h_max = hole["h_min"], hole["h_max"]
        span = h_max - h_min
        if span <= _LEVEL_TOL:
            continue
        is_through = (
            abs(h_min - h_part_min) <= _GEOM_TOL
            and abs(h_max - h_part_max) <= _GEOM_TOL
        )
        h_mid = 0.5 * (h_min + h_max)
        sk_id = _next_id("sk_hole_")
        cut_id = _next_id("cut_hole_")
        plane_obj = {"datum": datum, "prefer_plane": True}
        if abs(h_mid) > 1e-7:
            plane_obj["offset"] = round(h_mid, precision)
        nodes.append({
            "id": sk_id,
            "type": "sketch",
            "ref": plane_obj,
            "profile": [{
                "kind": "circle",
                "cx": hole["cx"],
                "cy": hole["cy"],
                "diameter": hole["diameter"],
            }],
        })
        cut_node: Dict[str, Any] = {
            "id": cut_id,
            "type": "extrude",
            "sketch": sk_id,
            "operation": "cut",
            "end": "through_all_both" if is_through else "mid_plane",
        }
        if not is_through:
            cut_node["depth"] = round(span, precision)
        nodes.append(cut_node)
        axial_holes_out.append({
            "cx": hole["cx"],
            "cy": hole["cy"],
            "diameter": hole["diameter"],
            "through": is_through,
            "span": [round(h_min, precision), round(h_max, precision)],
        })

    # Detect orthogonal transverse circular holes along the other two canonical axes
    transverse_holes_out: List[Dict[str, Any]] = []
    for other_ax in ("x", "y", "z"):
        if other_ax == principal:
            continue
        ospec = _AXIS_SPECS[other_ax]
        o_vec = ospec["axis"]
        o_datum = ospec["datum"]

        # Collect inner circular loops on planar faces perpendicular to other_ax
        wall_inner_circles = set()
        wall_elevations: List[float] = []
        for f in faces:
            if not f.get("planar"):
                continue
            n = _vec3(f.get("normal"))
            if n is None or abs(_dot(n, o_vec)) < _DOT_PARALLEL:
                continue
            h_w = _face_elevation(f, o_vec)
            if h_w is not None:
                wall_elevations.append(h_w)
            for lp in f.get("loops") or []:
                if lp.get("is_outer"):
                    continue
                for e in lp.get("edges") or []:
                    if e.get("kind") in ("circle", "arc"):
                        c = _vec3(e.get("center"))
                        r = e.get("radius")
                        if c is not None and isinstance(r, (int, float)) and r > 1e-7:
                            cu, cv = _project_uv(c, ospec)
                            wall_inner_circles.add(_circle_key(cu, cv, float(r)))

        if not wall_inner_circles:
            continue

        o_min = min(wall_elevations) if wall_elevations else None
        o_max = max(wall_elevations) if wall_elevations else None

        # Group cylindrical faces along other_ax matching those inner circles
        cyl_groups: Dict[Tuple[float, float, float], Dict[str, Any]] = {}
        for f in faces:
            if f.get("kind") != "cylinder":
                continue
            ax = _vec3(f.get("axis"))
            orig = _vec3(f.get("origin"))
            rad = f.get("radius")
            if ax is None or orig is None or not isinstance(rad, (int, float)):
                continue
            if abs(_dot(ax, o_vec)) < _DOT_PARALLEL:
                continue
            cu, cv = _project_uv(orig, ospec)
            key = _circle_key(cu, cv, float(rad))
            if key not in wall_inner_circles:
                continue
            sp = _cylinder_axial_span(f, o_vec)
            if sp is None:
                continue
            if key not in cyl_groups:
                cyl_groups[key] = {
                    "cx": round(cu, precision),
                    "cy": round(cv, precision),
                    "diameter": round(2.0 * float(rad), precision),
                    "h_min": sp[0],
                    "h_max": sp[1],
                }
            else:
                cyl_groups[key]["h_min"] = min(cyl_groups[key]["h_min"], sp[0])
                cyl_groups[key]["h_max"] = max(cyl_groups[key]["h_max"], sp[1])

        for th in sorted(cyl_groups.values(), key=lambda x: (x["cx"], x["cy"], x["diameter"])):
            span = th["h_max"] - th["h_min"]
            if span <= _LEVEL_TOL:
                continue
            is_through = (
                o_min is not None
                and o_max is not None
                and abs(th["h_min"] - o_min) <= _GEOM_TOL
                and abs(th["h_max"] - o_max) <= _GEOM_TOL
            )
            h_mid = 0.5 * (th["h_min"] + th["h_max"])
            sk_id = _next_id("sk_xhole_")
            cut_id = _next_id("cut_xhole_")
            plane_obj = {"datum": o_datum, "prefer_plane": True}
            if abs(h_mid) > 1e-7:
                plane_obj["offset"] = round(h_mid, precision)
            nodes.append({
                "id": sk_id,
                "type": "sketch",
                "ref": plane_obj,
                "profile": [{
                    "kind": "circle",
                    "cx": th["cx"],
                    "cy": th["cy"],
                    "diameter": th["diameter"],
                }],
            })
            cut_node = {
                "id": cut_id,
                "type": "extrude",
                "sketch": sk_id,
                "operation": "cut",
                "end": "through_all_both" if is_through else "mid_plane",
            }
            if not is_through:
                cut_node["depth"] = round(span, precision)
            nodes.append(cut_node)
            transverse_holes_out.append({
                "axis": other_ax,
                "datum": o_datum,
                "cx": th["cx"],
                "cy": th["cy"],
                "diameter": th["diameter"],
                "through": is_through,
                "span": [round(th["h_min"], precision), round(th["h_max"], precision)],
            })

    ir_draft: Dict[str, Any] = {
        "schema_version": "0.8.0-mechdog-draft",
        "kind": "part",
        "name": name,
        "units": "meters",
        "prefer_plane": True,
        "nodes": nodes,
    }
    validation_errors = _validate_ir_draft(ir_draft)

    return {
        "status": "OK" if not validation_errors else "DRAFT_WITH_WARNINGS",
        "principal_axis": principal,
        "datum": datum,
        "axis_coverage_ratio": coverage,
        "axis_scores": axis_scores,
        "levels": [round(x, precision) for x in levels],
        "slab_count": slab_count,
        "axial_holes": axial_holes_out,
        "transverse_holes": transverse_holes_out,
        "unsupported_edge_count": unsupported_edges,
        "warnings": warnings,
        "ir_draft": ir_draft,
        "validation_errors": validation_errors,
    }
