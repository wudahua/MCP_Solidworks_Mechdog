"""Reference resolver — the make-or-break module. Semantic refs -> concrete selectors.

Resolves references against LIVE geometry using the existing read-only analyze_model tool.
This is index-based selection (ADR-033, KNOWN-LIMITATIONS #6): the resolver returns face/edge
INDICES that create_sketch(on_face, face_index) / extrude_feature(up_to_face_index) /
add_edge_feature(edge_indices) select directly — no fragile coordinate pick.

v0-exp selectors (deliberately narrow; B = general 3D->sketch-2D mapping is P1.5):
  - top_face: among PLANAR, upward-facing faces (normal . +Y >= 0.9), the one with the greatest
    centroid Y. Deterministic and independent of the actual extrude/cut direction (so it is not
    fooled by SolidWorks' direction quirks, KNOWN-LIMITATIONS #19). v0 has a single body, so
    "the top face of node n" == the body's top face.
  - center: the box is built CENTERED ON THE MODEL ORIGIN, so the origin projects onto the
    top-face plane at the face centre, and a sketch-on-face seeds its 2D origin there -> center
    maps to sketch (0, 0).

v0.5 GEOMETRIC ANCHORS (hybrid decision with the user, 2026-07-04 — see feature-graph.schema.json
reference_model): a 3D point recorded from the ORIGINAL part's analyze read, matched
deterministically against the REBUILT geometry:
  - face anchor ('near' on the target face's plane): plane-containment match — planar faces whose
    plane contains 'near' within _PLANE_TOL; >1 DISTINCT plane matching => REFERENCE_AMBIGUOUS
    (coplanar faces are interchangeable for an up-to-surface, so among them the nearest
    representative point wins).
  - edge anchor ('near' at the target edge's midpoint): tolerance-ball nearest-mid match —
    exactly one edge mid within _EDGE_TOL, else REFERENCE_UNRESOLVED / REFERENCE_AMBIGUOUS.
Anchors are exact for fresh-doc replay (same geometry => same mids, 1µm rounding grid) but NOT
durable across edits — the honest limitation that feeds P1.3. The optional 'hint' field is
NEVER read here (P1.3 data collection only).
"""
import json
import math

from .errors import FeatureError

_UP = (0.0, 1.0, 0.0)   # SolidWorks default "up" axis (+Y). v0-exp binds 'top' to global +Y.
_NORMAL_TOL = 0.9       # a face counts as "upward" when normal . up >= this
_TIE_EPS = 1e-6         # two upward faces this close in height => ambiguous
_PLANE_TOL = 1e-5       # anchor->plane distance for a face-anchor match (10x the 1µm grid)
_EDGE_TOL = 1e-4        # anchor->mid distance ball for an edge-anchor match (0.1 mm)


def resolve_top_face(port, state_version, node_id=None, target_normal=None):
    """Return (face_index, info) for the semantic 'top' face (default +Y, or the parent box's
    extrusion normal when target_normal is supplied, e.g. +Z for box(front)). Raises FeatureError on
    REFERENCE_UNRESOLVED (no matching planar face / analyze failed) or REFERENCE_AMBIGUOUS (a tie)."""
    resp = port.execute("analyze_model", {"analysis_type": "faces", "name": ""}, state_version)
    if resp.get("status") != "COMPLETED":
        err = resp.get("error") or {}
        raise FeatureError("analyze_model(faces) failed: %s" % err.get("message"),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step="resolve_top_face")

    feats = (resp.get("cadState") or {}).get("features") or []
    if not feats:
        raise FeatureError("analyze_model(faces) returned no face data (is there a solid body?)",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step="resolve_top_face")
    try:
        data = json.loads(feats[0])
    except Exception as ex:
        raise FeatureError("could not parse analyze_model(faces) payload: %s" % ex,
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step="resolve_top_face")

    tn = target_normal if (isinstance(target_normal, (list, tuple)) and len(target_normal) == 3) else _UP
    candidates = []  # (proj_coord, face_index, face)
    for f in data.get("faces") or []:
        if not f.get("planar"):
            continue
        n = f.get("normal")
        p = f.get("point")
        if not (isinstance(n, list) and isinstance(p, list) and len(n) >= 3 and len(p) >= 3):
            continue
        dot = n[0] * tn[0] + n[1] * tn[1] + n[2] * tn[2]
        if dot >= _NORMAL_TOL:
            proj = p[0] * tn[0] + p[1] * tn[1] + p[2] * tn[2]
            candidates.append((proj, int(f.get("i", -1)), f))

    if not candidates:
        raise FeatureError("no upward-facing planar face found — a 'top face' could not be resolved",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step="resolve_top_face")

    candidates.sort(key=lambda c: c[0], reverse=True)
    top_coord, top_i, top_face = candidates[0]
    if top_i < 0:
        raise FeatureError("resolved top face has no valid index",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step="resolve_top_face")
    if len(candidates) > 1 and abs(candidates[1][0] - top_coord) < _TIE_EPS:
        raise FeatureError("top face is ambiguous — multiple upward faces at the same height",
                           code="REFERENCE_AMBIGUOUS", node_id=node_id, step="resolve_top_face")

    return top_i, {"face_index": top_i, "centroid_y": top_coord, "point": top_face.get("point")}


def resolve_center_on_face(face_info):
    """Resolve position 'center' to sketch-2D coords. v0-exp: origin-centered box -> sketch (0, 0).
    (General 3D point -> sketch-2D projection for non-origin faces is deferred to P1.5 / option B.)"""
    return (0.0, 0.0)


def _analyze_payload(port, state_version, analysis_type, node_id, step):
    """Run read-only analyze_model(analysis_type) through the port and parse its JSON payload.
    v0.5.13: Caches full 'edges' reads per (port, state_version) so multi-edge resolutions within
    the same immutable state_version avoid redundant 800+ edge COM traversals."""
    cache = None
    if analysis_type == "edges":
        cache = getattr(port, "_mechdog_edges_cache", None)
        if isinstance(cache, dict) and state_version in cache:
            return cache[state_version]

    resp = port.execute("analyze_model", {"analysis_type": analysis_type, "name": ""}, state_version)
    if resp.get("status") != "COMPLETED":
        err = resp.get("error") or {}
        raise FeatureError("analyze_model(%s) failed: %s" % (analysis_type, err.get("message")),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    feats = (resp.get("cadState") or {}).get("features") or []
    if not feats:
        raise FeatureError("analyze_model(%s) returned no data (is there a solid body?)" % analysis_type,
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    try:
        parsed = json.loads(feats[0])
    except Exception as ex:
        raise FeatureError("could not parse analyze_model(%s) payload: %s" % (analysis_type, ex),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    if analysis_type == "edges":
        try:
            if not isinstance(cache, dict):
                cache = {}
                setattr(port, "_mechdog_edges_cache", cache)
            if len(cache) >= 8:
                cache.clear()
            cache[state_version] = parsed
        except Exception:
            pass
    return parsed


def _dist3(a, b):
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _face_resolution(face, resolution, near=None, plane_distance=None, coplanar_candidates=None):
    """Auditable face evidence for compiler node_log, never just a bare index."""
    n, p = face.get("normal"), face.get("point")
    info = {
        "resolution": resolution,
        "face_index": int(face["i"]),
        "normal": n,
        "point": p,
        "d": sum(n[i] * p[i] for i in range(3)) if (isinstance(n, list) and isinstance(p, list) and len(n) >= 3 and len(p) >= 3) else None,
        "area": face.get("area"),
    }
    if near is not None:
        info["near"] = list(near)
        info["distance"] = _dist3(near, p)
    if plane_distance is not None:
        info["plane_distance"] = plane_distance
    if coplanar_candidates is not None:
        info["coplanar_candidates"] = coplanar_candidates
    return info


def _point_bbox_dist(pt, bbox):
    """Distance from 3D point pt to finite axis-aligned bbox [minx,miny,minz,maxx,maxy,maxz]."""
    if not (isinstance(bbox, (list, tuple)) and len(bbox) >= 6):
        return 0.0
    dx = max(float(bbox[0]) - float(pt[0]), 0.0, float(pt[0]) - float(bbox[3]))
    dy = max(float(bbox[1]) - float(pt[1]), 0.0, float(pt[1]) - float(bbox[4]))
    dz = max(float(bbox[2]) - float(pt[2]), 0.0, float(pt[2]) - float(bbox[5]))
    return (dx * dx + dy * dy + dz * dz) ** 0.5


def _norm3(v):
    if not (isinstance(v, (list, tuple)) and len(v) >= 3):
        return None
    x, y, z = float(v[0]), float(v[1]), float(v[2])
    n = (x * x + y * y + z * z) ** 0.5
    if n < 1e-12:
        return None
    return (x / n, y / n, z / n)


def resolve_face_by_anchor(port, state_version, anchor, node_id=None, allow_nearest_non_planar=False):
    """Resolve {face_index:N} OR {near:[x,y,z]} to a planar face with full evidence.

    A direct face_index is useful when the original analyze read already has stable topology.
    The near form retains plane-containment matching: coplanar faces are interchangeable for an
    up-to-surface; distinct matching planes are ambiguous. Missing/malformed geometry fails closed.
    A legacy bare near vector remains accepted for existing callers/tests."""
    step = "resolve_face_by_anchor"
    face_index = anchor.get("face_index") if isinstance(anchor, dict) else None
    near = anchor.get("near") if isinstance(anchor, dict) else anchor
    if face_index is not None and near is not None:
        raise FeatureError("face anchor face_index and near are mutually exclusive",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    data = _analyze_payload(port, state_version, "faces", node_id, step)
    faces = data.get("faces") or []

    if face_index is not None:
        selected = next((f for f in faces if f.get("i") == face_index), None)
        if selected is None:
            raise FeatureError("face_index %r not found in analyze_model(faces)"
                               % (face_index,), code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        n, p = selected.get("normal"), selected.get("point")
        if selected.get("planar"):
            if not (isinstance(n, list) and isinstance(p, list) and len(n) >= 3 and len(p) >= 3):
                raise FeatureError("face_index %r did not resolve to a planar face with complete geometry"
                                   % (face_index,), code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
            return int(face_index), _face_resolution(selected, "face_index")
        # v0.4.2: Allow non-planar faces (e.g. cylinder for up_to_surface) via explicit face_index.
        return int(face_index), {
            "method": "face_index",
            "face_index": int(face_index),
            "kind": selected.get("kind") or "non_planar",
            "radius": selected.get("radius"),
            "axis": selected.get("axis"),
            "area": selected.get("area"),
        }

    if not (isinstance(near, (list, tuple)) and len(near) >= 3):
        raise FeatureError("face anchor requires exactly one of face_index or near",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    want_kind = str(anchor.get("kind") or "").strip().lower() if isinstance(anchor, dict) else ""
    want_dir = _norm3(anchor.get("dir") or anchor.get("normal")) if isinstance(anchor, dict) else None

    # v0.4.2: Cylindrical face anchor support (explicit kind='cylinder', or fallback when no planar face matches).
    def _match_cylinders():
        cyl_hits = []
        want_r = anchor.get("radius") if isinstance(anchor, dict) else None
        for f in faces:
            if f.get("kind") != "cylinder":
                continue
            origin = f.get("origin") or f.get("point")
            axis = f.get("axis")
            rad = f.get("radius")
            if not (isinstance(origin, list) and len(origin) >= 3
                    and isinstance(axis, list) and len(axis) >= 3
                    and isinstance(rad, (int, float))):
                continue
            if want_r is not None and abs(float(rad) - float(want_r)) > _PLANE_TOL * 2.0:
                continue
            d_axis = _point_axis_distance(near, origin, axis)
            rad_err = abs(d_axis - float(rad))
            if rad_err <= _PLANE_TOL:
                fpt = f.get("point")
                pt_dist = _dist3(near, fpt) if (isinstance(fpt, list) and len(fpt) >= 3) else float("inf")
                bbox_dist = _point_bbox_dist(near, f.get("bbox"))
                cyl_hits.append((rad_err, bbox_dist, pt_dist, int(f.get("i", -1)), f))
        return cyl_hits

    def _pick_cylinder_hit(cyl_hits):
        cyl_hits.sort(key=lambda x: (x[0], round(x[1], 5), x[2]))
        disambiguated_by = None
        cands = [x[3] for x in cyl_hits]
        if len(cyl_hits) > 1 and abs(cyl_hits[0][0] - cyl_hits[1][0]) < 1e-6:
            by_box = sorted(cyl_hits, key=lambda x: (round(x[1], 5), x[2], x[0]))
            if abs(by_box[1][1] - by_box[0][1]) > 1e-4:
                cyl_hits = by_box
                disambiguated_by = "finite_bbox"
            elif by_box[0][2] < float("inf") and (by_box[1][2] - by_box[0][2]) > 1e-4:
                cyl_hits = by_box
                disambiguated_by = "nearest_point"
            else:
                raise FeatureError("cylinder face anchor %s matched %d faces (candidate_face_indices=%s) — ambiguous"
                                   % (list(near), len(cyl_hits), cands),
                                   code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
        best_c = cyl_hits[0]
        ev = {
            "method": "near_cylinder",
            "face_index": best_c[3],
            "kind": "cylinder",
            "radius": best_c[4].get("radius"),
            "axis": best_c[4].get("axis"),
            "radial_error": best_c[0],
            "bbox_distance": round(best_c[1], 6),
        }
        if disambiguated_by:
            ev["disambiguated_by"] = disambiguated_by
            ev["point_distance"] = best_c[2]
            ev["candidate_face_indices"] = cands
        return best_c[3], ev

    def _match_cones():
        cone_hits = []
        for f in faces:
            if f.get("kind") != "cone":
                continue
            origin = f.get("origin")
            axis = _norm3(f.get("axis"))
            rad = f.get("radius")
            ha = f.get("half_angle")
            if not (isinstance(origin, list) and len(origin) >= 3 and axis is not None
                    and isinstance(rad, (int, float)) and isinstance(ha, (int, float))):
                continue
            vx, vy, vz = float(near[0]) - float(origin[0]), float(near[1]) - float(origin[1]), float(near[2]) - float(origin[2])
            axial = vx * axis[0] + vy * axis[1] + vz * axis[2]
            rx, ry, rz = vx - axial * axis[0], vy - axial * axis[1], vz - axial * axis[2]
            radial = (rx * rx + ry * ry + rz * rz) ** 0.5
            import math as _m
            expected_r = max(0.0, float(rad) + axial * _m.tan(float(ha)))
            cone_err = abs(radial - expected_r) * _m.cos(float(ha))
            if cone_err <= _PLANE_TOL * 2.0:
                sign_pen = 0
                if want_dir is not None and f.get("normal"):
                    fn = _norm3(f["normal"])
                    if fn is not None:
                        dp = fn[0] * want_dir[0] + fn[1] * want_dir[1] + fn[2] * want_dir[2]
                        if abs(dp) < 0.80:
                            continue
                        sign_pen = 0 if dp >= 0.80 else 1
                fpt = f.get("point")
                pt_dist = _dist3(near, fpt) if (isinstance(fpt, list) and len(fpt) >= 3) else float("inf")
                bbox_dist = _point_bbox_dist(near, f.get("bbox"))
                cone_hits.append((sign_pen, cone_err, bbox_dist, pt_dist, int(f.get("i", -1)), f))
        return cone_hits

    def _pick_cone_hit(cone_hits):
        if want_dir is not None and any(x[0] == 0 for x in cone_hits):
            cone_hits = [x for x in cone_hits if x[0] == 0]
        cone_hits.sort(key=lambda x: (x[0], round(x[2], 5), x[1], x[3]))
        if len(cone_hits) > 1 and abs(cone_hits[0][2] - cone_hits[1][2]) < 1e-4 and abs(cone_hits[0][3] - cone_hits[1][3]) < 1e-4:
            cands = [x[4] for x in cone_hits]
            raise FeatureError("cone face anchor %s matched %d faces (candidate_face_indices=%s) — ambiguous"
                               % (list(near), len(cone_hits), cands),
                               code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
        bc = cone_hits[0]
        return bc[4], {
            "method": "near_cone",
            "face_index": bc[4],
            "kind": "cone",
            "cone_error": round(bc[1], 6),
            "bbox_distance": round(bc[2], 6),
        }

    if want_kind == "cylinder":
        cyl_hits = _match_cylinders()
        if not cyl_hits:
            raise FeatureError("no cylindrical face matched anchor %s within %g m"
                               % (list(near), _PLANE_TOL),
                               code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        return _pick_cylinder_hit(cyl_hits)

    if want_kind == "cone":
        cone_hits = _match_cones()
        if not cone_hits:
            raise FeatureError("no conical face matched anchor %s within %g m"
                               % (list(near), _PLANE_TOL * 2.0),
                               code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        return _pick_cone_hit(cone_hits)

    matches = []  # (sign_pen, bbox_dist, euclidean_dist_to_point, face_index, plane_key, plane_distance, face)
    for f in faces:
        if not f.get("planar"):
            continue
        n = f.get("normal")
        p = f.get("point")
        if not (isinstance(n, list) and isinstance(p, list) and len(n) >= 3 and len(p) >= 3):
            continue
        n_unit = _norm3(n)
        if n_unit is None:
            continue
        plane_dist = abs((near[0] - p[0]) * n_unit[0] + (near[1] - p[1]) * n_unit[1] + (near[2] - p[2]) * n_unit[2])
        if plane_dist <= _PLANE_TOL:
            sign_pen = 0
            if want_dir is not None:
                ndot = n_unit[0] * want_dir[0] + n_unit[1] * want_dir[1] + n_unit[2] * want_dir[2]
                if abs(ndot) < 0.85:
                    continue
                sign_pen = 0 if ndot >= 0.85 else 1
            bbox_dist = _point_bbox_dist(near, f.get("bbox"))
            nn = tuple(round(c, 3) for c in n_unit)
            d_signed = round(near[0] * n_unit[0] + near[1] * n_unit[1] + near[2] * n_unit[2], 5)
            plane_key = (nn, d_signed) if want_dir is not None else (tuple(round(abs(c), 3) for c in n_unit), round(abs(d_signed), 5))
            matches.append((sign_pen, bbox_dist, _dist3(near, p), int(f.get("i", -1)), plane_key, plane_dist, f))

    if want_dir is not None and any(m[0] == 0 for m in matches):
        matches = [m for m in matches if m[0] == 0]

    if not matches:
        # Fallback: try cylindrical / conical face when kind was not forced to 'plane'
        if want_kind != "plane":
            cyl_hits = _match_cylinders()
            if cyl_hits:
                return _pick_cylinder_hit(cyl_hits)
            cone_hits = _match_cones()
            if cone_hits:
                return _pick_cone_hit(cone_hits)
        # v0.26.5: Fallback for non-planar freeform faces (bspline/cone/torus/sphere, e.g. split_line / delete_face)
        if want_kind not in ("plane", "cylinder", "cone"):
            np_hits = []
            np_all = []
            for f in faces:
                if f.get("planar"):
                    continue
                p = f.get("point")
                if not (isinstance(p, list) and len(p) >= 3):
                    continue
                d = _dist3(near, p)
                fi = int(f.get("i", -1))
                if fi >= 0:
                    np_all.append((d, fi, f))
                if d <= 0.005:
                    np_hits.append((d, fi, f))
            if np_hits:
                np_hits.sort(key=lambda x: x[0])
                best_np = np_hits[0]
                if best_np[1] >= 0:
                    return best_np[1], _face_resolution(
                        best_np[2], "near_non_planar", near=near, plane_distance=best_np[0],
                        coplanar_candidates=len(np_hits),
                    )
            if np_all:
                np_all.sort(key=lambda x: x[0])
                if (np_all[0][0] <= 0.015 and (len(np_all) == 1 or (np_all[1][0] - np_all[0][0]) >= 0.003)) or (
                    allow_nearest_non_planar and np_all[0][0] <= 0.025
                ):
                    best_np = np_all[0]
                    return best_np[1], _face_resolution(
                        best_np[2], "near_non_planar_wide", near=near, plane_distance=best_np[0],
                        coplanar_candidates=1,
                    )
        raise FeatureError("no planar face's plane contains the anchor point %s — the up-to face "
                           "could not be resolved" % (list(near),),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    matches.sort(key=lambda m: (m[0], round(m[1], 6), m[2]))
    distinct_planes = set(m[4] for m in matches)
    if len(distinct_planes) > 1:
        best_pk = matches[0][4]
        other_min_bbox = min(m[1] for m in matches if m[4] != best_pk)
        if not (matches[0][1] <= 1e-3 and other_min_bbox > 5e-3):
            cand_scores = [
                {"face_index": m[3], "bbox_dist": round(m[1], 6), "plane_dist": round(m[5], 6), "sign_pen": m[0]}
                for m in matches[:8]
            ]
            cand_ids = [m[3] for m in matches]
            raise FeatureError("face anchor %s matches faces on %d DISTINCT planes (candidate_face_indices=%s, scores=%s) — ambiguous; pass face_index to disambiguate"
                               % (list(near), len(distinct_planes), cand_ids, cand_scores),
                               code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
        matches = [m for m in matches if m[4] == best_pk]
    match = matches[0]
    idx = match[3]
    if idx < 0:
        raise FeatureError("anchored face has no valid index",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    ev = _face_resolution(match[6], "near_plane", near=near, plane_distance=match[5],
                          coplanar_candidates=len(matches))
    ev["bbox_distance"] = round(match[1], 6)
    if want_dir is not None:
        ev["normal_matched"] = (match[0] == 0)
    return idx, ev


_DATUM_AXIS = {"front": (0.0, 0.0, 1.0), "top": (0.0, 1.0, 0.0), "right": (1.0, 0.0, 0.0)}


def resolve_face_on_plane(port, state_version, datum, offset, node_id=None,
                          preferred_normal=None, near_point=None):
    """An EXISTING planar face lying ON the (datum, offset) plane -> face index, or None.

    When preferred_normal is given, prefers faces whose outward normal aligns with it (dot > 0.9)
    so offset sketches avoid landing on opposite-normal coplanar patches. When near_point is given,
    breaks ties by finite bbox distance before falling back to largest face area."""
    try:
        data = _analyze_payload(port, state_version, "faces", node_id, "resolve_face_on_plane")
    except FeatureError:
        return None  # e.g. first sketch, no solid body yet
    axis = _DATUM_AXIS[datum]
    pref_n = _norm3(preferred_normal)
    best = None  # (key_tuple, face_index)
    for f in data.get("faces") or []:
        if not f.get("planar"):
            continue
        n = f.get("normal")
        p = f.get("point")
        if not (isinstance(n, list) and isinstance(p, list) and len(n) >= 3 and len(p) >= 3):
            continue
        n_unit = _norm3(n)
        if n_unit is None:
            continue
        if abs(n_unit[0] * axis[0] + n_unit[1] * axis[1] + n_unit[2] * axis[2]) < 0.999:
            continue  # not parallel to the datum
        pos = p[0] * axis[0] + p[1] * axis[1] + p[2] * axis[2]
        if abs(pos - float(offset)) > _PLANE_TOL:
            continue
        area = float(f.get("area") or 0.0)
        idx = int(f.get("i", -1))
        if idx < 0:
            continue
        norm_ok = 0
        if pref_n is not None:
            norm_ok = 0 if (n_unit[0] * pref_n[0] + n_unit[1] * pref_n[1] + n_unit[2] * pref_n[2]) > 0.9 else 1
        bdist = _point_bbox_dist(near_point, f.get("bbox")) if (isinstance(near_point, (list, tuple)) and len(near_point) >= 3) else 0.0
        key = (norm_ok, round(bdist, 5), -area)
        if best is None or key < best[0]:
            best = (key, idx)
    return best[1] if best else None


def _analyze_assembly_payload(port, state_version, analysis_type, component, node_id, step, cache=None, cache_key_override=None):
    """Run read-only analyze_assembly(analysis_type, component) and parse its JSON payload.

    When `cache` (a per-run dict scoped to one compile_and_execute call) is provided,
    results are memoized by (component, analysis_type): mates never mutate component-local
    B-Rep topology or local coordinates, so repeated mate sides on the same component
    avoid redundant SolidWorks COM face/edge enumerations.
    """
    cache_key = (cache_key_override if cache_key_override is not None else component, analysis_type)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    resp = port.execute("analyze_assembly",
                        {"analysis_type": analysis_type, "component": component}, state_version)
    if resp.get("status") != "COMPLETED":
        err = resp.get("error") or {}
        raise FeatureError("analyze_assembly(%s, %s) failed: %s"
                           % (analysis_type, component, err.get("message")),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    feats = (resp.get("cadState") or {}).get("features") or []
    if not feats:
        raise FeatureError("analyze_assembly(%s, %s) returned no data" % (analysis_type, component),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    try:
        payload = json.loads(feats[0])
    except Exception as ex:
        raise FeatureError("could not parse analyze_assembly(%s) payload: %s" % (analysis_type, ex),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    if payload.get("budget_exceeded") is True:
        count_key = "face_count" if analysis_type == "faces" else "edge_count"
        raise FeatureError(
            "analyze_assembly(%s, %s) hit soft budget (elapsed_ms=%s, %s=%s); "
            "partial topology is NOT cached or searched. Use explicit face_index/edge_index anchor escape hatch."
            % (analysis_type, component, payload.get("elapsed_ms"), count_key, payload.get(count_key)),
            code="ASSEMBLY_READ_BUDGET_EXCEEDED", node_id=node_id, step=step)
    if cache is not None:
        cache[cache_key] = payload
    return payload


_FACE_ANCHOR_KINDS = frozenset(("plane", "cylinder", "cone", "sphere", "datum_plane", "swept_surface", "set", "origin"))
_EDGE_ANCHOR_KINDS = frozenset(("line", "circle"))
_DATUM_PLANE_INDEX = {"front": 0, "top": 1, "right": 2}


def _point_axis_distance(p, origin, axis):
    """Distance from point p to the infinite line origin + t*axis (axis unit-ish)."""
    d = [p[i] - origin[i] for i in range(3)]
    t = d[0] * axis[0] + d[1] * axis[1] + d[2] * axis[2]
    proj = [origin[i] + t * axis[i] for i in range(3)]
    return _dist3(p, proj)


def resolve_component_entity_by_anchor(port, state_version, component_name, anchor, node_id=None, cache=None, cache_key_override=None):
    """A mate side's COMPONENT-LOCAL anchor {kind, near} -> ('face'|'edge', index) on that
    component — index-first selection for add_mate (KNOWN-LIMITATIONS #6).

    The anchor coordinates are COMPONENT-LOCAL (the IR generator maps the original mate's
    assembly-space EntityParams through the inverse component transform), which makes them
    transform-invariant: they match the rebuild's component regardless of where it currently
    sits. analyze_assembly(faces|edges, component) reports the same local coords (proven live).

    Match rules by kind (the reader's swMateEntity2ReferenceType_e name, verbatim):
      plane            -> planar faces whose plane contains 'near' (distinct planes = ambiguous;
                          nearest representative point among coplanar wins — coplanar faces are
                          interchangeable constraints);
      cylinder         -> faces reported kind='cylinder' with |dist(near, axis) - radius| <= tol
                          (coaxial same-radius faces group; distinct axes = ambiguous);
      line | circle    -> edges whose MID lies within the anchor ball (exactly one);
      cone | sphere    -> not resolvable yet (loud VOCABULARY/RESOLVER gap, C5)."""
    step = "resolve_component_entity_by_anchor"
    kind = anchor.get("kind")

    # v0.9.0: Direct face_index / edge_index escape hatch (zero analyze_assembly RPCs on 800-face components).
    fi_direct = anchor.get("face_index")
    if isinstance(fi_direct, int) and not isinstance(fi_direct, bool) and fi_direct >= 0:
        return "face", int(fi_direct)
    ei_direct = anchor.get("edge_index")
    if isinstance(ei_direct, int) and not isinstance(ei_direct, bool) and ei_direct >= 0:
        return "edge", int(ei_direct)

    # v0.8.4 (A1/A2) + v0.17.1 (S2): Default datum plane (front=0, top=1, right=2) — zero live RPCs;
    # custom/non-standard datum_plane falls back to planar anchor matching when `near` is provided.
    if kind == "datum_plane":
        datum = anchor.get("datum")
        if datum in _DATUM_PLANE_INDEX:
            return "datum_plane", _DATUM_PLANE_INDEX[datum]
        if isinstance(anchor.get("near"), list) and len(anchor["near"]) >= 3:
            kind = "plane"
        else:
            raise FeatureError(
                "datum_plane anchor requires datum in ('front','top','right') or a geometric 'near' point for custom plane fallback (got %r)" % datum,
                code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    # v0.9.13: Component-level set (for lock mates) and component/@assembly OriginProfileFeature — zero live RPCs.
    if kind == "set":
        return "set", 0
    if kind == "origin":
        return "origin", 0

    near = anchor["near"]
    a_dir = anchor.get("dir")
    a_radius = anchor.get("radius")

    # v0.13.1: @assembly geometric anchors ('plane', 'circle', 'cylinder', 'line') resolved against
    # canonical assembly datum planes (Front/Top/Right) and assembly OriginProfileFeature (zero RPCs).
    if component_name == "@assembly":
        if kind == "plane":
            # Canonical datum planes: Front (z=0, normal [0,0,1])=0, Top (y=0, normal [0,1,0])=1, Right (x=0, normal [1,0,0])=2.
            canonical = (
                ("front", 0, (0.0, 0.0, 1.0), 2),
                ("top", 1, (0.0, 1.0, 0.0), 1),
                ("right", 2, (1.0, 0.0, 0.0), 0),
            )
            hits = []
            for dname, didx, dnorm, axis_i in canonical:
                if abs(float(near[axis_i])) > _PLANE_TOL:
                    continue
                if a_dir is not None:
                    dot = abs(a_dir[0] * dnorm[0] + a_dir[1] * dnorm[1] + a_dir[2] * dnorm[2])
                    if dot < 0.999:
                        continue
                hits.append((dname, didx))
            if len(hits) == 1:
                return "datum_plane", hits[0][1]
            if len(hits) > 1:
                raise FeatureError(
                    "@assembly plane anchor near=%s matches multiple canonical datum planes %s; "
                    "add 'dir' (unit normal) or use {kind:'datum_plane', datum:'front'|'top'|'right'}."
                    % (list(near), [h[0] for h in hits]),
                    code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
            raise FeatureError(
                "@assembly plane anchor near=%s (dir=%s) does not lie on canonical assembly datum planes "
                "(Front z=0, Top y=0, Right x=0). Reference a component face or use datum_plane."
                % (list(near), a_dir),
                code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        if kind in ("circle", "line", "cylinder"):
            if _dist3(near, (0.0, 0.0, 0.0)) <= _EDGE_TOL:
                return "origin", 0
            raise FeatureError(
                "@assembly %s anchor near=%s is not at the assembly origin [0,0,0]. "
                "Top-level '@assembly' has no solid B-Rep edges/cylinders; if this anchor came from a "
                "nested subassembly part, set component='<root_node_id>/<child_name>' or use datum_plane/origin."
                % (kind, list(near)),
                code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        raise FeatureError(
            "@assembly anchor kind %r is not supported (use datum_plane, origin, plane, circle, cylinder, or line)." % kind,
            code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)

    if kind in _EDGE_ANCHOR_KINDS:
        data = _analyze_assembly_payload(port, state_version, "edges", component_name, node_id, step, cache=cache, cache_key_override=cache_key_override)
        in_ball = []
        nearest = None
        edges = data.get("edges") or []
        for e in edges:
            m = e.get("mid")
            if not (isinstance(m, list) and len(m) >= 3):
                continue
            d = _dist3(near, m)
            nearest = d if nearest is None or d < nearest else nearest
            if d <= _EDGE_TOL:
                in_ball.append((d, int(e.get("i", -1)), e))
        # v0.8.4 (A5) / v0.9.12: For circle edges (and interrupted circular arcs, e.g. Concentric68),
        # also accept `near` = circle/arc CENTER with optional radius and axis-direction filtering.
        center_hits_filtered_out = 0
        if not in_ball and kind == "circle":
            for e in edges:
                if e.get("kind") not in ("circle", "arc"):
                    continue
                center = e.get("center")
                if not (isinstance(center, list) and len(center) >= 3):
                    continue
                dc = _dist3(near, center)
                nearest = dc if nearest is None or dc < nearest else nearest
                if dc > _EDGE_TOL:
                    continue
                if a_radius is not None and _is_num(e.get("radius")):
                    if abs(float(e["radius"]) - float(a_radius)) > _PLANE_TOL * 2.0:
                        center_hits_filtered_out += 1
                        continue
                e_ax = e.get("axis")
                if a_dir is not None and isinstance(e_ax, list) and len(e_ax) >= 3:
                    if abs(e_ax[0] * a_dir[0] + e_ax[1] * a_dir[1] + e_ax[2] * a_dir[2]) < 0.995:
                        center_hits_filtered_out += 1
                        continue
                in_ball.append((dc, int(e.get("i", -1)), e))
            # v0.8.6 (A6): On dense threaded fasteners (e.g. two coaxial same-radius circles 25um apart),
            # if the closest center is essentially exact (<1um) and clearly separated (>5um) from the
            # second closest, pick the unique closest center instead of raising REFERENCE_AMBIGUOUS.
            if len(in_ball) > 1:
                in_ball.sort(key=lambda x: x[0])
                if in_ball[0][0] < 1e-6 and (in_ball[1][0] - in_ball[0][0]) > 5e-6:
                    in_ball = [in_ball[0]]
        # v0.8.6 (A4r): For straight line edges (e.g. line-line angle mates), EntityParams stores an
        # arbitrary point on the infinite line (often an endpoint or origin projection), not edge.mid.
        # When mid-ball misses and `dir` is given, match by point-to-line distance + parallel direction.
        if not in_ball and kind == "line" and a_dir is not None:
            for e in edges:
                if e.get("kind") and e.get("kind") != "line":
                    continue
                s, en = e.get("start"), e.get("end")
                if not (isinstance(s, list) and len(s) >= 3 and isinstance(en, list) and len(en) >= 3):
                    continue
                vx, vy, vz = en[0] - s[0], en[1] - s[1], en[2] - s[2]
                vl = (vx * vx + vy * vy + vz * vz) ** 0.5
                if vl <= 1e-12:
                    continue
                ldir = (vx / vl, vy / vl, vz / vl)
                if abs(ldir[0] * a_dir[0] + ldir[1] * a_dir[1] + ldir[2] * a_dir[2]) < 0.995:
                    continue
                dl = _point_axis_distance(near, s, ldir)
                nearest = dl if nearest is None or dl < nearest else nearest
                if dl <= _EDGE_TOL:
                    in_ball.append((dl, int(e.get("i", -1)), e))
        # v0.8.4 (A4): Disambiguate multiple edge hits using dir (line tangent / circle axis) and radius.
        if len(in_ball) > 1 and a_dir is not None:
            narrowed = []
            for d, idx, e in in_ball:
                ev = e.get("axis")
                if ev is None and kind == "line":
                    s, en = e.get("start"), e.get("end")
                    if isinstance(s, list) and len(s) >= 3 and isinstance(en, list) and len(en) >= 3:
                        vx, vy, vz = en[0] - s[0], en[1] - s[1], en[2] - s[2]
                        vl = (vx * vx + vy * vy + vz * vz) ** 0.5
                        if vl > 1e-12:
                            ev = [vx / vl, vy / vl, vz / vl]
                if isinstance(ev, list) and len(ev) >= 3:
                    if abs(ev[0] * a_dir[0] + ev[1] * a_dir[1] + ev[2] * a_dir[2]) >= 0.995:
                        narrowed.append((d, idx, e))
            if narrowed:
                in_ball = narrowed
        if len(in_ball) > 1 and a_radius is not None:
            narrowed = [x for x in in_ball if _is_num(x[2].get("radius")) and abs(float(x[2]["radius"]) - float(a_radius)) <= _PLANE_TOL * 2.0]
            if narrowed:
                in_ball = narrowed
        if not in_ball:
            filt_note = (
                " (%d center match(es) rejected by radius/axis filter)" % center_hits_filtered_out
                if center_hits_filtered_out > 0 else ""
            )
            raise FeatureError("edge anchor %s matched no edge mid%s on '%s' within %g m (nearest %.6f m)%s"
                               % (list(near), " or circle/arc center" if kind == "circle" else "",
                                  component_name, _EDGE_TOL, nearest if nearest is not None else -1, filt_note),
                               code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        if len(in_ball) > 1:
            hint = " (pass exact edge.mid instead of circle center)" if kind == "circle" else ""
            raise FeatureError("edge anchor %s matched %d edges on '%s' — ambiguous%s"
                               % (list(near), len(in_ball), component_name, hint),
                               code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
        return "edge", in_ball[0][1]

    if kind not in _FACE_ANCHOR_KINDS:
        raise FeatureError("anchor kind %r is not resolvable (supported: %s)"
                           % (kind, sorted(_FACE_ANCHOR_KINDS | _EDGE_ANCHOR_KINDS)),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)

    # Optional stored DIRECTION (C7 ground truth from the original mate's EntityParams): the
    # plane NORMAL / cylinder AXIS. A stored point can lie on TWO distinct planes (the 4-1
    # interior-anchor lesson — hit live on 1-1's shaft flat); the direction disambiguates.
    data = _analyze_assembly_payload(port, state_version, "faces", component_name, node_id, step, cache=cache, cache_key_override=cache_key_override)
    matches = []  # (tie_break_dist, face_index, group_key)
    for f in data.get("faces") or []:
        idx = int(f.get("i", -1))
        p = f.get("point")
        if kind == "swept_surface":
            if not (isinstance(p, list) and len(p) >= 3):
                continue
            d = _dist3(near, p)
            if d <= 0.05:
                fk = str(f.get("kind") or "other").lower()
                # Prefer non-planar/non-cylinder freeform faces first
                prio = 0 if fk not in ("plane", "cylinder") else 1
                matches.append(((prio, d), idx, ("swept_surface", idx)))
            continue
        if kind == "plane":
            if not f.get("planar"):
                continue
            n = f.get("normal")
            if not (isinstance(n, list) and isinstance(p, list) and len(n) >= 3 and len(p) >= 3):
                continue
            if a_dir is not None and abs(n[0] * a_dir[0] + n[1] * a_dir[1] + n[2] * a_dir[2]) < 0.999:
                continue  # normal disagrees with the stored one — a different plane
            plane_dist = abs((near[0] - p[0]) * n[0] + (near[1] - p[1]) * n[1] + (near[2] - p[2]) * n[2])
            if plane_dist <= _PLANE_TOL:
                nn = tuple(round(abs(c), 3) for c in n[:3])
                d = round(abs(near[0] * n[0] + near[1] * n[1] + near[2] * n[2]), 5)
                matches.append((_dist3(near, p), idx, (nn, d)))
        elif kind == "cone":
            # S2 (v0.17.1): Conical face anchor matching by axis alignment + distance to cone axis/surface.
            if f.get("kind") != "cone":
                continue
            origin = f.get("origin") or f.get("apex")
            axis = f.get("axis")
            if isinstance(axis, list) and len(axis) >= 3 and a_dir is not None:
                if abs(axis[0] * a_dir[0] + axis[1] * a_dir[1] + axis[2] * a_dir[2]) < 0.995:
                    continue
            matched_dist = None
            if isinstance(origin, list) and len(origin) >= 3 and isinstance(axis, list) and len(axis) >= 3:
                d_axis = _point_axis_distance(near, origin, axis)
                radius = f.get("radius")
                half_angle = f.get("half_angle")
                if _is_num(radius) and _is_num(half_angle):
                    t_proj = sum((near[j] - origin[j]) * axis[j] for j in range(3))
                    r_at_t = abs(float(radius) + t_proj * math.tan(float(half_angle)))
                    surf_err = abs(d_axis - r_at_t) * math.cos(float(half_angle))
                    if surf_err <= _PLANE_TOL * 5.0 or d_axis <= _EDGE_TOL:
                        matched_dist = min(surf_err, d_axis)
                elif d_axis <= _EDGE_TOL:
                    matched_dist = d_axis
            if matched_dist is None and isinstance(p, list) and len(p) >= 3:
                dp = _dist3(near, p)
                if dp <= _EDGE_TOL * 2.0:
                    matched_dist = dp
            if matched_dist is not None:
                ax_key = tuple(round(abs(float(c)), 3) for c in (axis[:3] if isinstance(axis, list) and len(axis) >= 3 else [0.0, 0.0, 0.0]))
                org_key = tuple(round(float(c), 4) for c in (origin[:3] if isinstance(origin, list) and len(origin) >= 3 else (p[:3] if isinstance(p, list) and len(p) >= 3 else [0.0, 0.0, 0.0])))
                matches.append((matched_dist, idx, ("cone", ax_key, org_key)))
        elif kind == "sphere":
            # S2 (v0.17.1): Spherical face anchor matching by center/surface distance + radius filter.
            if f.get("kind") != "sphere":
                continue
            center = f.get("center") or f.get("origin")
            radius = f.get("radius")
            if not (isinstance(center, list) and len(center) >= 3):
                continue
            if a_radius is not None and _is_num(radius) and abs(float(radius) - float(a_radius)) > _PLANE_TOL * 2.0:
                continue
            d_center = _dist3(near, center)
            surf_err = abs(d_center - float(radius)) if _is_num(radius) else float("inf")
            if d_center <= _EDGE_TOL or surf_err <= _PLANE_TOL * 5.0:
                c_key = tuple(round(float(c), 4) for c in center[:3])
                r_key = round(float(radius), 5) if _is_num(radius) else -1.0
                matches.append((min(d_center, surf_err), idx, ("sphere", c_key, r_key)))
        else:  # cylinder
            if f.get("kind") != "cylinder":
                continue
            origin, axis, radius = f.get("origin"), f.get("axis"), f.get("radius")
            if not (isinstance(origin, list) and isinstance(axis, list) and _is_num(radius)):
                continue
            if a_dir is not None and abs(axis[0] * a_dir[0] + axis[1] * a_dir[1] + axis[2] * a_dir[2]) < 0.999:
                continue  # axis disagrees with the stored one
            if a_radius is not None and abs(float(radius) - float(a_radius)) > _PLANE_TOL:
                continue  # the stored fit radius pins WHICH coaxial surface is meant
            if abs(_point_axis_distance(near, origin, axis) - float(radius)) <= _PLANE_TOL:
                ax = tuple(round(abs(c), 3) for c in axis[:3])
                # axis line key: direction + the origin's projection distance off the axis
                # through the model origin — coaxial faces share it.
                op_ = _point_axis_distance((0.0, 0.0, 0.0), origin, axis)
                key = (ax, round(op_, 5), round(float(radius), 5))
                tie = _dist3(near, p) if isinstance(p, list) and len(p) >= 3 else 0.0
                matches.append((tie, idx, key))

    # Pass 2 (v0.34.0): CrossCAD-IR assembly mates (e.g. catia_block_pin_assembly) may place
    # anchor.near ON THE CYLINDER AXIS (dist=0) rather than on the cylindrical wall (dist=R).
    # Only engage when surface-point Pass 1 found nothing; enforce axial bbox span when present,
    # and keep the exact same coaxial/radius grouping key so distinct coaxial cylinders still fail closed.
    if kind == "cylinder" and not matches:
        for f in data.get("faces") or []:
            if f.get("kind") != "cylinder":
                continue
            origin, axis, radius = f.get("origin"), f.get("axis"), f.get("radius")
            if not (isinstance(origin, list) and isinstance(axis, list) and _is_num(radius)):
                continue
            if a_dir is not None and abs(axis[0] * a_dir[0] + axis[1] * a_dir[1] + axis[2] * a_dir[2]) < 0.999:
                continue
            if a_radius is not None and abs(float(radius) - float(a_radius)) > _PLANE_TOL:
                continue
            d_axis = _point_axis_distance(near, origin, axis)
            if d_axis > _EDGE_TOL:
                continue
            bbox = f.get("bbox")
            bmin = bmax = None
            if isinstance(bbox, list) and len(bbox) >= 6:
                bmin, bmax = bbox[:3], bbox[3:6]
            elif isinstance(bbox, dict) and isinstance(bbox.get("min"), list) and isinstance(bbox.get("max"), list):
                if len(bbox["min"]) >= 3 and len(bbox["max"]) >= 3:
                    bmin, bmax = bbox["min"][:3], bbox["max"][:3]
            if bmin is not None and bmax is not None:
                if any(float(near[k]) < float(bmin[k]) - _EDGE_TOL or float(near[k]) > float(bmax[k]) + _EDGE_TOL for k in range(3)):
                    continue
            idx = int(f.get("i", -1))
            ax = tuple(round(abs(c), 3) for c in axis[:3])
            op_ = _point_axis_distance((0.0, 0.0, 0.0), origin, axis)
            key = (ax, round(op_, 5), round(float(radius), 5))
            matches.append((d_axis, idx, key))

    if not matches:
        raise FeatureError("%s anchor %s matched no face on '%s'"
                           % (kind, list(near), component_name),
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    if kind != "swept_surface" and len(set(m[2] for m in matches)) > 1:
        raise FeatureError("%s anchor %s matches faces on %d DISTINCT surfaces of '%s' — ambiguous"
                           % (kind, list(near), len(set(m[2] for m in matches)), component_name),
                           code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
    matches.sort(key=lambda m: m[0])
    idx = matches[0][1]
    if idx < 0:
        raise FeatureError("anchored face has no valid index",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
    return "face", idx


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def resolve_edges_by_anchor(port, state_version, anchors, node_id=None, allow_coincident=False):
    """Edge anchors -> edge indices (for add_edge_feature edge_indices).

    ONE analyze_model(edges) read serves all anchors. Per anchor: edges whose MID lies within
    the _EDGE_TOL ball around 'near' — exactly one => matched; zero => REFERENCE_UNRESOLVED;
    more than one => REFERENCE_AMBIGUOUS. Two anchors matching the SAME edge is an error too
    (duplicate anchor). anchors: iterable of {near: [x,y,z], hint?: str} (hint is never read)."""
    step = "resolve_edges_by_anchor"
    data = _analyze_payload(port, state_version, "edges", node_id, step)

    mids = []  # (edge_index, mid, chord_len, arc_len, kind, center, radius, axis, start, end)
    for e in data.get("edges") or []:
        m = e.get("mid")
        if isinstance(m, list) and len(m) >= 3:
            s = e.get("start")
            en = e.get("end")
            s_ok = s if (isinstance(s, list) and len(s) >= 3) else None
            en_ok = en if (isinstance(en, list) and len(en) >= 3) else None
            clen = _dist3(s_ok, en_ok) if (s_ok is not None and en_ok is not None) else None
            alen = float(e["length"]) if isinstance(e.get("length"), (int, float)) else None
            center = e.get("center") if (isinstance(e.get("center"), list) and len(e.get("center")) >= 3) else None
            radius = float(e["radius"]) if isinstance(e.get("radius"), (int, float)) else None
            axis = e.get("axis") if (isinstance(e.get("axis"), list) and len(e.get("axis")) >= 3) else None
            mids.append((int(e.get("i", -1)), m, clen, alen, e.get("kind"), center, radius, axis, s_ok, en_ok))
    if not mids:
        raise FeatureError("analyze_model(edges) reported no edge midpoints",
                           code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)

    def _point_to_segment_dist(pt, a, b):
        abx, aby, abz = float(b[0]) - float(a[0]), float(b[1]) - float(a[1]), float(b[2]) - float(a[2])
        denom = abx * abx + aby * aby + abz * abz
        if denom <= 1e-24:
            return _dist3(pt, a)
        t = ((float(pt[0]) - float(a[0])) * abx
             + (float(pt[1]) - float(a[1])) * aby
             + (float(pt[2]) - float(a[2])) * abz) / denom
        t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        proj = [float(a[0]) + t * abx, float(a[1]) + t * aby, float(a[2]) + t * abz]
        return _dist3(pt, proj)

    def _circle_rim_dist(pt, center, radius, axis):
        if center is None or radius is None:
            return None
        vx, vy, vz = pt[0] - center[0], pt[1] - center[1], pt[2] - center[2]
        if axis is not None:
            ax, ay, az = float(axis[0]), float(axis[1]), float(axis[2])
            alen = (ax * ax + ay * ay + az * az) ** 0.5
            if alen > 1e-12:
                ax, ay, az = ax / alen, ay / alen, az / alen
                axial = vx * ax + vy * ay + vz * az
                rx, ry, rz = vx - axial * ax, vy - axial * ay, vz - axial * az
                radial = (rx * rx + ry * ry + rz * rz) ** 0.5
                return (axial * axial + (radial - radius) ** 2) ** 0.5
        return abs((vx * vx + vy * vy + vz * vz) ** 0.5 - radius)

    resolved = []
    taken = {}
    snaps = []
    for k, anchor in enumerate(anchors):
        near = anchor["near"]
        in_ball = [(d, i, clen, alen, ekind)
                   for (i, m, clen, alen, ekind, _c, _r, _ax, _s, _en) in mids
                   for d in (_dist3(near, m),) if d <= _EDGE_TOL]
        # v0.3.7 + v0.33.3: full-circle antipodal / on-rim fallback — if midpoint didn't hit because SW
        # parameterized the closed circle opposite the anchor (or SW2026 reported a closed circular edge
        # as kind="spline"), match a closed circle/circular-spline whose seam or rim passes through `near`.
        if not in_ball:
            rim_hits = []
            for (i, m, clen, alen, ekind, center, radius, axis, s_pt, _en) in mids:
                ek_low = str(ekind or "").lower()
                if ek_low in ("circle", "spline", "other") and center is not None and radius is not None:
                    rd = _circle_rim_dist(near, center, radius, axis)
                    if rd is not None and rd <= _EDGE_TOL:
                        rim_hits.append((rd, i, clen, alen, ekind))
                        continue
                # Fallback for older C# binaries that didn't emit center/radius on closed circular splines.
                if ek_low in ("spline", "other") and clen is not None and clen <= 1e-6 and s_pt is not None:
                    d_seam = _dist3(near, s_pt)
                    if d_seam <= _EDGE_TOL:
                        rim_hits.append((d_seam, i, clen, alen, ekind))
                        continue
                    if alen is not None and alen > 1e-6:
                        diam = _dist3(s_pt, m)
                        if diam > 1e-6 and abs(alen - math.pi * diam) <= max(1e-4, 0.02 * alen):
                            inferred_center = [
                                (float(s_pt[j]) + float(m[j])) / 2.0 for j in range(3)
                            ]
                            inferred_radius = diam / 2.0
                            rd = _circle_rim_dist(near, inferred_center, inferred_radius, axis)
                            if rd is not None and rd <= _EDGE_TOL:
                                rim_hits.append((rd, i, clen, alen, ekind))
            if rim_hits:
                in_ball = rim_hits
        # SW-02 / CrossCAD-IR v1.2: line on-segment fallback — CrossCAD-IR anchors (`near`) may lie
        # anywhere along a straight edge (not only at its midpoint, e.g. surface_cut_var_fillet.json).
        # Skip when caller supplied an explicit snap_tol without discriminators so v0.21.0's
        # fail-closed diagnostic warning continues to fire verbatim.
        snap_tol = anchor.get("snap_tol")
        _has_disc = bool(anchor.get("kind") or anchor.get("length") is not None or anchor.get("radius") is not None)
        _bad_snap_only = _is_num(snap_tol) and float(snap_tol) > _EDGE_TOL and not _has_disc
        if not in_ball and not _bad_snap_only:
            seg_hits = []
            for (i, _m, clen, alen, ekind, _c, _r, _ax, s_pt, e_pt) in mids:
                if ekind != "line" or s_pt is None or e_pt is None:
                    continue
                sd = _point_to_segment_dist(near, s_pt, e_pt)
                if sd <= _EDGE_TOL:
                    seg_hits.append((sd, i, clen, alen, ekind))
            if seg_hits:
                in_ball = seg_hits
        # v0.6.0: Controlled geometric snap for post-pattern/re-segmented edges.
        # Opt-in ONLY when anchor provides explicit snap_tol > 0 AND at least one geometric discriminator
        # (kind, length, or radius). Never snaps blindly without discriminators.
        if not in_ball and _is_num(snap_tol) and float(snap_tol) > _EDGE_TOL and _has_disc:
            st = float(snap_tol)
            ak = str(anchor["kind"]).lower() if anchor.get("kind") else None
            want_len = float(anchor["length"]) if anchor.get("length") is not None else None
            want_rad = float(anchor["radius"]) if anchor.get("radius") is not None else None
            snap_cands = []
            for (i, m, clen, alen, ekind, _c, rad, _ax, _s, _en) in mids:
                d = _dist3(near, m)
                if d > st:
                    continue
                if ak and (not ekind or str(ekind).lower() != ak):
                    continue
                if want_len is not None:
                    ltol = max(2e-4, 0.02 * want_len)
                    ok_l = (clen is not None and abs(clen - want_len) <= ltol) or (
                        alen is not None and abs(alen - want_len) <= ltol
                    )
                    if not ok_l:
                        continue
                if want_rad is not None:
                    rtol = max(1e-4, 0.01 * want_rad)
                    if rad is None or abs(rad - want_rad) > rtol:
                        continue
                snap_cands.append((d, i, clen, alen, ekind))
            snap_cands.sort(key=lambda x: x[0])
            if len(snap_cands) == 1 or (len(snap_cands) > 1 and (snap_cands[1][0] - snap_cands[0][0]) > 1e-4) or (
                allow_coincident and len(snap_cands) > 1
            ):
                picked = next((c for c in snap_cands if c[1] not in taken), snap_cands[0])
                in_ball = [picked]
                snaps.append({
                    "anchor": k,
                    "edge_index": picked[1],
                    "dist": round(picked[0], 6),
                    "disambiguated_by": "geometric_snap",
                })
        # v0.26.5: Freeform / intersection-curve edge midpoint fallback.
        # Surface-surface intersection edges (SPCurve / B-spline) are reported as kind="other"
        # by ICurve.Identity() and their parametric midpoint can drift 0.1-1.5 mm after split/knit.
        # Accept uniquely separated freeform candidates within 2.0 mm.
        if not in_ball and str(anchor.get("kind") or "").lower() in ("spline", "other", "bspline", "spcurve"):
            _ff_kinds = {"spline", "other", "bspline", "spcurve"}
            ff_cands = [
                (d, i, clen, alen, ekind)
                for (i, m, clen, alen, ekind, _c, _r, _ax, _s, _en) in mids
                if str(ekind or "").lower() in _ff_kinds
                for d in (_dist3(near, m),) if d <= 2.0e-3
            ]
            ff_cands.sort(key=lambda x: x[0])
            if len(ff_cands) == 1 or (
                len(ff_cands) > 1 and ff_cands[1][0] >= max(3.0 * ff_cands[0][0], ff_cands[0][0] + 1.0e-3)
            ):
                in_ball = [ff_cands[0]]
                snaps.append({
                    "anchor": k,
                    "edge_index": ff_cands[0][1],
                    "dist": round(ff_cands[0][0], 6),
                    "disambiguated_by": "freeform_edge_midpoint_fallback",
                })
        if not in_ball:
            ranked = sorted(((_dist3(near, m), i, ekind, m, alen if alen is not None else clen)
                             for (i, m, clen, alen, ekind, _c, _r, _ax, _s, _en) in mids),
                            key=lambda x: x[0])
            nearest = ranked[0][0]
            top3 = "; ".join(
                f"i={i}({ekind or '?'}, mid={[round(v, 6) for v in m[:3]]}, len={round(ln, 6) if ln is not None else '?'}, dist={d:.6f})"
                for d, i, ekind, m, ln in ranked[:3]
            )
            snap_note = ""
            if _is_num(snap_tol) and float(snap_tol) > _EDGE_TOL and not (
                anchor.get("kind") or anchor.get("length") is not None or anchor.get("radius") is not None
            ):
                snap_note = (
                    " [NOTE: snap_tol=%g was ignored because no geometric discriminator "
                    "(kind/length/radius) was supplied]" % float(snap_tol)
                )
            raise FeatureError(
                "edge anchor %d %s matched no edge midpoint within %g m "
                "(nearest was %.6f m away; nearest_3=[%s])%s" % (k, list(near), _EDGE_TOL, nearest, top3, snap_note),
                code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        if len(in_ball) > 1 and anchor.get("kind"):
            ak = str(anchor["kind"]).lower()
            narrowed = [x for x in in_ball if x[4] and str(x[4]).lower() == ak]
            if narrowed:
                in_ball = narrowed
        if len(in_ball) > 1 and anchor.get("length") is not None:
            want_len = float(anchor["length"])
            # v0.3.5: accept EITHER chord length (feature_map.consumed_edges[].len) OR
            # true arc/circumference length (analyze_model("edges")[].length).
            narrowed = [
                x for x in in_ball
                if (x[2] is not None and abs(x[2] - want_len) <= _EDGE_TOL * 2.0)
                or (x[3] is not None and abs(x[3] - want_len) <= _EDGE_TOL * 2.0)
            ]
            if narrowed:
                in_ball = narrowed
        if len(in_ball) > 1:
            if allow_coincident:
                # Coincident seam edges on adjacent unknitted sheet bodies share identical geometry;
                # pick the closest midpoint when all candidates are within 0.1mm.
                in_ball.sort(key=lambda x: x[0])
                in_ball = [in_ball[0]]
            else:
                raise FeatureError("edge anchor %d %s matched %d edge midpoints within %g m — ambiguous"
                                   % (k, list(near), len(in_ball), _EDGE_TOL),
                                   code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
        idx = in_ball[0][1]
        if idx < 0:
            raise FeatureError("edge anchor %d resolved to an edge with no valid index" % k,
                               code="REFERENCE_UNRESOLVED", node_id=node_id, step=step)
        if idx in taken:
            raise FeatureError("edge anchors %d and %d resolved to the SAME edge #%d — duplicate anchor"
                               % (taken[idx], k, idx),
                               code="REFERENCE_AMBIGUOUS", node_id=node_id, step=step)
        taken[idx] = k
        resolved.append(idx)
    _edge_endpoints = {i: (s_pt, e_pt) for (i, _m, _cl, _al, _ek, _c, _r, _ax, s_pt, e_pt) in mids}
    info = {
        "edge_indices": resolved,
        "resolved_edges": [
            {"i": ei, "start": _edge_endpoints.get(ei, (None, None))[0], "end": _edge_endpoints.get(ei, (None, None))[1]}
            for ei in resolved
        ],
    }
    if snaps:
        info["snaps"] = snaps
    return resolved, info
