"""Pure-Python 2.5D B-rep decomposer for dumb solids / SavedExtBody / SplitBody / STEP parts.

Consumes the JSON payload returned by ``analyze_model(analysis_type="loops")`` and
reconstructs a validated Feature Graph IR draft (``ir_draft``) consisting of:
  1. Principal extrusion axis detection (Z -> front, Y -> top, X -> right) + coverage ratio.
  2. Sorted elevation levels and coalesced slab boss extrusions (``end="mid_plane"``).
  3. Axial circular hole cuts (including SolidWorks split-seam ``['arc','arc']`` loops).
  4. Non-circular inner pockets / through-slots / blind pockets (rectangles, polygons, obround slots).
  5. Orthogonal transverse circular hole cuts on perpendicular datum planes.
  6. Transition face detection (fillets/chamfers) & ``face_accounting`` (explained/transition/unexplained).
  7. Multibody (``body_index``) per-body independent decomposition.

All coordinates remain in SI meters. No SolidWorks COM calls are made here.
"""

from __future__ import annotations

import math
import os
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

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
    """Detect whether a B-rep loop represents a full circle (1 circle edge or 2+ concentric
    semicircular arc edges sharing center & radius, SolidWorks' split-seam B-rep convention)."""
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
    # v0.12.2: SolidWorks 2026 occasionally represents a full closed circular hole loop as a
    # single closed 'spline' edge (start == end, mid = antipodal point, length ≈ pi * diameter).
    if len(edges) == 1 and str(edges[0].get("kind") or "") == "spline":
        p_start = _vec3(edges[0].get("start"))
        p_end = _vec3(edges[0].get("end"))
        p_mid = _vec3(edges[0].get("mid"))
        length = edges[0].get("length")
        if p_start is not None and p_end is not None and p_mid is not None and isinstance(length, (int, float)):
            u_s, v_s = _project_uv(p_start, spec)
            u_e, v_e = _project_uv(p_end, spec)
            u_m, v_m = _project_uv(p_mid, spec)
            if _dist2((u_s, v_s), (u_e, v_e)) <= _GEOM_TOL:
                diam = _dist2((u_s, v_s), (u_m, v_m))
                if diam > 1e-6:
                    expected_len = math.pi * diam
                    if abs(float(length) - expected_len) / expected_len <= 0.02:
                        return (0.5 * (u_s + u_m), 0.5 * (v_s + v_m), 0.5 * diam)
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


def _fit_circle_2d(
    pts: List[Tuple[float, float]],
    tol: float = 5e-6,
) -> Optional[Tuple[float, float, float, float]]:
    """Algebraic Kasa 2D circle fit on sampled points (e.g. B-spline fillet edges).
    Returns (cx, cy, radius, max_residual) if residual <= tol and sweep > 1e-3 rad, else None."""
    n = len(pts)
    if n < 3:
        return None
    sx = sum(p[0] for p in pts)
    sy = sum(p[1] for p in pts)
    mx, my = sx / n, sy / n
    suu = suv = svv = suuu = svvv = suvv = svuu = 0.0
    for px, py in pts:
        u = px - mx
        v = py - my
        uu = u * u
        vv = v * v
        suu += uu
        suv += u * v
        svv += vv
        suuu += uu * u
        svvv += vv * v
        suvv += u * vv
        svuu += v * uu
    det = 2.0 * (suu * svv - suv * suv)
    if abs(det) < 1e-18:
        return None
    rhs1 = suuu + suvv
    rhs2 = svvv + svuu
    uc = (svv * rhs1 - suv * rhs2) / det
    vc = (suu * rhs2 - suv * rhs1) / det
    cx, cy = mx + uc, my + vc
    radii = [math.hypot(px - cx, py - cy) for px, py in pts]
    r = sum(radii) / n
    if r <= 1e-6 or r > 10.0:
        return None
    max_resid = max(abs(ri - r) for ri in radii)
    if max_resid > tol:
        return None
    ang0 = math.atan2(pts[0][1] - cy, pts[0][0] - cx)
    ang1 = math.atan2(pts[-1][1] - cy, pts[-1][0] - cx)
    if abs(math.atan2(math.sin(ang1 - ang0), math.cos(ang1 - ang0))) < 1e-3 and _dist2(pts[0], pts[-1]) > tol:
        return None
    return (cx, cy, r, max_resid)


def _point_in_poly_2d(pt: Tuple[float, float], poly: List[Tuple[float, float]]) -> bool:
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            x_int = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_int:
                inside = not inside
    return inside


def _clean_section_loops(
    profiles: List[List[Dict[str, Any]]],
    tol: float = _GEOM_TOL,
) -> List[List[Dict[str, Any]]]:
    """Deduplicate identical/reversed collinear overlapping line segments across section loops
    so multi-ring boss extrusions never fill inner holes or fragment into spurious bodies."""
    seen_lines: List[Tuple[float, float, float, float]] = []
    cleaned_loops: List[List[Dict[str, Any]]] = []
    for prof in profiles:
        out_p: List[Dict[str, Any]] = []
        for prim in prof:
            if prim.get("kind") == "line":
                x1, y1 = float(prim["x1"]), float(prim["y1"])
                x2, y2 = float(prim["x2"]), float(prim["y2"])
                dup = False
                for ax1, ay1, ax2, ay2 in seen_lines:
                    fwd = (_dist2((x1, y1), (ax1, ay1)) <= tol and _dist2((x2, y2), (ax2, ay2)) <= tol)
                    rev = (_dist2((x1, y1), (ax2, ay2)) <= tol and _dist2((x2, y2), (ax1, ay1)) <= tol)
                    if fwd or rev:
                        dup = True
                        break
                if dup:
                    continue
                seen_lines.append((x1, y1, x2, y2))
            out_p.append(prim)
        if out_p:
            cleaned_loops.append(out_p)
    return cleaned_loops


def _loop_to_profile(
    loop: Dict[str, Any],
    spec: Dict[str, Any],
    precision: int,
    unsupported_kinds: Optional[Dict[str, int]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Project a single B-rep loop onto the datum 2D frame as IR sketch primitives."""
    def _bump(key: str) -> None:
        if unsupported_kinds is not None:
            unsupported_kinds[key] = unsupported_kinds.get(key, 0) + 1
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
                _bump("line_missing_pts")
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
                _bump("circle_invalid")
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
                _bump("arc_missing_pts")
                continue
            u1, v1 = _project_uv(p1, spec)
            um, vm = _project_uv(pm, spec)
            u2, v2 = _project_uv(p2, spec)
            if _dist2((u1, v1), (u2, v2)) < 1e-7:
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
            # v0.28.0: Attempt algebraic 2D circle fit on B-spline/spline fillet edges before giving up.
            pts_raw = edge.get("points") or edge.get("sample_points") or []
            pts_2d: List[Tuple[float, float]] = []
            for rp in pts_raw:
                p3 = _vec3(rp)
                if p3 is not None:
                    pts_2d.append(_project_uv(p3, spec))
            fit = _fit_circle_2d(pts_2d) if len(pts_2d) >= 3 else None
            if fit is not None:
                fcx, fcy, fr, _fres = fit
                p1_2d, pm_2d, p2_2d = pts_2d[0], pts_2d[len(pts_2d) // 2], pts_2d[-1]
                if _dist2(p1_2d, p2_2d) <= _GEOM_TOL:
                    prims.append({
                        "kind": "circle",
                        "cx": round(fcx, precision),
                        "cy": round(fcy, precision),
                        "diameter": round(2.0 * fr, precision),
                    })
                else:
                    cross = (pm_2d[0] - p1_2d[0]) * (p2_2d[1] - p1_2d[1]) - (pm_2d[1] - p1_2d[1]) * (p2_2d[0] - p1_2d[0])
                    arc_dir = -1 if cross > 0 else 1
                    prims.append({
                        "kind": "arc",
                        "cx": round(fcx, precision),
                        "cy": round(fcy, precision),
                        "x1": round(p1_2d[0], precision),
                        "y1": round(p1_2d[1], precision),
                        "x2": round(p2_2d[0], precision),
                        "y2": round(p2_2d[1], precision),
                        "dir": arc_dir,
                    })
            else:
                unsupported += 1
                _bump(kind or "other")
    return prims, unsupported


def _check_profile_closed(
    prims: List[Dict[str, Any]],
    tol: float = _GEOM_TOL,
) -> Tuple[bool, List[List[float]]]:
    """Verify that a 2D IR sketch profile forms closed loop(s) with no dangling endpoints.

    A full circle is closed. For line/arc_3point chains, every endpoint cluster must have
    even degree (>= 2); any vertex with odd degree indicates an open/broken contour.
    """
    if not prims:
        return (False, [])
    if all(p.get("kind") == "circle" for p in prims):
        return (True, [])
    endpoints: List[Tuple[float, float]] = []
    for p in prims:
        k = p.get("kind")
        if k == "circle":
            continue
        elif k in ("line", "arc_3point"):
            endpoints.append((float(p["x1"]), float(p["y1"])))
            endpoints.append((float(p["x2"]), float(p["y2"])))
    if not endpoints:
        return (False, [])
    # Cluster endpoints within tol
    clusters: List[List[Tuple[float, float]]] = []
    for pt in endpoints:
        placed = False
        for cl in clusters:
            if _dist2(pt, cl[0]) <= tol:
                cl.append(pt)
                placed = True
                break
        if not placed:
            clusters.append([pt])
    dangling: List[List[float]] = []
    for cl in clusters:
        if len(cl) % 2 != 0:
            ax = sum(p[0] for p in cl) / len(cl)
            ay = sum(p[1] for p in cl) / len(cl)
            dangling.append([round(ax, 6), round(ay, 6)])
    return (len(dangling) == 0, dangling)


def _datum_frame(spec: Dict[str, Any], offset: float, precision: int) -> Dict[str, Any]:
    av = spec["axis"]
    return {
        "origin": [round(av[0] * offset, precision), round(av[1] * offset, precision), round(av[2] * offset, precision)],
        "xdir": [round(x, precision) for x in spec["u"]],
        "ydir": [round(x, precision) for x in spec["v"]],
    }


def _profile_signature(prims: List[Dict[str, Any]]) -> Tuple[Any, ...]:
    """Order-independent geometric signature to deduplicate identical 2D contours."""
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


def _decompose_single_body(
    faces: List[Dict[str, Any]],
    name: str,
    precision: int,
    body_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Decompose a single solid body's face/loop list into a 2.5D Feature Graph IR draft."""
    if not faces:
        return {
            "status": "EMPTY",
            "body_index": body_index,
            "principal_axis": None,
            "datum": None,
            "axis_coverage_ratio": 0.0,
            "levels": [],
            "slab_count": 0,
            "axial_holes": [],
            "pockets": [],
            "transverse_holes": [],
            "detected_transitions": {"fillets": [], "chamfers": []},
            "face_accounting": {
                "total_faces": 0, "explained_count": 0, "transition_count": 0,
                "unexplained_count": 0, "explained_ratio": 0.0, "unexplained_faces": [],
            },
            "unsupported_edge_count": 0,
            "warnings": ["No solid faces found in body."],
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
            f"(found {len(levels)}); body may be a pure revolve, sphere, or freeform surface."
        )
        return {
            "status": "INSUFFICIENT_LEVELS",
            "body_index": body_index,
            "principal_axis": principal,
            "datum": datum,
            "axis_coverage_ratio": coverage,
            "axis_scores": axis_scores,
            "levels": [round(x, precision) for x in levels],
            "slab_count": 0,
            "axial_holes": [],
            "pockets": [],
            "transverse_holes": [],
            "detected_transitions": {"fillets": [], "chamfers": []},
            "face_accounting": {
                "total_faces": len(faces), "explained_count": 0, "transition_count": 0,
                "unexplained_count": len(faces), "explained_ratio": 0.0,
                "unexplained_faces": [f.get("i") for f in faces],
            },
            "unsupported_edge_count": 0,
            "warnings": warnings,
            "ir_draft": None,
            "validation_errors": ["insufficient_levels"],
        }

    if coverage < 0.75:
        warnings.append(
            f"axis_coverage_ratio={coverage} (<0.75): body contains significant non-2.5D faces "
            f"(fillets/chamfers/drafts/freeform); ir_draft represents the prismatic 2.5D skeleton."
        )

    # Project all cap face loops and index outer/inner signatures by (level_idx, sign)
    caps_by_level_sign: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
    outer_circle_keys: Set[Tuple[float, float, float]] = set()
    inner_circle_candidates: List[Dict[str, Any]] = []
    # For non-circular pocket detection: map sig -> list of {lvl_idx, sign, face_i, profile}
    outer_sigs_by_sign: Dict[Tuple[Any, int], List[Tuple[int, Any]]] = {}
    inner_noncircle_entries: List[Dict[str, Any]] = []
    open_loops: List[Dict[str, Any]] = []
    unsupported_edge_breakdown: Dict[str, int] = {}

    for cf in cap_faces:
        lvl_idx = min(range(len(levels)), key=lambda i: abs(levels[i] - cf["h"]))
        fi = cf["face"].get("i")
        outer_profiles: List[List[Dict[str, Any]]] = []
        for lp_idx, lp in enumerate(cf["face"].get("loops") or []):
            prims, unsup = _loop_to_profile(lp, spec, precision, unsupported_kinds=unsupported_edge_breakdown)
            unsupported_edges += unsup
            is_outer = bool(lp.get("is_outer"))
            is_closed, dangling = _check_profile_closed(prims)
            if unsup > 0 or not is_closed:
                open_loops.append({
                    "face_index": fi,
                    "loop_index": lp_idx,
                    "is_outer": is_outer,
                    "unsupported_edges": unsup,
                    "open_endpoints": dangling,
                })
                if dangling:
                    warnings.append(
                        f"Face #{fi} loop #{lp_idx} ({'outer' if is_outer else 'inner'}) skipped: "
                        f"{unsup} unsupported edge(s), contour is open ({len(dangling)} dangling endpoint(s)) and excluded from ir_draft."
                    )
                else:
                    warnings.append(
                        f"Face #{fi} loop #{lp_idx} ({'outer' if is_outer else 'inner'}) skipped: "
                        f"{unsup} unsupported edge(s) (non-analytic curve) excluded from ir_draft."
                    )
                continue
            if not prims:
                continue
            sig = _profile_signature(prims)
            if is_outer:
                outer_profiles.append(prims)
                if sig:
                    outer_sigs_by_sign.setdefault((sig, cf["sign"]), []).append((lvl_idx, fi))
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
                elif sig:
                    inner_noncircle_entries.append({
                        "sig": sig,
                        "profile": prims,
                        "lvl_idx": lvl_idx,
                        "sign": cf["sign"],
                        "face_i": fi,
                    })
        caps_by_level_sign.setdefault((lvl_idx, cf["sign"]), []).append({
            "face_index": fi,
            "outer_profiles": outer_profiles,
        })

    # Identify non-circular pockets / slots (blind & through) vs boss footprints
    pocket_floor_face_ids: Set[Any] = set()
    pockets_map: Dict[Tuple[Any, float, float], Dict[str, Any]] = {}

    # Index inner non-circle entries by sig for through-pocket matching
    inner_by_sig: Dict[Any, List[Dict[str, Any]]] = {}
    for ent in inner_noncircle_entries:
        inner_by_sig.setdefault(ent["sig"], []).append(ent)

    for sig, entries in inner_by_sig.items():
        # Check each opening entry
        for ent in entries:
            lvl_i = ent["lvl_idx"]
            sgn = ent["sign"]
            # Boss footprint check:
            # If on +A face at lvl_i and there is a +A outer loop with same sig at lvl_j > lvl_i -> raised boss!
            # If on -A face at lvl_i and there is a -A outer loop with same sig at lvl_j < lvl_i -> downward boss!
            same_sign_outers = outer_sigs_by_sign.get((sig, sgn), [])
            if sgn == 1 and any(oj > lvl_i for oj, _ in same_sign_outers):
                continue
            if sgn == -1 and any(oj < lvl_i for oj, _ in same_sign_outers):
                continue

            # Blind pocket check:
            # Top opening (+A at lvl_i) with a matching +A outer floor at lvl_f < lvl_i
            if sgn == 1:
                floors = [(oj, ofi) for oj, ofi in same_sign_outers if oj < lvl_i]
                if floors:
                    floor_lvl, floor_fi = max(floors, key=lambda x: x[0])
                    pocket_floor_face_ids.add(floor_fi)
                    h_min, h_max = levels[floor_lvl], levels[lvl_i]
                    pk_key = (sig, round(h_min, 5), round(h_max, 5))
                    if pk_key not in pockets_map:
                        pockets_map[pk_key] = {
                            "profile": ent["profile"],
                            "through": False,
                            "h_min": h_min,
                            "h_max": h_max,
                        }
                    continue
            elif sgn == -1:
                ceils = [(oj, ofi) for oj, ofi in same_sign_outers if oj > lvl_i]
                if ceils:
                    ceil_lvl, ceil_fi = min(ceils, key=lambda x: x[0])
                    pocket_floor_face_ids.add(ceil_fi)
                    h_min, h_max = levels[lvl_i], levels[ceil_lvl]
                    pk_key = (sig, round(h_min, 5), round(h_max, 5))
                    if pk_key not in pockets_map:
                        pockets_map[pk_key] = {
                            "profile": ent["profile"],
                            "through": False,
                            "h_min": h_min,
                            "h_max": h_max,
                        }
                    continue

            # Through-pocket check: opposite-sign inner opening with same sig
            opp = [e2 for e2 in entries if e2["sign"] == -sgn]
            if opp:
                all_lvls = [e2["lvl_idx"] for e2 in entries]
                h_min = levels[min(all_lvls)]
                h_max = levels[max(all_lvls)]
                is_through = (min(all_lvls) == 0 and max(all_lvls) == len(levels) - 1)
                pk_key = (sig, round(h_min, 5), round(h_max, 5))
                if pk_key not in pockets_map:
                    pockets_map[pk_key] = {
                        "profile": ent["profile"],
                        "through": is_through,
                        "h_min": h_min,
                        "h_max": h_max,
                    }

    # Collect axial cylindrical faces to measure exact axial spans of holes
    axial_cyl_spans: Dict[Tuple[float, float, float], Tuple[float, float]] = {}
    axial_cyl_face_ids: Set[Any] = set()
    for f in faces:
        if f.get("kind") != "cylinder":
            continue
        ax = _vec3(f.get("axis"))
        orig = _vec3(f.get("origin"))
        rad = f.get("radius")
        if ax is None or orig is None or not isinstance(rad, (int, float)):
            continue
        if abs(_dot(ax, axis_vec)) >= _DOT_PARALLEL:
            axial_cyl_face_ids.add(f.get("i"))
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

    # Build slab list per interval [L_k, L_{k+1}], EXCLUDING pocket_floor_face_ids, then coalesce identical adjacent slabs!
    def _non_pocket_entries(lvl: int, sgn: int) -> List[Dict[str, Any]]:
        return [
            e for e in caps_by_level_sign.get((lvl, sgn), [])
            if e["face_index"] not in pocket_floor_face_ids
        ]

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

    raw_slabs: List[Dict[str, Any]] = []
    for k in range(len(levels) - 1):
        h0, h1 = levels[k], levels[k + 1]
        if (h1 - h0) <= _LEVEL_TOL:
            continue
        bottom_caps = _non_pocket_entries(k, -1)
        top_caps = _non_pocket_entries(k + 1, 1)

        chosen: List[List[Dict[str, Any]]] = []
        if bottom_caps and top_caps:
            b_profs = _collect_outer_profiles(bottom_caps)
            t_profs = _collect_outer_profiles(top_caps)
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
            for kk in range(k - 1, -1, -1):
                nc = _non_pocket_entries(kk, -1)
                if nc:
                    chosen = _collect_outer_profiles(nc)
                    break
            if not chosen:
                for kk in range(k + 2, len(levels)):
                    nc = _non_pocket_entries(kk, 1)
                    if nc:
                        chosen = _collect_outer_profiles(nc)
                        break

        if chosen:
            chosen = _clean_section_loops(chosen)
        for prof in chosen:
            sig = _profile_signature(prof)
            # Coalesce with previous slab if identical contour and contiguous elevation
            if (
                raw_slabs
                and raw_slabs[-1]["sig"] == sig
                and abs(raw_slabs[-1]["h1"] - h0) <= _LEVEL_TOL
            ):
                raw_slabs[-1]["h1"] = h1
            else:
                raw_slabs.append({"sig": sig, "profile": prof, "h0": h0, "h1": h1})

    # Emit IR nodes
    nodes: List[Dict[str, Any]] = []
    node_idx = 0

    def _next_id(prefix: str) -> str:
        nonlocal node_idx
        node_idx += 1
        return f"{prefix}{node_idx}"

    for sl in raw_slabs:
        depth = sl["h1"] - sl["h0"]
        h_mid = 0.5 * (sl["h0"] + sl["h1"])
        sk_id = _next_id("sk_slab_")
        ex_id = _next_id("boss_slab_")
        plane_obj: Dict[str, Any] = {"datum": datum, "prefer_plane": True}
        sk_node: Dict[str, Any] = {
            "id": sk_id,
            "type": "sketch",
            "ref": plane_obj,
            "profile": sl["profile"],
        }
        if abs(h_mid) > 1e-7:
            plane_obj["offset"] = round(h_mid, precision)
            sk_node["frame"] = _datum_frame(spec, h_mid, precision)
        nodes.append(sk_node)
        nodes.append({
            "id": ex_id,
            "type": "extrude",
            "sketch": sk_id,
            "operation": "boss",
            "end": "mid_plane",
            "depth": round(depth, precision),
        })
    slab_count = len(raw_slabs)

    # Emit non-circular pocket / slot cuts
    pockets_out: List[Dict[str, Any]] = []
    for pk in pockets_map.values():
        h_min, h_max = pk["h_min"], pk["h_max"]
        span = h_max - h_min
        if span <= _LEVEL_TOL:
            continue
        h_mid = 0.5 * (h_min + h_max)
        sk_id = _next_id("sk_pocket_")
        cut_id = _next_id("cut_pocket_")
        plane_obj = {"datum": datum, "prefer_plane": True}
        sk_pk: Dict[str, Any] = {
            "id": sk_id,
            "type": "sketch",
            "ref": plane_obj,
            "profile": pk["profile"],
        }
        if abs(h_mid) > 1e-7:
            plane_obj["offset"] = round(h_mid, precision)
            sk_pk["frame"] = _datum_frame(spec, h_mid, precision)
        nodes.append(sk_pk)
        cut_node: Dict[str, Any] = {
            "id": cut_id,
            "type": "extrude",
            "sketch": sk_id,
            "operation": "cut",
            "end": "through_all_both" if pk["through"] else "mid_plane",
        }
        if not pk["through"]:
            cut_node["depth"] = round(span, precision)
        nodes.append(cut_node)
        pockets_out.append({
            "primitive_count": len(pk["profile"]),
            "through": pk["through"],
            "span": [round(h_min, precision), round(h_max, precision)],
        })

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
        sk_h: Dict[str, Any] = {
            "id": sk_id,
            "type": "sketch",
            "ref": plane_obj,
            "profile": [{
                "kind": "circle",
                "cx": hole["cx"],
                "cy": hole["cy"],
                "diameter": hole["diameter"],
            }],
        }
        if abs(h_mid) > 1e-7:
            plane_obj["offset"] = round(h_mid, precision)
            sk_h["frame"] = _datum_frame(spec, h_mid, precision)
        nodes.append(sk_h)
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
        axial_holes_out.append({
            "cx": hole["cx"],
            "cy": hole["cy"],
            "diameter": hole["diameter"],
            "through": is_through,
            "span": [round(h_min, precision), round(h_max, precision)],
        })

    # Detect orthogonal transverse circular holes along the other two canonical axes
    transverse_holes_out: List[Dict[str, Any]] = []
    transverse_cyl_face_ids: Set[Any] = set()
    for other_ax in ("x", "y", "z"):
        if other_ax == principal:
            continue
        ospec = _AXIS_SPECS[other_ax]
        o_vec = ospec["axis"]
        o_datum = ospec["datum"]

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
                fc = _loop_as_full_circle(lp, ospec)
                if fc is not None:
                    wall_inner_circles.add(_circle_key(fc[0], fc[1], fc[2]))
                else:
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
            transverse_cyl_face_ids.add(f.get("i"))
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
            sk_xh: Dict[str, Any] = {
                "id": sk_id,
                "type": "sketch",
                "ref": plane_obj,
                "profile": [{
                    "kind": "circle",
                    "cx": th["cx"],
                    "cy": th["cy"],
                    "diameter": th["diameter"],
                }],
            }
            if abs(h_mid) > 1e-7:
                plane_obj["offset"] = round(h_mid, precision)
                sk_xh["frame"] = _datum_frame(ospec, h_mid, precision)
            nodes.append(sk_xh)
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

    # Face accounting & transition face detection (fillets/chamfers)
    explained_faces: List[Any] = []
    fillet_transitions: List[Dict[str, Any]] = []
    chamfer_transitions: List[Dict[str, Any]] = []
    unexplained_faces: List[Any] = []
    face_kind_counts: Dict[str, int] = {}
    drafted_planar_face_count = 0

    for f in faces:
        fi = f.get("i")
        planar = bool(f.get("planar"))
        kind = str(f.get("kind") or ("plane" if planar else "other"))
        face_kind_counts[kind] = face_kind_counts.get(kind, 0) + 1
        n = _vec3(f.get("normal"))
        if planar and n is not None:
            max_comp = max(abs(n[0]), abs(n[1]), abs(n[2]))
            if 0.9659 <= max_comp < 0.9999:
                drafted_planar_face_count += 1
            dn = abs(_dot(n, axis_vec))
            if dn >= _DOT_PARALLEL or dn <= _DOT_PERP:
                explained_faces.append(fi)
            else:
                chamfer_transitions.append({
                    "face_index": fi,
                    "kind": "plane_tilted",
                    "area": f.get("area"),
                    "normal": f.get("normal"),
                    "point": f.get("point"),
                })
        elif fi in axial_cyl_face_ids or fi in transverse_cyl_face_ids:
            explained_faces.append(fi)
        elif kind in ("torus", "cylinder"):
            fillet_transitions.append({
                "face_index": fi,
                "kind": kind,
                "radius": f.get("radius"),
                "area": f.get("area"),
                "point": f.get("point"),
            })
        elif kind == "cone":
            chamfer_transitions.append({
                "face_index": fi,
                "kind": "cone",
                "area": f.get("area"),
                "point": f.get("point"),
            })
        else:
            unexplained_faces.append(fi)

    total_f = len(faces)
    transition_count = len(fillet_transitions) + len(chamfer_transitions)
    face_accounting = {
        "total_faces": total_f,
        "explained_count": len(explained_faces),
        "transition_count": transition_count,
        "unexplained_count": len(unexplained_faces),
        "explained_ratio": round(len(explained_faces) / total_f, 4) if total_f > 0 else 0.0,
        "unexplained_faces": unexplained_faces,
    }

    ir_draft: Optional[Dict[str, Any]] = None
    validation_errors: List[str] = []
    if nodes and slab_count > 0:
        ir_draft = {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": name,
            "units": "meters",
            "prefer_plane": True,
            "nodes": nodes,
        }
        validation_errors = _validate_ir_draft(ir_draft)
    else:
        validation_errors = ["no_closed_25d_slabs"]

    # v0.18.4 (P0-5): Lightweight geometric feasibility self-check before returning status="OK".
    # Catch degenerate sketch contours or low B-rep face coverage so callers are never misled by bare OK.
    feasibility_warnings: List[str] = []
    if ir_draft is not None:
        for nd in ir_draft.get("nodes") or []:
            if nd.get("type") != "sketch":
                continue
            prof = nd.get("profile") or []
            if not prof:
                feasibility_warnings.append(f"degenerate_sketch:{nd.get('id')}:empty_profile")
                continue
            xs: List[float] = []
            ys: List[float] = []
            for seg in prof:
                if not isinstance(seg, dict):
                    continue
                kind = seg.get("kind")
                if kind == "rectangle":
                    w = float(seg.get("width", 0.0) or 0.0)
                    h = float(seg.get("height", 0.0) or 0.0)
                    cx = float(seg.get("cx", 0.0) or 0.0)
                    cy = float(seg.get("cy", 0.0) or 0.0)
                    if w > 0 and h > 0:
                        xs.extend([cx - w / 2.0, cx + w / 2.0])
                        ys.extend([cy - h / 2.0, cy + h / 2.0])
                elif kind == "circle":
                    r = float(seg.get("radius", 0.0) or 0.0) or (float(seg.get("diameter", 0.0) or 0.0) / 2.0)
                    cx = float(seg.get("cx", 0.0) or 0.0)
                    cy = float(seg.get("cy", 0.0) or 0.0)
                    if r > 0:
                        xs.extend([cx - r, cx + r])
                        ys.extend([cy - r, cy + r])
                elif kind == "spline":
                    pts = seg.get("points") or seg.get("control_points") or []
                    if isinstance(pts, list):
                        if pts and isinstance(pts[0], (list, tuple)):
                            for pt in pts:
                                if len(pt) >= 2:
                                    xs.append(float(pt[0])); ys.append(float(pt[1]))
                        elif len(pts) >= 4:
                            for idx in range(0, len(pts) - 1, 2):
                                xs.append(float(pts[idx])); ys.append(float(pts[idx + 1]))
                else:
                    for kx, ky in (("x1", "y1"), ("x2", "y2"), ("xm", "ym"), ("cx", "cy")):
                        if isinstance(seg.get(kx), (int, float)) and isinstance(seg.get(ky), (int, float)):
                            xs.append(float(seg[kx]))
                            ys.append(float(seg[ky]))
            if not xs or (max(xs) - min(xs) < 1e-7 and max(ys) - min(ys) < 1e-7):
                feasibility_warnings.append(f"degenerate_sketch:{nd.get('id')}:zero_extent")
    if total_f >= 10 and face_accounting.get("explained_ratio", 0.0) < 0.70:
        feasibility_warnings.append(
            f"low_face_coverage:{face_accounting['explained_count']}/{total_f} "
            f"({face_accounting['explained_ratio']:.1%} < 70%)"
        )
    if feasibility_warnings:
        warnings.extend(feasibility_warnings)

    # Fail-closed status: never return bare "OK" when unsupported edges, open loops, or feasibility issues occurred!
    if open_loops or unsupported_edges > 0:
        if ir_draft is None:
            status = "UNSUPPORTED_GEOMETRY"
        else:
            status = "PARTIAL"
        if not validation_errors:
            validation_errors.append(
                f"open_or_unsupported_loops: {len(open_loops)} open loop(s), {unsupported_edges} unsupported edge(s)"
            )
    elif validation_errors:
        status = "DRAFT_WITH_WARNINGS"
    elif feasibility_warnings:
        status = "NEEDS_REVIEW"
    else:
        status = "OK"

    diagnosis_hint: Optional[str] = None
    if status != "OK":
        hint_parts: List[str] = []
        if drafted_planar_face_count > 0:
            hint_parts.append(f"{drafted_planar_face_count} drafted planar face(s) (~0.8°-15° off principal axes)")
        if face_kind_counts.get("bspline", 0) > 0:
            hint_parts.append(f"{face_kind_counts['bspline']} bspline/freeform face(s)")
        if unsupported_edge_breakdown:
            bd_str = ", ".join(f"{k}={v}" for k, v in sorted(unsupported_edge_breakdown.items()))
            hint_parts.append(f"unsupported edges ({bd_str})")
        if open_loops:
            hint_parts.append(f"{len(open_loops)} open loop(s)")
        if not hint_parts and feasibility_warnings:
            hint_parts.extend(feasibility_warnings[:2])
        if hint_parts:
            diagnosis_hint = "; ".join(hint_parts) + "."

    return {
        "status": status,
        "body_index": body_index,
        "principal_axis": principal,
        "datum": datum,
        "axis_coverage_ratio": coverage,
        "axis_scores": axis_scores,
        "levels": [round(x, precision) for x in levels],
        "slab_count": slab_count,
        "axial_holes": axial_holes_out,
        "pockets": pockets_out,
        "transverse_holes": transverse_holes_out,
        "detected_transitions": {
            "fillets": fillet_transitions,
            "chamfers": chamfer_transitions,
        },
        "face_accounting": face_accounting,
        "face_kind_counts": face_kind_counts,
        "drafted_planar_face_count": drafted_planar_face_count,
        "open_loops": open_loops,
        "unsupported_edge_count": unsupported_edges,
        "unsupported_edge_breakdown": unsupported_edge_breakdown,
        "diagnosis_hint": diagnosis_hint,
        "warnings": warnings,
        "ir_draft": ir_draft,
        "validation_errors": validation_errors,
    }


def decompose_25d(
    loops_data: Dict[str, Any],
    name: str = "decomposed_25d",
    precision: int = 6,
    body_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Decompose B-rep face/loop geometry into a 2.5D Feature Graph IR draft.

    Supports multibody parts: if ``body_index`` is given, decomposes only that body;
    if ``body_index`` is None and multiple distinct ``body_index`` values exist,
    decomposes each body independently and returns ``multibody=True, bodies=[...]``.
    """
    faces = loops_data.get("faces") or []
    if body_index is not None:
        filtered = [f for f in faces if f.get("body_index", 0) == body_index]
        return _decompose_single_body(filtered, name=f"{name}_body{body_index}", precision=precision, body_index=body_index)

    body_ids = sorted({int(f.get("body_index", 0)) for f in faces})
    if len(body_ids) <= 1:
        res = _decompose_single_body(faces, name=name, precision=precision, body_index=body_ids[0] if body_ids else None)
        res["multibody"] = False
        res["body_count"] = len(body_ids)
        return res

    bodies_out: List[Dict[str, Any]] = []
    for bid in body_ids:
        bfaces = [f for f in faces if int(f.get("body_index", 0)) == bid]
        bodies_out.append(_decompose_single_body(bfaces, name=f"{name}_body{bid}", precision=precision, body_index=bid))

    all_ok = all(b.get("status") == "OK" for b in bodies_out)
    any_ok = any(b.get("status") == "OK" for b in bodies_out)
    return {
        "status": "OK" if all_ok else ("PARTIAL" if any_ok else "FAILED"),
        "multibody": True,
        "body_count": len(body_ids),
        "bodies": bodies_out,
        "ir_draft": bodies_out[0].get("ir_draft") if bodies_out else None,
        "validation_errors": [e for b in bodies_out for e in (b.get("validation_errors") or [])],
    }
